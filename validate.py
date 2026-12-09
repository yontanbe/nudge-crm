#!/usr/bin/env python3
"""Validate isolated CRM servers using synthetic conversations and a disconnected bridge.
Use --ai to exercise the optional provider on synthetic data.
"""
import socket, hashlib, json, os, re, shutil, sqlite3, subprocess, sys, tempfile, time, urllib.parse, urllib.request, urllib.error
from pathlib import Path
import crm_auth

HERE = Path(__file__).resolve().parent
AI = "--ai" in sys.argv
def test_port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


TEST_PORT = test_port()
LINKED_PORT = test_port()
BASE = f"http://127.0.0.1:{TEST_PORT}"
LBASE = f"http://127.0.0.1:{LINKED_PORT}"
DEAD_BRIDGE = "http://127.0.0.1:9"  # nothing listens here: test servers can never reach the real linked device
results = []


def req(path, body=None, token=None, headers=None, base=None, raw=False):
    h = {"Content-Type": "application/json"}
    if token:
        h.update(token)
    h.update(headers or {})
    r = urllib.request.Request((base or BASE) + path, data=json.dumps(body).encode() if body is not None else None, headers=h,
                               method="POST" if body is not None else "GET")

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):
            return None
    opener = urllib.request.build_opener(NoRedirect)
    try:
        with opener.open(r, timeout=300) as resp:
            data = resp.read()
            return resp.status, (data if raw else json.loads(data) if data[:1] and data[:1] in b"[{" else data.decode()), resp.headers
    except urllib.error.HTTPError as e:
        data = e.read()
        return e.code, (data if raw else json.loads(data) if data[:1] and data[:1] in b"[{" else data.decode(errors="replace")), e.headers


def login(data, base):
    key = crm_auth.mint_bootstrap(data)
    status, _, headers = req("/?k=" + key, base=base)
    assert status == 302
    cookie = headers["Set-Cookie"].split(";", 1)[0]
    status, page, _ = req("/", headers={"Cookie": cookie}, base=base)
    assert status == 200
    token = re.search(r'const TOKEN\s*=\s*"([^"]+)"', page).group(1)
    return {"Cookie": cookie, "X-CRM-Token": token}


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(("  ✅ " if ok else "  ❌ ") + name + (f"  — {detail}" if detail else ""))


def synthetic_data(tmp):
    data = tmp / "data"
    _, error = make_linked_store(tmp, data / "linked" / "store.db")
    if error:
        raise RuntimeError(error)
    for name, value in (("summaries", {}), ("home", {}), ("tasks", {"items": []})):
        (data / (name + ".json")).write_text(json.dumps(value))
    return data


def start_test_server(tmp, port=TEST_PORT, data=None, env_extra=None):
    if data is None:
        data = synthetic_data(tmp)
    env = {**os.environ, "CRM_DATA_DIR": str(data), "CRM_PORT": str(port), "CRM_TEST": "1", "CRM_WA_DB": str(tmp / "no-desktop.sqlite"), "CRM_SOURCE": "", "CRM_BRIDGE_URL": DEAD_BRIDGE, **(env_extra or {})}
    proc = subprocess.Popen([sys.executable, str(HERE / "server.py")], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(40):
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=1)
        except urllib.error.HTTPError:
            return proc  # 401 locked page = up
        except Exception:
            time.sleep(0.5)
    proc.kill()
    raise SystemExit("test server did not start")


def stop_test_server(proc, port):
    proc.terminate()
    try:
        proc.wait(5)
    except Exception:
        proc.kill()


# Synthetic WhatsApp events in Baileys' shapes (history sync + live), fed through the bridge's real store code.
# Covers: a person seen first by @lid then by phone (one chat), a duplicate, an edit, a "deleted for everyone",
# a voice note, a photo, a group with members, a person known only by @lid, and a status + a reaction (not stored).
FIXTURE_JS = '''// Feeds Baileys-shaped events (history sync + live) through bridge/store.mjs into a fresh store.db.
const [storeMod, file] = process.argv.slice(2)
const { openStore } = await import(storeMod)
const st = openStore(file)
const now = Math.floor(Date.now() / 1000); const D = 86400
const G = '120363999000001@g.us'; const A_LID = '900000000001@lid'; const A_PN = '972500000901@s.whatsapp.net'
const B = '972500000902@s.whatsapp.net'; const C_LID = '900000000003@lid'
const M1 = '972500000903@s.whatsapp.net'; const M1_LID = '900000000004@lid'; const M2 = '972500000904@s.whatsapp.net'
st.history({
  contacts: [{ id: A_LID, name: 'VALID Dana' }, { id: B, notify: 'VALID Avi' }, { id: C_LID, notify: 'VALID Private' }],
  chats: [{ id: A_LID, unreadCount: 1 }, { id: G, name: 'VALID Family' }, { id: B }, { id: C_LID }],
  messages: [
    { key: { remoteJid: A_LID, id: 'a1', fromMe: false }, messageTimestamp: now - 3 * D, message: { conversation: 'שלום, אפשר הצעת מחיר?' }, pushName: 'Dana' },
    { key: { remoteJid: A_LID, id: 'a2', fromMe: true }, messageTimestamp: now - 3 * D + 600, message: { extendedTextMessage: { text: 'בטח, אשלח מחר' } } },
    { key: { remoteJid: B, id: 'b1', fromMe: false }, messageTimestamp: now - 2 * D, message: { audioMessage: { seconds: 9, ptt: true } } },
    { key: { remoteJid: B, id: 'b2', fromMe: false }, messageTimestamp: now - 2 * D + 60, message: { imageMessage: { caption: 'התמונה' } } },
    { key: { remoteJid: B, id: 'b3', fromMe: true }, messageTimestamp: { low: now - 2 * D + 3600, high: 0 }, message: { conversation: 'תודה!' } },
    { key: { remoteJid: G, id: 'g1', fromMe: false, participant: M1_LID, participantAlt: M1 }, pushName: 'VALID Moshe', messageTimestamp: now - D, message: { conversation: 'מחר אסיפת הורים ב-18:00' } },
    { key: { remoteJid: G, id: 'g2', fromMe: false, participant: M2 }, pushName: 'VALID Rina', messageTimestamp: now - D + 60, message: { conversation: 'טיוטה' } },
    { key: { remoteJid: G, id: 'g3', fromMe: true }, messageTimestamp: now - D + 120, message: { conversation: 'אגיע' } },
    { key: { remoteJid: G, id: 'g4', fromMe: false, participant: M2 }, messageTimestamp: now - D + 180, message: null, messageStubType: 1 },
    { key: { remoteJid: C_LID, id: 'c1', fromMe: false }, messageTimestamp: now - 3600, message: { conversation: 'היי' } },
    { key: { remoteJid: 'status@broadcast', id: 's1', participant: B }, messageTimestamp: now - 100, message: { conversation: 'status' } },
    { key: { remoteJid: B, id: 'r1' }, messageTimestamp: now - 50, message: { reactionMessage: { text: '👍', key: { id: 'b3' } } } }
  ]
})
// live: the same person as A, now addressed by phone number with the @lid as alt -> must land in the same chat
st.messages([{ key: { remoteJid: A_PN, remoteJidAlt: A_LID, id: 'a3', fromMe: false }, messageTimestamp: now - 1800, message: { conversation: 'מחכה להצעה 🙏' }, pushName: 'Dana' }], 'notify')
st.messages([{ key: { remoteJid: A_PN, id: 'a3', fromMe: false }, messageTimestamp: now - 1800, message: { conversation: 'מחכה להצעה 🙏' } }], 'notify') // duplicate
st.updates([{ key: { remoteJid: G, id: 'g2' }, update: { message: { editedMessage: { message: { conversation: 'אני מביאה עוגה' } } } } }])
st.groups([{ id: G, subject: 'VALID Family', participants: [{ id: M1_LID, phoneNumber: M1 }, { id: M2, admin: 'admin' }] }])
st.setMeta('history', { lastType: 'RECENT', progress: 100, isLatest: true, chunks: 1, messages: 10, at: new Date().toISOString() })
st.setMeta('me', {id: '10000000000@s.whatsapp.net', name:'Synthetic tester'})
st.setMeta('fullHistory', true)
console.log(JSON.stringify(st.stats()))
st.close()'''


def node_bin():
    cands = [shutil.which("node"), Path.home() / ".local/node/bin/node", "/opt/homebrew/bin/node", "/usr/local/bin/node"]
    return next((str(c) for c in cands if c and Path(c).exists()), None)


def make_linked_store(tmp, dest):
    node = node_bin()
    if not node:
        return None, "Node לא נמצא (צריך Node 22.13+ למכשיר המקושר)"
    dest.parent.mkdir(parents=True, exist_ok=True)
    js = tmp / "fixture.mjs"
    js.write_text(FIXTURE_JS)
    r = subprocess.run([node, "--no-warnings", str(js), (HERE / "bridge" / "store.mjs").as_uri(), str(dest)],
                       capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        return None, (r.stderr.strip().splitlines() or ["node failed"])[-1][:200]
    return json.loads(r.stdout.strip().splitlines()[-1]), None


def sha(p):
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def main():
    tmp = Path(tempfile.mkdtemp(prefix="wa-crm-validate-"))
    os.environ["CRM_WA_DB"] = str(tmp / "no-desktop.sqlite")
    os.environ["CRM_SOURCE"] = ""
    proc = start_test_server(tmp)
    token = login(tmp / "data", BASE)
    try:
        run(token, tmp)
        run_linked_only(tmp)
    finally:
        stop_test_server(proc, TEST_PORT)
        shutil.rmtree(tmp, ignore_errors=True)
    run_stability()
    failed = [r for r in results if not r[1]]
    print(f"\n{'✅ הכול עבר' if not failed else '❌ נכשלו ' + str(len(failed))}: {len(results) - len(failed)}/{len(results)} בדיקות")
    sys.exit(1 if failed else 0)


def run_stability():
    """Load, cancelled requests, idle connections, parallel writes, damaged files, memory (stress_test.py, own test copy)."""
    print("\n== יציבות ועומס (שרת בדיקה נפרד על עותק)")
    r = subprocess.run([sys.executable, str(HERE / "stress_test.py"), str(HERE)], capture_output=True, text=True, timeout=900)
    lines = [l for l in r.stdout.splitlines() if l[:1] in ("✅", "❌")]
    for l in lines:
        name, _, detail = l[2:].partition("  (")
        check(name.strip(), l.startswith("✅"), detail.rstrip(")"))
    if not lines or r.returncode != 0:
        check("בדיקת יציבות רצה", False, (r.stderr or r.stdout)[-300:])


def run(token, tmp):
    cookie = {"Cookie": token["Cookie"]}
    print("\n== שרת ואבטחה")
    st, _, _ = req("/")
    check("הדף נעול בלי עוגייה (401)", st == 401)
    key = crm_auth.mint_bootstrap(tmp / "data")
    st, _, hd = req("/?k=" + key)
    check("קישור כניסה חד פעמי", req("/?k=" + key)[0] == 401)
    check("כניסה עם מפתח: עוגייה מאובטחת + הפניה", st == 302 and "HttpOnly" in (hd.get("Set-Cookie") or "") and "SameSite=Strict" in (hd.get("Set-Cookie") or ""))
    check("מפתח שגוי נחסם (401)", req("/?k=wrong")[0] == 401)
    st, html, hd = req("/", headers=cookie)
    check("עם עוגייה: הממשק נטען עם CSP", st == 200 and token["X-CRM-Token"] in html and "default-src 'self'" in (hd.get("Content-Security-Policy") or ""))
    check("API בלי טוקן נחסם (401)", req("/api/chats")[0] == 401)
    check("Host זר נחסם (403) – הגנה מ-DNS rebinding", req("/", headers={"Host": "evil.example", **cookie})[0] == 403)
    check("Cloudflare בלי Access/כתובת מוגדרת נחסם (403)", req("/", headers={"Cf-Ray": "x", "Cf-Access-Authenticated-User-Email": "a@b.c", **cookie})[0] == 403)
    check("שליחה בלי אישור מפורש נחסמת (400)", req("/api/send", {"id": 1, "text": "x"}, token)[0] == 400)
    check("גוף בקשה שאינו אובייקט נחסם (400)", req("/api/state", [1, 2], token)[0] == 400)

    print("\n== הגנה: אין מחיקה – רק קריאה ושליחה")
    os.environ["CRM_DATA_DIR"] = str(tmp / "data")
    import importlib.util
    spec = importlib.util.spec_from_file_location("crm_server", HERE / "server.py"); srv = importlib.util.module_from_spec(spec); spec.loader.exec_module(srv)
    SOURCE = req("/api/connections", token=token)[1].get("source", {}).get("active", "desktop")
    print(f"  ℹ️  מקור הקריאה במחשב הזה: {'אפליקציית וואטסאפ במחשב' if SOURCE == 'desktop' else 'מכשיר מקושר'}")
    if srv.wa_source.desktop_present():
        try:
            con = srv.db("desktop")
            try:
                con.execute("CREATE TABLE zz_validate (x)"); wrote = True
            except sqlite3.OperationalError:
                wrote = False
            con.close()
            check("מסד הנתונים של וואטסאפ נפתח לקריאה בלבד (כתיבה נכשלת)", not wrote)
        except Exception as e:
            check("מסד הנתונים של וואטסאפ נפתח לקריאה בלבד (כתיבה נכשלת)", False,
                  "macOS לא נתן לתהליך הזה גישה לנתוני וואטסאפ – הרץ את הבדיקות מ-Terminal שאושר לו, או אשר את חלון ההרשאה" if "macOS" in str(e) else str(e)[:120])
    else:
        print("  ℹ️  אין אפליקציית וואטסאפ במחשב – בדיקת מסד הנתונים שלה דולגה")
    run.source = SOURCE
    src = (HERE / "server.py").read_text() + (HERE / "extract.py").read_text() + (HERE / "wa_source.py").read_text()
    check("שום קוד לא כותב/מוחק בתיקיית וואטסאפ", "mode=ro" in src and not re.search(r"(unlink|rmtree|remove|rename|write_text|open\([^)]*[\"']w)[^\n]*(WA_ROOT|DB\b)", src))
    code = "\n".join(l for l in src.splitlines() if not l.strip().startswith("#"))  # code only, not comments
    osa_uses = re.findall(r'"osascript", "-e", f?\'([^\']{0,40})', code)
    check("ה-CRM אף פעם לא שולח מקשים לוואטסאפ", "System Events" not in code and not re.search(r"key code \d|keystroke ", code)
          and all(u.startswith("display notification") for u in osa_uses), f"osascript: {len(osa_uses)} (התראות בלבד)")
    bsrc = (HERE / "bridge" / "index.mjs").read_text()
    calls = set(re.findall(r"sock\??\.(\w+)", bsrc)) - {"ev", "user", "authState"}
    check("המכשיר המקושר: רק שליחת טקסט, קוד קישור, התנתקות וקריאת פרטי קבוצות",
          calls <= {"sendMessage", "requestPairingCode", "logout", "groupFetchAllParticipating"}, ", ".join(sorted(calls)))
    ssrc = (HERE / "bridge" / "store.mjs").read_text()
    check("מאגר המכשיר המקושר לא מדבר עם וואטסאפ (רק שומר מה שהגיע)", re.findall(r"^import .* from '([^']+)'", ssrc, re.M) == ["node:sqlite"]
          and "sock" not in ssrc and not re.search(r"\bfetch\(|https?://", ssrc))
    check("פעולות מחיקה/עזיבה/ארכוב בגשר חסומות", all(m in bsrc for m in ("chatModify", "groupLeave", "appPatch", "relayMessage")) and "only plain text" in bsrc)
    routes = re.findall(r'path == "(/api/[^"]+)"', (HERE / "server.py").read_text())
    check("אין נקודת API למחיקת שיחה או קבוצה", not any(re.search(r"delete|leave|remove|clear|archive", r) for r in routes), f"{len(set(routes))} נקודות")

    print("\n== רענון מעדכן את כל הדפים (ענית / טופל)")
    tf = Path(os.environ["CRM_DATA_DIR"]) / "tasks.json"
    tj = json.loads(tf.read_text()) if tf.exists() else {"items": []}
    tj["items"] += [{"id": "zzv1", "key": "c999999:לענות ליוסי על ההצעה", "text": "לענות ליוסי על ההצעה", "status": "open", "source": "chat", "chatId": 999999},
                    {"id": "zzv2", "key": "c999999:לשלוח חוזה חתום", "text": "לשלוח חוזה חתום", "status": "open", "source": "chat", "chatId": 999999},
                    {"id": "zzv3", "key": "mzzmanual", "text": "משימה ידנית שלי", "status": "open", "source": "manual", "chatId": 999999}]
    tf.write_text(json.dumps(tj, ensure_ascii=False))
    closed = srv.reconcile_chat_tasks(999999, ["zzv1", "zzv3"])  # Claude marked "reply to Yossi" (and, wrongly, a manual one) as done
    by = {t["id"]: t for t in json.loads(tf.read_text())["items"]}
    check("משימה ש-Claude סימן שטופלה בשיחה נסגרת אוטומטית", by["zzv1"]["status"] == "done" and by["zzv1"].get("auto"))
    check("משימה שלא סומנה – נשארת פתוחה (לא נסגרת רק כי לא הוזכרה)", by["zzv2"]["status"] == "open")
    check("משימה שהוספת בעצמך לעולם לא נסגרת אוטומטית", by["zzv3"]["status"] == "open", f"נסגרו {closed}")
    # no duplicates / no resurrection when the AI words a task differently
    cid = next(c["id"] for c in json.loads((Path(os.environ["CRM_DATA_DIR"]) / "chats.json").read_text()) if c["type"] == "person" and c.get("last30"))
    tj = json.loads(tf.read_text())
    tj["items"] += [{"id": "zzd1", "key": f"c{cid}:zz1", "text": "לשלוח חוזה חתום", "status": "open", "source": "chat", "chatId": cid},
                    {"id": "zzd2", "key": f"c{cid}:zz2", "text": "לשלם על החשבונית של ינואר", "status": "dismissed", "source": "chat", "chatId": cid}]
    tf.write_text(json.dumps(tj, ensure_ascii=False))
    sf = Path(os.environ["CRM_DATA_DIR"]) / "summaries.json"; sj = json.loads(sf.read_text())
    sj[str(cid)] = {**sj.get(str(cid), {}), "actionItems": ["לשלוח את החוזה החתום לדני", "לשלם את החשבונית של ינואר"], "updatedAt": "2099-01-01T00:00:00"}
    sf.write_text(json.dumps(sj, ensure_ascii=False))
    srv.harvest_tasks()
    mine = [x for x in json.loads(tf.read_text())["items"] if x.get("chatId") == cid]
    check("אותה משימה בניסוח אחר – לא נוצרת כפילות", sum(1 for x in mine if x["status"] == "open" and "חוזה" in x["text"]) == 1)
    check("משימה שהסרת – לא חוזרת גם בניסוח אחר", not any(x["status"] == "open" and "חשבונית" in x["text"] for x in mine))
    fake = {"type": "person", "lastFromMe": True, "lastAt": "2026-12-07T10:00:00", "ai": {"waitingOnMe": True}, "state": {}, "last30": 5}
    check("שיחה שהצד השני כתב בה לפני יותר מ-14 יום לא נחשבת 'ממתין לך' (עוברת לישנים)", not srv.is_waiting({**fake, "lastFromMe": False, "last30": 0, "lastAt": "2026-01-01T10:00:00"}))
    check("יש סנכרון מלא (בודק מחדש כל משימה פתוחה) ונקודת API שלו", callable(getattr(srv, "full_sync", None)) and req("/api/fullsync", None, token)[0] in (404, 405, 501))
    check("אחרי שענית (ההודעה האחרונה שלך) – לא 'ממתין לך' יותר", not srv.is_waiting(fake))
    import datetime as _dt
    now_s = _dt.datetime.now().isoformat(timespec="seconds")
    fresh = {**fake, "lastFromMe": False, "lastAt": now_s, "lastText": "מתי נוח לך לדבר מחר?"}
    check("הודעה חדשה מהצד השני – שוב 'ממתין לך'", srv.is_waiting(fresh))
    check("'תודה' / אימוג'י בלבד מהצד השני – לא 'ממתין לך'", not srv.is_waiting({**fresh, "lastText": "מלך תודה 🙏"}) and not srv.is_waiting({**fresh, "lastText": "👍"}))
    check("בקשה עם אימוג'י ('מחכה להצעה 🙏') – עדיין 'ממתין לך'", srv.is_waiting({**fresh, "lastText": "מחכה להצעה 🙏"}))
    check("שאלה עם תודה – עדיין 'ממתין לך'", srv.is_waiting({**fresh, "lastText": "תודה! ומתי נקבע?"}))
    check("מחכה יותר מ-14 יום – עובר ל'ממתינים ישנים' (לא בדף הבית ובמונים)",
          not srv.is_waiting({**fresh, "lastAt": "2026-01-01T10:00:00"}) and srv.is_waiting_raw({**fresh, "lastAt": "2026-01-01T10:00:00"}))
    check("שיחה שאין בה הודעות ב-30 יום לא מופיעה בכלל (גם לא בישנים)", not srv.is_waiting_raw({**fresh, "lastAt": "2025-01-01T10:00:00", "last30": 0}))
    df = Path(os.environ["CRM_DATA_DIR"]) / "drafts.json"
    chats_now = json.loads((Path(os.environ["CRM_DATA_DIR"]) / "chats.json").read_text())
    mine = next((c for c in chats_now if c.get("lastFromMe") and c.get("lastAt")), None)
    if mine:
        dj = json.loads(df.read_text()) if df.exists() else {}
        dj[str(mine["id"])] = {"text": "טיוטה ישנה", "mode": "reply", "at": "2000-01-01T00:00:00"}
        df.write_text(json.dumps(dj, ensure_ascii=False))
        got = next(c for c in srv.all_chats() if c["id"] == mine["id"])
        check("טיוטה ישנה נעלמת כשכבר ענית אחריה", got.get("draft") is None)
    theirs = next((c for c in chats_now if c.get("lastFromMe") is False and c.get("lastAt")), None)
    if theirs:
        dj = json.loads(df.read_text()) if df.exists() else {}
        dj[str(theirs["id"])] = {"text": "טיוטה לפני ההודעה האחרונה שלהם", "mode": "reply", "at": "2000-01-01T00:00:00"}
        df.write_text(json.dumps(dj, ensure_ascii=False))
        got = next(c for c in srv.all_chats() if c["id"] == theirs["id"])
        check("טיוטה שנכתבה לפני הודעה חדשה מהצד השני – לא מוצגת (ישנה)", got.get("draft") is None)
    cands = srv.relevance_candidates()
    sj2 = json.loads((Path(os.environ["CRM_DATA_DIR"]) / "summaries.json").read_text())
    stamps = [(sj2.get(str(c["id"])) or {}).get("updatedAt") or "" for c in cands]
    check("רענון אוטומטי: בדיקה מתגלגלת – קודם השיחות שלא נבדקו הכי הרבה זמן", stamps == sorted(stamps), f"{len(cands)} שיחות בתור")
    check("רענון אוטומטי וידני מעדכנים גם סטטוס פרויקטים", callable(getattr(srv, "refresh_projects", None)))

    print("\n== רענון: סמני קלט, שלבים וסנכרון מלא")
    msgs = [{"at": "2026-12-01T10:00:00"}, {"at": "2026-12-02T11:00:00"}]
    check("סמן קלט = ההודעה האחרונה שנשלחה ל-AI", srv.msg_input_cursor(msgs) == "2026-12-02T11:00:00")
    hot = {"lastAt": "2026-12-03T12:00:00"}
    check("סיכום נדרש כשיש הודעות אחרי הסמן", srv.chat_needs_resummary(hot, {"inputCursor": "2026-12-02T11:00:00"}))
    check("סיכום לא נדרש כשהסמן מכסה את השיחה", not srv.chat_needs_resummary(hot, {"inputCursor": "2026-12-03T12:00:00"}))
    check("דייג'סט נדרש אחרי הודעות חדשות", srv.chat_needs_digest(hot, {"inputCursor": "2026-12-01T00:00:00"}))
    since = srv.digest_since(0, {"inputCursor": "2026-12-01T10:00:00"}, "2026-12-02T09:00:00")
    check("דייג'סט מתחיל מהסמן האחרון (לא לפני)", since == "2026-12-02T09:00:00")
    idx = {1: {"lastAt": "2026-12-05T10:00:00"}, 2: {"lastAt": "2026-12-04T10:00:00"}}
    proj = {"chats": [1, 2], "ai": {"inputCursor": "2026-12-03T10:00:00"}}
    check("סטטוס פרויקט נדרש אחרי הודעה בשיחה מקושרת", srv.project_needs_status(proj, idx))
    check("סטטוס פרויקט מעודכן כשהסמן מכסה הכול", not srv.project_needs_status(
        {**proj, "ai": {"inputCursor": "2026-12-05T10:00:00"}}, idx))
    sf = Path(os.environ["CRM_DATA_DIR"]) / "settings.json"
    sj = json.loads(sf.read_text()) if sf.exists() else {}
    sj["fullSyncResume"] = {"ids": [cid], "started": "2026-12-09T00:00:00"}
    sf.write_text(json.dumps(sj, ensure_ascii=False))
    plan, resumed, _ = srv.full_sync_plan(120)
    check("סנכרון מלא שנעצר באמצע ממשיך מאותן שיחות", resumed and plan and plan[0]["id"] == cid, f"{len(plan)} שיחות")
    from unittest.mock import patch
    with patch.object(srv, "summarize", side_effect=RuntimeError("temporary provider error")):
        srv.full_sync()
    check("כשל ספק משאיר את השיחה לניסיון הבא", srv.settings().get("fullSyncResume", {}).get("ids") == [cid]
          and srv.STATUS["fullSync"].get("failed") == 1 and srv.settings().get("lastFullSync") == sj.get("lastFullSync"))
    with patch.object(srv, "summarize"):
        srv.full_sync()
    check("ניסיון מוצלח מנקה את תור הניסיון החוזר", not srv.settings().get("fullSyncResume") and not srv.STATUS["fullSync"].get("error"))
    check("שתי הודעות באותה שנייה מקבלות סמנים שונים", srv.chat_needs_resummary({**hot, "lastMessageId": 2},
          {"inputCursor": srv.msg_input_cursor([{"at":hot["lastAt"], "pk":1}])}))
    sj.pop("fullSyncResume", None); sf.write_text(json.dumps(sj, ensure_ascii=False))
    srv.set_refresh_stage("summaries", 2, 6, "סיכומים")
    check("שלב רענון נפרד בסטטוס", srv.STATUS.get("refreshStage") == "summaries" and srv.STATUS["refreshProgress"]["done"] == 2)
    srv.set_refresh_stage(None)
    check("סנכרון מלא POST מתחיל ברקע", req("/api/fullsync", {}, token)[0] == 200)

    print("\n== נתונים מוואטסאפ")
    st, chats, _ = req("/api/chats", token=token)
    check("רשימת שיחות נטענת", st == 200 and len(chats) == 4, f"{len(chats)} שיחות")
    people = [c for c in chats if c["type"] == "person"]
    need = people if run.source == "desktop" else [c for c in people if not str(c.get("jid", "")).endswith("@lid")]  # @lid: number hidden by WhatsApp
    check("לכל איש קשר יש מספר טלפון", all(c.get("phone") for c in need), f"{sum(1 for c in need if c.get('phone'))}/{len(need)}")
    recent = max(chats, key=lambda c: c.get("lastAt") or "")
    st, chat, _ = req(f"/api/chat/{recent['id']}", token=token)
    check("היסטוריית שיחה נטענת", st == 200 and chat["messages"], recent["name"][:30])
    st, stt, _ = req("/api/settings", token=token)
    check("סטטוס הזמינות של Whisper מדווח", st == 200 and isinstance(stt.get("whisper"), bool))

    print("\n== חיבורים, דוחות וניתוח נתונים")
    st, con_, _ = req("/api/connections", token=token)
    if run.source == "desktop":
        check("חיבור אפליקציית המחשב: קריאה פעילה", st == 200 and con_["desktop"]["dbOk"], con_["desktop"].get("error") or "")
    else:
        cov = con_["source"]["linked"]
        check("קריאה מהמכשיר המקושר פעילה", st == 200 and cov.get("exists") and not cov.get("error"), f"{cov.get('messages')} הודעות · {cov.get('historyDays')} ימים אחורה")
    check("ערוץ שליחה מוגדר", con_.get("sendVia") in ("desktop", "web", "linked"), con_.get("sendVia"))
    check("ערוץ שליחה לא חוקי נחסם", req("/api/connections", {"sendVia": "evil"}, token)[0] == 500)
    st, an, _ = req("/api/analytics?days=30", token=token)
    check("ניתוח נתונים: 30 ימים, מפת חום ושיחות מובילות", st == 200 and len(an["daily"]) == 30 and len(an["heat"]) == 7,
          f"שלחת {an['kpi']['sent']}, קיבלת {an['kpi']['received']}" if st == 200 else "")
    st, sch, _ = req("/api/reports-schedule", token=token)
    check("לוח זמנים לארבעת הדוחות", st == 200 and set(sch) == {"day_start", "day_end", "week_start", "week_end"})
    check("סוג דוח לא חוקי נחסם", req("/api/report/generate", {"kind": "../x"}, token)[0] == 500)

    print("\n== משימות ופיד")
    st, tasks, _ = req("/api/tasks", token=token)
    check("משימות נאספות", st == 200 and isinstance(tasks, list), f"{sum(1 for t in tasks if t['status'] == 'open')} פתוחות" if st == 200 else "")
    st, nt, _ = req("/api/tasks/add", {"text": "VALIDATION task"}, token)
    s1 = req("/api/tasks/update", {"id": nt.get("id"), "status": "done"}, token)[1]
    s2 = req("/api/tasks/update", {"id": nt.get("id"), "status": "open"}, token)[1]
    s3 = req("/api/tasks/update", {"id": nt.get("id"), "status": "dismissed"}, token)[1]
    check("משימה: הוספה, ביצעתי, ביטול והסרה", st == 200 and s1.get("status") == "done" and s2.get("status") == "open" and s3.get("status") == "dismissed")
    b1 = req("/api/tasks/bulk", {"ids": [nt.get("id")], "status": "open"}, token)[1]
    b2 = req("/api/tasks/bulk", {"ids": [nt.get("id")], "status": "dismissed"}, token)[1]
    check("הסרה/החזרה של כמה משימות יחד (ישנות)", b1.get("updated") == 1 and b2.get("updated") == 1)
    check("סטטוס לא חוקי בפעולה מרובה נחסם", req("/api/tasks/bulk", {"ids": [nt.get("id")], "status": "evil"}, token)[0] == 500)
    st, h0, _ = req("/api/home", token=token)
    ids = ",".join(str(w["id"]) for w in h0["watched"][:3]) or ",".join(str(c["id"]) for c in chats if c["type"] == "group")[:200]
    st, fd, _ = req(f"/api/feed?chats={ids}&limit=5&days=28", token=token)
    check("פיד תמונות נטען (עם סינון ימים)", st == 200 and isinstance(fd, list), f"{len(fd)} פריטים" if st == 200 else "")
    if st == 200 and fd:
        pk = fd[0]["pk"]
        check("תמונה בלי עוגייה נחסמת (401)", req(f"/api/media/{pk}", raw=True)[0] == 401)
        st, body, hd = req(f"/api/media/{pk}", headers=cookie, raw=True)
        check("תמונה עם עוגייה נטענת (+nosniff)", st == 200 and len(body) > 100 and hd.get("X-Content-Type-Options") == "nosniff")
        check("Range לא תקין לא מפיל את השרת", req(f"/api/media/{pk}", headers={**cookie, "Range": "bytes=abc-"}, raw=True)[0] in (200, 206, 416))
    check("ניסיון לקרוא קובץ מחוץ לוואטסאפ נחסם", srv.media_path("../../../../etc/passwd") is None)

    print("\n== דף בית, לקוחות, פרויקטים וזיכרון (על העותק)")
    check("בחירת הפיד נשמרת", isinstance(h0.get("feed"), list))
    person = next(c for c in sorted(people, key=lambda c: c.get("lastAt") or "", reverse=True))
    group = next(c for c in sorted((c for c in chats if c["type"] == "group"), key=lambda c: c.get("lastAt") or "", reverse=True))
    live = req("/api/home", token=token)[1]
    keep = {k: v for k, v in live.items() if k not in ("newCounts", "digests", "warning")}
    cl = {"pid": "zzvalidclient", "name": "VALIDATION client", "kind": "לקוח", "stage": "בשיחה", "chats": [person["id"], group["id"]],
          "roles": {str(person["id"]): "מקבל החלטות", str(group["id"]): "קבוצת עבודה"}, "tasks": [{"id": "t1", "t": "x", "done": False}], "log": []}
    pr = {"pid": "zzvalidproj", "name": "VALIDATION project", "kind": "פרויקט", "stage": "בביצוע", "clientPid": "zzvalidclient",
          "chats": [person["id"], group["id"]], "tasks": [], "log": [], "due": 20261231}
    st, _, _ = req("/api/home", {"home": dict(keep, projects=keep["projects"] + [cl, pr])}, token)
    got = {p["pid"]: p for p in req("/api/home", token=token)[1]["projects"]}
    check("לקוח ופרויקט נשמרים (כמה אנשים + קבוצה, תפקידים)", st == 200 and len(got.get("zzvalidclient", {}).get("chats", [])) == 2
          and got["zzvalidclient"]["roles"].get(str(group["id"])) == "קבוצת עבודה")
    check("פרויקט מקושר ללקוח", got.get("zzvalidproj", {}).get("clientPid") == "zzvalidclient")
    check("נתון לא תקין מנוקה (תאריך מספרי)", got.get("zzvalidproj", {}).get("due") == "")
    check("שמירה חלקית לא מוחקת שדות (פיד נשמר)", req("/api/home", {"home": {"collapsed": []}}, token)[0] == 200
          and req("/api/home", token=token)[1].get("feed") == h0.get("feed"))
    # Two tabs edit different fields of a project from the same baseline.
    import copy
    base = list(got.values())
    first, second = copy.deepcopy(base), copy.deepcopy(base)
    first[0]["name"] = "Synthetic rename"
    second[0]["company"] = "Synthetic company"
    post_projects = lambda rows: req("/api/home", {"home": {"projects": rows}, "previous": {"projects": base}}, token)[0]
    check("עריכות בשדות שונים משתי לשוניות נשמרות", post_projects(first) == 200 and post_projects(second) == 200
          and any(p["name"] == "Synthetic rename" and p["company"] == "Synthetic company" for p in req("/api/home", token=token)[1]["projects"]))
    second[0]["name"] = "Conflicting rename"
    check("התנגשות עריכה מוחזרת ללשונית", post_projects(second) == 409)

    check("משימות ממשיכות לעבוד גם עם נתונים חריגים", req("/api/tasks", token=token)[0] == 200)
    st, _, _ = req("/api/memory", {"id": "proj_zzvalidproj", "text": "זיכרון בדיקה"}, token)
    check("זיכרון פרויקט נשמר ונקרא", st == 200 and req("/api/memory/proj_zzvalidproj", token=token)[1].get("text") == "זיכרון בדיקה")
    check("זיכרון הפרויקט מופיע בדף הזיכרון", any(x["key"] == "proj_zzvalidproj" for x in req("/api/memories", token=token)[1]))
    check("מפתח זיכרון לא חוקי נחסם", req("/api/memory", {"id": "../../etc", "text": "x"}, token)[0] == 500)
    st, _, _ = req("/api/state", {"id": person["id"], "handledAt": time.strftime("%Y-%m-%dT%H:%M:%S"), "handledNote": ""}, token)
    check("כפתור 'טיפלתי' נשמר", st == 200 and any(c["id"] == person["id"] and c["state"].get("handledAt") for c in req("/api/chats", token=token)[1]))
    check("'טיפלתי' לשיחה לא קיימת נחסם", req("/api/state", {"id": "abc", "handledAt": "x"}, token)[0] == 500)

    if AI:
        print("\n== בדיקות AI (Claude מקומי)")
        assert req("/api/ai-settings", {"enabled": True, "scope": "all", "reports": True,
                                         "context": {"projects": True}}, token)[0] == 200
        biz = next((c for c in chats if (c.get("ai") or {}).get("category") == "לקוח/עסקי" and c.get("phone")), person)
        t = time.time(); st, a, _ = req("/api/project/autofill", {"id": biz["id"], "mode": "client"}, token)
        check("מילוי אוטומטי של ליד/לקוח", st == 200 and a.get("name") and a.get("kind") in ("ליד", "לקוח") and isinstance(a.get("keyPoints"), list),
              f"{a.get('name')} · {time.time() - t:.0f}s" if st == 200 else str(a)[:80])
        st, a, _ = req("/api/project/autofill", {"id": biz["id"], "mode": "project"}, token)
        check("מילוי אוטומטי של פרויקט", st == 200 and a.get("kind") == "פרויקט")
        st, d, _ = req("/api/draft", {"id": person["id"], "mode": "reply"}, token)
        check("טיוטת תשובה", st == 200 and len(d.get("text", "")) > 2, d.get("text", "")[:50] if st == 200 else "")
        st, ps, _ = req("/api/project/status", {"pid": "zzvalidproj"}, token)
        check("תמונת מצב לפרויקט עם כמה שיחות", st == 200 and len(ps.get("text", "")) > 10)
        check("תמונת המצב נשמרה בלי לדרוס שינויים אחרים", req("/api/home", token=token)[1].get("feed") == h0.get("feed"))
        st, lp, _ = req("/api/learn", {"id": person["id"]}, token)
        check("לימוד לזיכרון מחזיר הצעה (לא נשמר בלי אישור)", st == 200 and "proposal" in lp)
        st, dg, _ = req("/api/digest", {"id": group["id"]}, token)
        check("סיכום 'מה חדש' לקבוצה", st == 200 and dg.get("text"))
        st, rp, _ = req("/api/report/generate", {"kind": "day_end"}, token)
        check("דוח סוף יום נוצר עם מבנה מלא", st == 200 and "##" in rp.get("text", "") and "tasksOpen" in rp.get("stats", {}))


def run_linked_only(tmp):
    print("\n== קריאה מהמכשיר המקושר (גם בלי אפליקציית וואטסאפ במחשב)")
    # 1) the bridge's store code turns WhatsApp events into store.db
    store = tmp / "fixture" / "store.db"
    stats, err = make_linked_store(tmp, store)
    check("אירועי וואטסאפ נשמרים במאגר המכשיר המקושר (bridge/store.mjs)", stats and stats["chats"] == 4 and stats["messages"] == 11,
          err or f"{stats['chats']} שיחות, {stats['messages']} הודעות · כפילות, סטטוס ותגובה לא נשמרו")
    if not stats:
        return
    # 2) Mac WITH WhatsApp Desktop + a linked store: Desktop stays primary
    (tmp / "data" / "linked").mkdir(exist_ok=True)
    for f in ("store.db-wal", "store.db-shm"):
        (tmp / "data" / "linked" / f).unlink(missing_ok=True)
    shutil.copy2(store, tmp / "data" / "linked" / "store.db")  # replaces the copy of your own store, if any
    token = login(tmp / "data", BASE)
    st, cn, _ = req("/api/connections", token=token)
    pref = (cn.get("source") or {}).get("pref") if st == 200 else None
    if st == 200 and cn["desktop"]["present"]:
        check("כשיש גם אפליקציית מחשב וגם מכשיר מקושר – המחשב נשאר המקור", cn["source"]["active"] == ("desktop" if pref == "auto" else pref)
              and cn["source"]["linked"].get("messages") == 11, f"מקור: {cn['source']['active']} (הגדרה: {pref})")
    else:
        print("  ℹ️  אין אפליקציית וואטסאפ במחשב – בדיקת 'המחשב נשאר המקור' דולגה")

    # 3) Mac WITHOUT WhatsApp Desktop: a fresh CRM that reads only from the linked device's store
    ldata = tmp / "linked-only" / "data"
    (ldata / "linked").mkdir(parents=True)
    shutil.copy2(store, ldata / "linked" / "store.db")
    before = sha(ldata / "linked" / "store.db")
    no_desktop = str(tmp / "linked-only" / "no-whatsapp-desktop" / "ChatStorage.sqlite")
    proc = start_test_server(tmp, LINKED_PORT, ldata, {"CRM_WA_DB": no_desktop})
    lt = login(ldata, LBASE)
    L = lambda path, body=None: req(path, body, lt, base=LBASE)
    try:
        st, cn, _ = L("/api/connections")
        cov = (cn.get("source") or {}).get("linked") or {} if st == 200 else {}
        check("בלי אפליקציית מחשב: הקריאה עוברת אוטומטית למכשיר המקושר", st == 200 and cn["source"]["active"] == "linked"
              and cn["desktop"]["present"] is False)
        check("עמוד החיבורים מציג כיסוי: שיחות, הודעות ועומק היסטוריה", cov.get("chats") == 4 and cov.get("messages") == 11
              and cov.get("historyDays", 0) >= 2 and cov.get("fullHistory") is True, f"{cov.get('chats')} שיחות · {cov.get('messages')} הודעות · {cov.get('historyDays')} ימים אחורה")
        st, chats, _ = L("/api/chats")
        by = {c["name"]: c for c in chats} if st == 200 else {}
        check("רשימת שיחות נבנית מהמכשיר המקושר (אותם שדות)", st == 200 and set(by) == {"VALID Dana", "VALID Avi", "VALID Family", "VALID Private"}
              and all(c["id"] >= 10_000_000 and {"lastAt", "lastText", "lastFromMe", "total", "last30", "phone", "jid"} <= set(c) for c in chats),
              ", ".join(sorted(by)))
        dana, avi, fam, priv = (by.get(k, {}) for k in ("VALID Dana", "VALID Avi", "VALID Family", "VALID Private"))
        check("אותו אדם לפי @lid ולפי מספר טלפון = שיחה אחת עם מספר", dana.get("phone") == "+972500000901" and dana.get("total") == 3
              and dana.get("lastFromMe") is False, f"{dana.get('phone')} · {dana.get('total')} הודעות")
        check("שמות: שמור באנשי קשר, שם בוואטסאפ, נושא קבוצה וחברים", avi.get("phone") == "+972500000902" and fam.get("type") == "group"
              and fam.get("members") == 2 and priv.get("phone") is None and str(priv.get("jid", "")).endswith("@lid"))
        st, g, _ = L(f"/api/chat/{fam.get('id')}")
        msgs = g.get("messages", []) if st == 200 else []
        check("היסטוריית קבוצה: סדר, שולחים, עריכה ומחיקה", [(m["from"], m["text"]) for m in msgs] == [
              ("VALID Moshe", "מחר אסיפת הורים ב-18:00"), ("VALID Rina", "אני מביאה עוגה"), (None, "אגיע"), ("VALID Rina", "[הודעה נמחקה]")]
              and [m["me"] for m in msgs] == [False, False, True, False], " | ".join(m["text"] for m in msgs)[:90])
        st, b, _ = L(f"/api/chat/{avi.get('id')}")
        texts = [m["text"] for m in b.get("messages", [])] if st == 200 else []
        check("סוג מדיה נשמר (הודעה קולית, תמונה) בלי להוריד קבצים", texts[:2] == ["🎤 הודעה קולית (9 שנ׳) - אין תמלול", "[תמונה] התמונה"], " | ".join(texts))
        st, an, _ = L("/api/analytics?days=30")
        check("ניתוח נתונים מהמכשיר המקושר", st == 200 and an["kpi"]["sent"] == 3 and an["kpi"]["received"] == 8 and len(an["daily"]) == 30,
              f"שלחת {an['kpi']['sent']}, קיבלת {an['kpi']['received']}" if st == 200 else "")
        L("/api/home", {"home": {"watched": [{"id": fam.get("id"), "folder": "בדיקה"}]}})
        st, h, _ = L("/api/home")
        check("קבוצות במעקב: ספירת הודעות חדשות", st == 200 and h.get("newCounts", {}).get(str(fam.get("id"))) == 3 and not h.get("warning"))
        st, fd, _ = L(f"/api/feed?chats={fam.get('id')}&limit=5")
        check("פיד תמונות לא נשבר (אין קבצי מדיה במכשיר המקושר)", st == 200 and fd == [])
        st, stt, _ = L("/api/settings")
        check("ברירת מחדל לשליחה: המכשיר המקושר", st == 200 and stt.get("sendVia") == "linked")
        check("מקור קריאה לא חוקי נחסם", L("/api/connections", {"readFrom": "evil"})[0] == 500)
        payload = {"id": dana.get("id"), "text": "VALIDATION", "mode": "send", "via": "linked"}
        _, intent, _ = L("/api/send/prepare", payload)
        st, r, _ = L("/api/send", {**payload, **intent, "approved": True})
        check("מכשיר מקושר מנותק + אין אפליקציה: השליחה נעצרת עם הסבר (לא נפתח כלום)", st == 500 and "לא מחובר" in str(r.get("error")))
        # in-process: reports and the safety of the store connection
        old = {k: os.environ.get(k) for k in ("CRM_DATA_DIR", "CRM_SOURCE")}
        os.environ.update(CRM_DATA_DIR=str(ldata), CRM_SOURCE="linked")
        try:
            import importlib.util
            spec = importlib.util.spec_from_file_location("crm_server_linked", HERE / "server.py")
            lsrv = importlib.util.module_from_spec(spec); spec.loader.exec_module(lsrv)
            from unittest.mock import patch
            with patch.object(lsrv, "bridge") as mock_bridge, patch.object(lsrv.subprocess, "run"), patch.object(lsrv, "watch_for_send"):
                result = lsrv.send(dana["id"], "synthetic draft", False, via="linked")
                check("הכנה בלבד לעולם אינה מפעילה את גשר השליחה", result["status"] == "prefilled" and not mock_bridge.called)
            changed = {**payload, "text": "different", **L("/api/send/prepare", payload)[1], "approved": True}
            check("אישור לא תקף לאחר שינוי טקסט", L("/api/send", changed)[0] == 400)
            check("אישור שליחה הוא חד פעמי", L("/api/send", {**payload, **intent, "approved": True})[0] == 400)
            check("דוחות אינם כוללים שיחות ללא אישור", lsrv.report_data("day_end")["waitingCount"] == 0)
            lsrv.save_ai_settings({"enabled": True, "scope": "all", "reports": True})
            rd = lsrv.report_data("day_end")
            check("נתוני דוחות נבנים מהמכשיר המקושר", rd["waitingCount"] >= 2 and "sentMessages" in rd["activity"], f"{rd['waitingCount']} ממתינים")
            check("שליחה לאיש קשר שמספרו מוסתר (@lid) אפשרית דרך המכשיר המקושר", lsrv.jid_for(priv) == priv.get("jid"))
            con = lsrv.db()
            try:
                con.execute("DELETE FROM main.messages"); wrote = True
            except sqlite3.OperationalError:
                wrote = False
            con.close()
            check("מאגר המכשיר המקושר נפתח לקריאה בלבד (מחיקה נכשלת)", not wrote)
        finally:
            for k, v in old.items():
                os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
    finally:
        stop_test_server(proc, LINKED_PORT)
    check("ה-CRM לא שינה את מאגר המכשיר המקושר", sha(ldata / "linked" / "store.db") == before)


if __name__ == "__main__":
    main()
