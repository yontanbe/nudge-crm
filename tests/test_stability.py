"""Stability regressions in server.py: the WhatsApp DB open must not leak threads/connections, refresh() must coalesce
(and kill a hung extract.py), and completed project tasks must be saved.
Imports server.py directly with a throwaway data folder (like stress_test.py); no network, no WhatsApp, no Claude.
Run: python3 -m unittest tests.test_stability
"""
import os, sys, tempfile, threading, time, unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent.parent
_TMP = tempfile.mkdtemp(prefix="crm-stability-")
os.environ["CRM_DATA_DIR"] = _TMP
os.environ["CRM_TEST"] = "1"
sys.path.insert(0, str(HERE))
import server  # noqa: E402


class FakeCon:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


class DbOpen(unittest.TestCase):
    def setUp(self):
        server._DB_STUCK.clear()
        p = mock.patch.object(server, "DB_OPEN_TIMEOUT", 0.3)
        p.start()
        self.addCleanup(p.stop)

    def test_stuck_open_fails_fast_does_not_pile_up_and_late_connection_is_closed(self):
        gate, calls, cons = threading.Event(), [], []

        def connect(source, data):
            calls.append(source)
            if len(calls) == 1:
                gate.wait(10)  # the macOS permission prompt
            con = FakeCon()
            cons.append(con)
            return con

        with mock.patch.object(server.wa_source, "connect", connect):
            with self.assertRaises(RuntimeError) as c:
                server.db("desktop")
            self.assertEqual(str(c.exception), server.DB_BLOCKED)
            t0 = time.time()
            for _ in range(5):  # while one open is stuck, nobody spawns another
                with self.assertRaises(RuntimeError):
                    server.db("desktop")
            self.assertLess(time.time() - t0, 0.25)
            self.assertEqual(len(calls), 1)
            gate.set()  # the prompt is answered: the abandoned open completes
            stuck = server._DB_STUCK["desktop"]
            stuck.join(5)
            self.assertEqual(len(cons), 1)
            self.assertTrue(cons[0].closed, "orphan connection must be closed")
            con = server.db("desktop")  # recovers on its own
            self.assertFalse(con.closed)
            self.assertEqual(len(calls), 2)
        self.assertEqual(server._DB_SLOTS._value, 6)  # every slot given back

    def test_error_is_raised_and_slot_released(self):
        def connect(source, data):
            raise ValueError("boom")
        with mock.patch.object(server.wa_source, "connect", connect):
            for _ in range(10):
                with self.assertRaises(ValueError):
                    server.db("linked")
        self.assertEqual(server._DB_SLOTS._value, 6)


class RefreshCoalescing(unittest.TestCase):
    def setUp(self):
        server._RF_LAST.update(at=0.0, out=None)
        self.assertIsNone(server._RF_RUN)

    def run_parallel(self, n):
        res = [None] * n

        def go(i):
            try:
                res[i] = ("ok", server.refresh())
            except Exception as e:
                res[i] = ("err", str(e))
        ts = [threading.Thread(target=go, args=(i,)) for i in range(n)]
        [t.start() for t in ts]
        [t.join(15) for t in ts]
        return res

    def test_parallel_callers_share_one_run_and_recent_result_is_reused(self):
        calls = []

        def fake():
            calls.append(1)
            time.sleep(0.5)
            return "extracted"
        with mock.patch.object(server, "_refresh", fake):
            res = self.run_parallel(12)
            self.assertEqual(res, [("ok", "extracted")] * 12)
            self.assertEqual(len(calls), 1)
            self.assertEqual(server.refresh(), "extracted")  # just finished: reused
            self.assertEqual(len(calls), 1)
            server.refresh(force=True)  # e.g. after an account switch: always a fresh read
            self.assertEqual(len(calls), 2)
            server._RF_LAST["at"] = time.monotonic() - 60  # old result: a new run
            server.refresh()
            self.assertEqual(len(calls), 3)
        self.assertIsNone(server._RF_RUN)
        self.assertIsNone(server.STATUS.get("refreshStage"))

    def test_failure_reaches_every_waiter_and_state_is_released(self):
        calls = []

        def fake():
            calls.append(1)
            time.sleep(0.3)
            raise RuntimeError("no whatsapp")
        with mock.patch.object(server, "_refresh", fake):
            res = self.run_parallel(6)
            self.assertEqual(res, [("err", "no whatsapp")] * 6)
            self.assertEqual(len(calls), 1)
            with self.assertRaises(RuntimeError):  # errors are not cached: the next call tries again
                server.refresh()
            self.assertEqual(len(calls), 2)
        self.assertIsNone(server._RF_RUN)
        self.assertIsNone(server.STATUS.get("refreshStage"))

    def test_hung_extract_is_killed_with_a_clean_error_and_next_refresh_works(self):
        d = Path(tempfile.mkdtemp(prefix="crm-fake-extract-"))
        pidf = d / "pid"
        (d / "extract.py").write_text(
            "import os, sys, time\n"
            f"open({str(pidf)!r}, 'w').write(str(os.getpid()))\n"
            "time.sleep(60) if os.environ.get('HANG') else print('fine')\n")
        with mock.patch.object(server, "HERE", d), mock.patch.object(server, "EXTRACT_TIMEOUT", 1), \
                mock.patch.object(server, "read_source", lambda: "linked"), mock.patch.dict(os.environ, {"HANG": "1"}):
            t0 = time.time()
            with self.assertRaises(RuntimeError) as c:
                server.refresh()
            self.assertLess(time.time() - t0, 8)
            self.assertNotIn("Command", str(c.exception))  # not a raw subprocess.TimeoutExpired
            pid = int(pidf.read_text())
            time.sleep(0.2)
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)  # child is gone (reaped)
            self.assertIsNone(server._RF_RUN)
            self.assertIsNone(server.STATUS.get("refreshStage"))
        with mock.patch.object(server, "HERE", d), mock.patch.object(server, "read_source", lambda: "linked"), \
                mock.patch.dict(os.environ, {"HANG": ""}):
            self.assertEqual(server.refresh(), "fine")


class ProjectTaskSync(unittest.TestCase):
    def setUp(self):
        self.tasks = Path(tempfile.mkdtemp(prefix="crm-tasks-")) / "tasks.json"
        p = mock.patch.object(server, "TASKS_F", self.tasks)
        p.start()
        self.addCleanup(p.stop)

    def harvest(self, projects):
        with mock.patch.object(server, "home", lambda: {"projects": projects}):
            return server.harvest_tasks()

    def test_completing_an_existing_project_task_is_persisted(self):
        proj = {"pid": "p1", "name": "Site", "due": "", "tasks": [{"id": "t1", "t": "send quote", "done": False}]}
        self.harvest([proj])
        self.assertEqual([i["status"] for i in server.jload(self.tasks, {})["items"]], ["open"])
        proj["tasks"][0]["done"] = True  # done in the project: nothing is added, but the task must close for good
        self.harvest([proj])
        saved = server.jload(self.tasks, {})["items"]
        self.assertEqual([i["status"] for i in saved], ["done"])
        self.assertTrue(saved[0]["closedAt"])
        self.assertEqual(server.tasks_load()["items"][0]["status"], "done")  # does not reappear open

    def test_new_project_task_already_done_is_saved_as_done(self):
        proj = {"pid": "p2", "name": "App", "due": "", "tasks": [{"id": "t9", "t": "ship", "done": True}]}
        self.harvest([proj])
        self.assertEqual([i["status"] for i in server.jload(self.tasks, {})["items"]], ["done"])


if __name__ == "__main__":
    unittest.main()
