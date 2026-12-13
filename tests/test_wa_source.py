"""Which WhatsApp source the CRM reads (wa_source.py): Desktop's database or the linked device's store.
Desktop denied (macOS privacy) -> linked fallback, Desktop missing -> linked, user preference wins, no flip-flopping.
No WhatsApp, no macOS permission needed: Desktop's database is a throwaway file, "denied" is simulated.
Run: python3 -m unittest tests.test_wa_source
"""
import os, sqlite3, sys, tempfile, threading, time, unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import wa_source  # noqa: E402


def refuse(*a, **k):
    raise sqlite3.DatabaseError("authorization denied")


def make_linked_store(data, messages=1):
    """A store with the layout bridge/store.mjs writes (only the parts the CRM's views read)."""
    d = Path(data) / "linked"
    d.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(d / "store.db")
    con.executescript("""
      CREATE TABLE chats (id INTEGER PRIMARY KEY, jid TEXT, alt_jid TEXT, kind TEXT, name TEXT, unread INT DEFAULT 0, archived INT DEFAULT 0,
                          pinned INT DEFAULT 0, removed INT DEFAULT 0);
      CREATE TABLE contacts (jid TEXT PRIMARY KEY, name TEXT, notify TEXT, verified TEXT);
      CREATE TABLE members (id INTEGER PRIMARY KEY, chat_id INT, jid TEXT, push_name TEXT, active INT DEFAULT 1);
      CREATE TABLE messages (pk INTEGER PRIMARY KEY, chat_id INT, from_me INT, media TEXT, text TEXT, ts INT, sender TEXT);
      CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT);
      INSERT INTO chats (id, jid, kind, name) VALUES (1, '972500000111@s.whatsapp.net', 'person', 'SYN');
    """)
    for i in range(messages):
        con.execute("INSERT INTO messages (chat_id, from_me, text, ts) VALUES (1, 0, 'hi', ?)", (int(time.time()) - i,))
    con.commit()
    con.close()


def make_desktop_db(path):
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE ZWACHATSESSION (Z_PK)")
    con.commit()
    con.close()


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data = Path(self.tmp.name) / "data"
        self.data.mkdir()
        self.desktop = Path(self.tmp.name) / "ChatStorage.sqlite"
        wa_source._readable.update(at=0, v=None, t=None)
        wa_source._present.update(at=0, v=None)
        for p in (mock.patch.object(wa_source, "DESKTOP_DB", self.desktop), mock.patch.dict(os.environ, {"CRM_SOURCE": ""})):
            p.start()
            self.addCleanup(p.stop)

    def settings(self, **kw):
        import json
        (self.data / "settings.json").write_text(json.dumps(kw))


class Choice(Base):
    def test_desktop_missing_means_linked(self):
        self.assertFalse(wa_source.desktop_present())
        self.assertEqual(wa_source.active(self.data), "linked")

    def test_desktop_present_and_readable_is_primary_even_with_a_linked_store(self):
        make_desktop_db(self.desktop)
        make_linked_store(self.data)
        wa_source._present.update(at=0, v=None)
        self.assertEqual(wa_source.active(self.data), "desktop")

    def test_denied_with_linked_messages_falls_back_to_linked(self):
        make_desktop_db(self.desktop)
        make_linked_store(self.data, messages=2)
        real = sqlite3.connect

        def connect(target, *a, **k):
            if "ChatStorage" in str(target):
                raise sqlite3.DatabaseError("authorization denied")
            return real(target, *a, **k)
        with mock.patch.object(wa_source.sqlite3, "connect", connect):
            self.assertEqual(wa_source.active(self.data), "linked")
            con = wa_source.connect("linked", self.data)
            self.assertEqual(con.execute("SELECT COUNT(*) FROM ZWAMESSAGE").fetchone()[0], 2)
            con.close()

    def test_denied_with_an_EMPTY_linked_store_keeps_desktop_so_the_error_explains_what_to_do(self):
        make_desktop_db(self.desktop)
        make_linked_store(self.data, messages=0)  # the bridge creates the file at start, long before anyone links a phone
        with mock.patch.object(wa_source, "desktop_denied", lambda: True):
            self.assertEqual(wa_source.active(self.data), "desktop")

    def test_denied_without_any_store_keeps_desktop(self):
        make_desktop_db(self.desktop)
        with mock.patch.object(wa_source, "desktop_denied", lambda: True):
            self.assertEqual(wa_source.active(self.data), "desktop")

    def test_preference_beats_everything(self):
        make_desktop_db(self.desktop)
        make_linked_store(self.data)
        wa_source._present.update(at=time.time(), v=True)
        self.settings(readFrom="linked")
        self.assertEqual(wa_source.active(self.data), "linked")
        self.settings(readFrom="desktop")
        with mock.patch.object(wa_source, "desktop_denied", lambda: True):
            self.assertEqual(wa_source.active(self.data), "desktop")
        self.settings(readFrom="auto")
        self.assertEqual(wa_source.preference(self.data), "auto")
        with mock.patch.dict(os.environ, {"CRM_SOURCE": "linked"}):  # the environment wins over settings.json
            self.settings(readFrom="desktop")
            self.assertEqual(wa_source.active(self.data), "linked")

    def test_bad_settings_are_ignored(self):
        for junk in ("", "{", "[]", '{"readFrom": 5}', '{"readFrom": "nonsense"}'):
            (self.data / "settings.json").write_text(junk)
            self.assertEqual(wa_source.preference(self.data), "auto", junk)


class Denied(Base):
    def test_connect_raises_a_clear_error(self):
        make_desktop_db(self.desktop)
        with mock.patch.object(wa_source.sqlite3, "connect", refuse):
            with self.assertRaises(wa_source.AccessDeniedError) as c:
                wa_source.connect("desktop", self.data)
        self.assertIn("Full Disk Access", str(c.exception))

    def test_every_form_of_refusal_is_recognised(self):
        for e in (sqlite3.DatabaseError("authorization denied"), PermissionError(1, "Operation not permitted"),
                  sqlite3.OperationalError("attempt to write a readonly database: Operation not permitted"), OSError("Permission denied")):
            self.assertTrue(wa_source.is_denied(e), repr(e))
        for e in (sqlite3.DatabaseError("file is not a database"), sqlite3.OperationalError("database is locked"), FileNotFoundError("x")):
            self.assertFalse(wa_source.is_denied(e), repr(e))

    @unittest.skipIf(os.name == "nt" or os.geteuid() == 0, "needs POSIX permissions and a non-root user")
    def test_unreadable_file_reported_by_sqlite_only_as_unable_to_open_is_still_a_permission_problem(self):
        make_desktop_db(self.desktop)
        os.chmod(self.desktop, 0)
        self.addCleanup(os.chmod, self.desktop, 0o600)
        with self.assertRaises(wa_source.AccessDeniedError):
            wa_source.connect("desktop", self.data)
        self.assertIs(wa_source._probe(), False)

    def test_a_locked_or_corrupt_database_is_NOT_called_denied(self):
        self.desktop.write_bytes(b"this is not sqlite" * 100)
        with self.assertRaises(sqlite3.DatabaseError) as c:
            wa_source.connect("desktop", self.data)
        self.assertNotIsInstance(c.exception, wa_source.AccessDeniedError)
        self.assertIsNone(wa_source._probe())

    def test_probe_results(self):
        make_desktop_db(self.desktop)
        self.assertIs(wa_source._probe(), True)
        with mock.patch.object(wa_source.sqlite3, "connect", refuse):
            self.assertIs(wa_source._probe(), False)

    def test_denied_answer_is_sticky_until_a_probe_really_succeeds(self):
        make_desktop_db(self.desktop)
        answers = iter([False, None, None, True, None])
        with mock.patch.object(wa_source, "_probe", lambda: next(answers)):
            seen = []
            for _ in range(5):
                wa_source._readable["at"] = 0  # cache expired
                seen.append(wa_source.desktop_denied())
        self.assertEqual(seen, [True, True, True, False, False], "an inconclusive probe never flips the source back and forth")

    def test_a_probe_stuck_on_a_permission_prompt_does_not_block_and_is_not_started_twice(self):
        make_desktop_db(self.desktop)
        gate, calls = threading.Event(), []

        def stuck():
            calls.append(1)
            gate.wait(5)
            return False
        with mock.patch.object(wa_source, "_probe", stuck):
            t0 = time.time()
            first = wa_source.desktop_denied()
            self.assertLess(time.time() - t0, 5)
            self.assertFalse(first, "while the prompt is open it is not 'denied'")
            wa_source._readable["at"] = 0
            self.assertFalse(wa_source.desktop_denied())
            self.assertEqual(len(calls), 1, "no second probe while the first one waits on macOS")
            gate.set()

    def test_presence_check_does_not_hang_on_a_blocked_filesystem(self):
        gate = threading.Event()

        class Slow:
            def exists(self_inner):
                gate.wait(5)
                return False
        with mock.patch.object(wa_source, "DESKTOP_DB", Slow()):
            t0 = time.time()
            self.assertTrue(wa_source.desktop_present(), "still waiting on macOS: assume the database is there")
            self.assertLess(time.time() - t0, 4.5)
            gate.set()


class Linked(Base):
    def test_no_store_says_how_to_link(self):
        with self.assertRaises(RuntimeError) as c:
            wa_source.connect("linked", self.data)
        self.assertIn("QR", str(c.exception))

    def test_linked_connection_is_read_only_and_leaks_nothing_on_failure(self):
        make_linked_store(self.data)
        con = wa_source.connect("linked", self.data)
        with self.assertRaises(sqlite3.Error):
            con.execute("DELETE FROM main.messages")
        con.close()
        (self.data / "linked" / "store.db").write_bytes(b"garbage" * 200)
        with self.assertRaises(sqlite3.Error):
            wa_source.connect("linked", self.data)

    def test_account_and_coverage_helpers(self):
        make_linked_store(self.data, messages=3)
        con = sqlite3.connect(self.data / "linked" / "store.db")
        con.execute("INSERT INTO meta VALUES ('me', ?)", ('{"id": "972500000001:12@s.whatsapp.net", "name": "x"}',))
        con.commit(); con.close()
        self.assertEqual(wa_source.linked_account(self.data), {"exists": True, "account": "972500000001", "messages": 1})  # messages is a yes/no here
        self.assertEqual(wa_source.linked_coverage(self.data)["messages"], 3)
        self.assertEqual(wa_source.account_of("972500000001:12@s.whatsapp.net"), "972500000001")
        self.assertIsNone(wa_source.account_of("nonsense"))


if __name__ == "__main__":
    unittest.main()
