#!/usr/bin/env python3
"""Run isolated stress tests using synthetic WhatsApp events."""
import json, os, shutil, socket, struct, subprocess, sys, tempfile, threading, time, urllib.request, urllib.error
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

APP = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else Path(__file__).resolve().parent
from validate import synthetic_data, test_port, login

PORT = test_port()
BASE = f"http://127.0.0.1:{PORT}"
res = []


def check(name, ok, detail=""):
    res.append(ok)
    print(("✅ " if ok else "❌ ") + name + (f"  ({detail})" if detail else ""), flush=True)


tmp = Path(tempfile.mkdtemp(prefix="crm-stress-"))
data = synthetic_data(tmp)
session_headers = {}
log = open(tmp / "server.log", "w")
env = {**os.environ, "CRM_DATA_DIR": str(data), "CRM_PORT": str(PORT), "CRM_TEST": "1", "CRM_SOURCE":"linked", "CRM_WA_DB":str(tmp/"absent"), "CRM_BRIDGE_URL": "http://127.0.0.1:9"}
proc = subprocess.Popen([sys.executable, str(APP / "server.py")], env=env, stdout=log, stderr=subprocess.STDOUT)


def req(path, body=None, timeout=60):
    r = urllib.request.Request(BASE + path, data=json.dumps(body).encode() if body is not None else None,
                               headers={"Content-Type": "application/json", **session_headers})
    try:
        with urllib.request.urlopen(r, timeout=timeout) as x:
            return x.status, json.loads(x.read() or b"null")
    except urllib.error.HTTPError as e:
        return e.code, None


def rss():
    return int(subprocess.run(["ps", "-o", "rss=", "-p", str(proc.pid)], capture_output=True, text=True).stdout.strip() or 0)


try:
    for _ in range(60):
        try:
            session_headers = login(data, BASE)
            if req("/api/status", timeout=2)[0] == 200:
                break
        except Exception:
            time.sleep(0.5)
    check("שרת בדיקה עלה", req("/api/status")[0] == 200)
    rss0 = rss()

    # 1. browsers that hang up mid-request (page change, scroll in the feed): no tracebacks, server keeps serving
    for i in range(40):
        s = socket.create_connection(("127.0.0.1", PORT))
        s.sendall(f"GET /api/chats HTTP/1.1\r\nHost: 127.0.0.1:{PORT}\r\nX-CRM-Token: {session_headers['X-CRM-Token']}\r\nCookie: {session_headers['Cookie']}\r\n\r\n".encode())
        if i % 2:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))  # hard reset
        s.close()
    time.sleep(2)
    log.flush()
    tb = (tmp / "server.log").read_text().count("Traceback")
    check("40 בקשות שהדפדפן ביטל באמצע: אין שגיאות ביומן", tb == 0, f"{tb} tracebacks")
    check("השרת ממשיך לענות אחרי בקשות שבוטלו", req("/api/status")[0] == 200)

    # 2. idle connections that never send anything don't block anyone
    idle = [socket.create_connection(("127.0.0.1", PORT)) for _ in range(60)]
    t = time.time(); st = req("/api/home")[0]
    check("60 חיבורים תקועים פתוחים: בקשה רגילה עדיין עובדת", st == 200, f"{time.time() - t:.2f}s")
    for s in idle:
        s.close()

    # 3. load: 400 reads from 25 parallel clients across every page
    pages = ["/api/chats", "/api/home", "/api/tasks", "/api/status", "/api/analytics?days=30", "/api/memories", "/api/reports-schedule", "/api/connections?bg=1",
             "/api/memory/global", "/api/settings", "/api/feed?days=7&limit=30"]
    lat, errs = [], []

    def hit(i):
        p = pages[i % len(pages)]
        t0 = time.time()
        try:
            st, _ = req(p)
        except Exception as e:
            st = str(e)
        lat.append(time.time() - t0)
        if st != 200:
            errs.append((p, st))
    t = time.time()
    with ThreadPoolExecutor(25) as ex:
        list(ex.map(hit, range(400)))
    lat.sort()
    check("400 טעינות דפים במקביל: אין שגיאות", not errs, f"{len(errs)} errors {errs[:3]}")
    check("זמני טעינה סבירים בעומס", lat[int(len(lat) * .95)] < 5, f"median {lat[len(lat) // 2] * 1000:.0f}ms, p95 {lat[int(len(lat) * .95)] * 1000:.0f}ms, total {time.time() - t:.1f}s")

    # 4. parallel writes: 40 tasks added + 40 state notes at the same moment -> nothing lost, files stay valid JSON
    before = len(json.loads((data / "tasks.json").read_text())["items"])
    chats = req("/api/chats")[1]
    ids = [c["id"] for c in chats[:40]]

    def write(i):
        a = req("/api/tasks/add", {"text": f"STRESS task {i}"})[0]
        b = req("/api/state", {"id": ids[i % len(ids)], "notes": f"stress note {i}"})[0]
        return a, b
    with ThreadPoolExecutor(20) as ex:
        codes = list(ex.map(write, range(40)))
    tj = json.loads((data / "tasks.json").read_text())
    added = sum(1 for x in tj["items"] if str(x.get("text", "")).startswith("STRESS task"))
    check("40 משימות נוספו בו-זמנית: כולן נשמרו", added == 40 and all(c[0] == 200 for c in codes), f"{added}/40, codes {set(codes)}")
    bad = []
    for f in data.glob("*.json"):
        try:
            json.loads(f.read_text())
        except Exception:
            bad.append(f.name)
    check("כל קובצי הנתונים תקינים אחרי כתיבות במקביל", not bad, ",".join(bad))
    left = [f.name for f in data.glob("*.tmp")] + [f.name for f in data.glob(".*.tmp")]
    check("לא נשארו קבצים זמניים", not left, ",".join(left))

    # 5. manual refreshes issue real refresh requests against the synthetic source.
    with ThreadPoolExecutor(4) as ex:
        rr = list(ex.map(lambda _: req("/api/refresh", {})[0], range(4)))
    check("בקשות רענון מקבילות מסתיימות בהצלחה", all(x == 200 for x in rr))

    # 6. memory: 1500 more requests, RSS doesn't keep growing
    with ThreadPoolExecutor(20) as ex:
        list(ex.map(hit, range(1500)))
    r1 = rss()
    with ThreadPoolExecutor(20) as ex:
        list(ex.map(hit, range(1500)))
    r2 = rss()
    check("זיכרון יציב בעומס (אין דליפה)", r2 - r1 < 30000, f"start {rss0 // 1024}MB → {r1 // 1024}MB → {r2 // 1024}MB")

    # 7. damaged file (e.g. power cut on an old version) is restored from the daily backup
    sys.path.insert(0, str(APP))
    os.environ["CRM_DATA_DIR"] = str(data)
    import importlib.util
    spec = importlib.util.spec_from_file_location("crm_srv_stress", APP / "server.py")
    srv = importlib.util.module_from_spec(spec); spec.loader.exec_module(srv)
    srv.daily_backup()
    day = data / "backups" / time.strftime("%Y-%m-%d")
    check("גיבוי יומי נוצר", (day / "home.json").exists() and (day / "tasks.json").exists() and (day / "memory").is_dir())
    good = json.loads((data / "home.json").read_text())
    (data / "home.json").write_text("")  # what a power cut mid-write leaves behind
    got = srv.jload(data / "home.json", {})
    check("קובץ נתונים פגום/ריק משוחזר מהגיבוי", got == good and json.loads((data / "home.json").read_text()) == good
          and any(p.name.startswith("home.json.damaged-") for p in data.iterdir()))
    (data / "nope.json").unlink(missing_ok=True)
    check("קובץ חסר מחזיר ברירת מחדל (בלי שחזור שגוי)", srv.jload(data / "nope.json", {"d": 1}) == {"d": 1})

    # 8. parallel jsave on the same file from many threads: never corrupt, never crash
    errs2 = []

    def js(i):
        try:
            srv.jsave(data / "race.json", {"i": i, "pad": "x" * 20000})
        except Exception as e:
            errs2.append(repr(e))
    ths = [threading.Thread(target=js, args=(i,)) for i in range(80)]
    [t.start() for t in ths]; [t.join() for t in ths]
    ok = True
    try:
        json.loads((data / "race.json").read_text())
    except Exception:
        ok = False
    check("80 שמירות של אותו קובץ בו-זמנית: קובץ תקין, בלי שגיאות", ok and not errs2, f"{len(errs2)} errors {errs2[:2]}")

    log.flush()
    tb = (tmp / "server.log").read_text().count("Traceback")
    check("אין שגיאות ביומן השרת לכל אורך הבדיקה", tb == 0, f"{tb} tracebacks")
    check("השרת חי בסוף", proc.poll() is None and req("/api/status")[0] == 200)
finally:
    proc.terminate()
    try:
        proc.wait(5)
    except Exception:
        proc.kill()
    if not all(res):
        print("log tail:\n" + (tmp / "server.log").read_text()[-1500:])
    shutil.rmtree(tmp, ignore_errors=True)
print(f"\n{sum(res)}/{len(res)} passed")
sys.exit(0 if all(res) else 1)
