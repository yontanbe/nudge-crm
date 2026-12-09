#!/usr/bin/env python3
"""Synthetic privacy / security tests. No real data, no live CRM, no WhatsApp, no Claude:
a TEST server runs on a free port with a temporary data folder, a synthetic linked-device store (built by
bridge/store.mjs from made-up events), a fake `claude` that only records prompts, and a dead bridge port.

Covers: separate credentials (bootstrap key / session / API token / bridge token), linked-account isolation that
fails closed and moves data aside without deleting it, no disappearing / view-once storage, no message bodies in the
bridge event log, AI opt-in with per-chat scope and context choices, and voice-transcription path containment.

Run: python3 tests/test_privacy.py      (needs Node 22.13+ for the store checks)
"""
import json, os, re, shutil, socket, sqlite3, subprocess, sys, tempfile, time, unittest, urllib.error, urllib.parse, urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
import crm_auth  # noqa: E402

NODE = next((str(p) for p in (shutil.which("node"), Path.home() / ".local/node/bin/node", "/opt/homebrew/bin/node") if p and Path(p).exists()), None)
ACCT_A, ACCT_B = "972500000001", "972500000002"
DEAD_BRIDGE = "http://127.0.0.1:9"

STORE_FIXTURE = r'''
const [mod, file, me] = process.argv.slice(2)
const { openStore } = await import(mod)
const st = openStore(file)
const now = Math.floor(Date.now() / 1000)
const P = '972500000111@s.whatsapp.net'; const Q = '972500000222@s.whatsapp.net'
st.history({ contacts: [{ id: P, notify: 'SYN Person' }, { id: Q, notify: 'SYN Other' }], chats: [{ id: P }, { id: Q }], messages: [
  { key: { remoteJid: P, id: 'p1', fromMe: false }, messageTimestamp: now - 600, message: { conversation: 'SYN hello, can you send the offer?' } },
  { key: { remoteJid: Q, id: 'q1', fromMe: false }, messageTimestamp: now - 500, message: { conversation: 'SYN other chat text' } }] })
if (me) st.setMeta('me', { id: me, name: 'SYN' })
console.log(JSON.stringify(st.stats()))
st.close()
'''

TRANSIENT_FIXTURE = r'''
const [mod, file] = process.argv.slice(2)
const { openStore, isTransient } = await import(mod)
const st = openStore(file)
const now = Math.floor(Date.now() / 1000)
const J = '972500000333@s.whatsapp.net'
const msgs = [
  { key: { remoteJid: J, id: 'keep', fromMe: false }, messageTimestamp: now, message: { conversation: 'SYN normal message' } },
  { key: { remoteJid: J, id: 'e1', fromMe: false }, messageTimestamp: now, message: { ephemeralMessage: { message: { conversation: 'SYN EPHEMERAL WRAPPED' } } } },
  { key: { remoteJid: J, id: 'e2', fromMe: false }, messageTimestamp: now, message: { extendedTextMessage: { text: 'SYN EPHEMERAL CTX', contextInfo: { expiration: 604800 } } } },
  { key: { remoteJid: J, id: 'e3', fromMe: false }, messageTimestamp: now, ephemeralDuration: 86400, message: { conversation: 'SYN EPHEMERAL INFO' } },
  { key: { remoteJid: J, id: 'v1', fromMe: false }, messageTimestamp: now, message: { viewOnceMessageV2: { message: { imageMessage: { caption: 'SYN VIEWONCE V2' } } } } },
  { key: { remoteJid: J, id: 'v2', fromMe: false }, messageTimestamp: now, message: { imageMessage: { caption: 'SYN VIEWONCE FLAG', viewOnce: true } } },
  { key: { remoteJid: J, id: 'v3', fromMe: true }, messageTimestamp: now, message: { deviceSentMessage: { message: { viewOnceMessage: { message: { videoMessage: { caption: 'SYN VIEWONCE SENT' } } } } } } }
]
st.messages(msgs, 'notify')
st.history({ messages: [{ key: { remoteJid: J, id: 'h1', fromMe: false }, messageTimestamp: now, message: { ephemeralMessage: { message: { conversation: 'SYN EPHEMERAL HISTORY' } } } }] })
console.log(JSON.stringify({ stats: st.stats(), plain: isTransient({ conversation: 'x' }) }))
st.close()
'''

PRIVACY_FIXTURE = r'''
const [mod, dir] = process.argv.slice(2)
const p = await import(mod)
const fs = await import('node:fs'); const path = await import('node:path')
const out = {}
out.line = JSON.parse(p.eventLine({ at: 'x', type: 'message', jid: '972500000111@s.whatsapp.net', fromMe: true, text: 'SYN BODY' }))
out.conn = JSON.parse(p.eventLine({ type: 'conn', code: 401, msg: 'closed for 972500000111' }))
const log = path.join(dir, 'events.jsonl')
fs.writeFileSync(log, [JSON.stringify({ at: '1', type: 'message', jid: 'a@s.whatsapp.net', text: 'SYN OLD BODY' }), JSON.stringify({ at: '2', type: 'sent', jid: 'b@g.us', text: 'SYN OLD SENT' }), 'not json', JSON.stringify({ at: '3', type: 'open' })].join('\n') + '\n')
out.scrubbed = p.scrubEventLog(log)
out.log = fs.readFileSync(log, 'utf8')
out.mode = (fs.statSync(log).mode & 0o777).toString(8)
out.tokenGood = p.tokenOk('a'.repeat(40), 'a'.repeat(40)); out.tokenBad = p.tokenOk('b'.repeat(40), 'a'.repeat(40))
out.tokenShort = p.tokenOk('', ''); out.tokenType = p.tokenOk(undefined, 'a'.repeat(40))
out.acct = p.accountOf('972500000001:12@s.whatsapp.net')
const db = path.join(dir, 'store.db')
fs.writeFileSync(db, 'A-DATA'); fs.writeFileSync(db + '-wal', 'A-WAL')
const kA = p.accountKey('972500000001'); const kB = p.accountKey('972500000002')
out.first = p.swapStore(db, kA, kB)
out.afterFirst = { live: fs.existsSync(db), asideA: fs.readFileSync(path.join(dir, 'accounts', kA + '.db'), 'utf8'), asideWal: fs.existsSync(path.join(dir, 'accounts', kA + '.db-wal')) }
fs.writeFileSync(db, 'B-DATA')
out.back = p.swapStore(db, kB, kA)
out.afterBack = { live: fs.readFileSync(db, 'utf8'), wal: fs.readFileSync(db + '-wal', 'utf8'), asideB: fs.readFileSync(path.join(dir, 'accounts', kB + '.db'), 'utf8') }
console.log(JSON.stringify(out))
'''

FAKE_CLAUDE = '''#!/usr/bin/env python3
import os, sys, uuid
d = os.environ["CRM_TEST_PROMPTS"]
open(os.path.join(d, uuid.uuid4().hex + ".txt"), "w").write(sys.stdin.read())
print("SYN draft reply")
'''


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def node(script, *args, cwd):
    f = Path(cwd) / f"fx-{abs(hash(script))}.mjs"
    f.write_text(script)
    r = subprocess.run([NODE, "--no-warnings", str(f), *map(str, args)], capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise AssertionError(r.stderr[-800:])
    return json.loads(r.stdout.strip().splitlines()[-1])


class Http:
    def __init__(self, base):
        self.base = base

    def req(self, path, body=None, headers=None):
        h = {"Content-Type": "application/json", **(headers or {})}
        r = urllib.request.Request(self.base + path, data=json.dumps(body).encode() if body is not None else None, headers=h,
                                   method="POST" if body is not None else "GET")

        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a, **k):
                return None
        try:
            with urllib.request.build_opener(NoRedirect).open(r, timeout=60) as resp:
                raw = resp.read()
                return resp.status, raw, resp.headers
        except urllib.error.HTTPError as e:
            return e.code, e.read(), e.headers

    def json(self, path, body=None, headers=None):
        st, raw, hd = self.req(path, body, headers)
        try:
            return st, json.loads(raw)
        except Exception:
            return st, raw.decode(errors="replace")


@unittest.skipUnless(NODE, "Node.js 22.13+ is needed to build the synthetic linked store")
class PrivacyServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="crm-privacy-test-"))
        cls.data = cls.tmp / "data"
        (cls.data / "linked").mkdir(parents=True)
        (cls.tmp / "wa").mkdir()
        cls.prompts = cls.tmp / "prompts"
        cls.prompts.mkdir()
        cls.store = cls.data / "linked" / "store.db"
        node(STORE_FIXTURE, (HERE / "bridge" / "store.mjs").as_uri(), cls.store, ACCT_A + ":7@s.whatsapp.net", cwd=cls.tmp)
        fake = cls.tmp / "claude"
        fake.write_text(FAKE_CLAUDE)
        fake.chmod(0o700)
        cls.port = free_port()
        cls.env = {**os.environ, "CRM_DATA_DIR": str(cls.data), "CRM_PORT": str(cls.port), "CRM_TEST": "1",
                   "CRM_BRIDGE_URL": DEAD_BRIDGE, "CRM_WA_DB": str(cls.tmp / "wa" / "ChatStorage.sqlite"),
                   "CRM_SOURCE": "linked", "CRM_CLAUDE_BIN": str(fake), "CRM_TEST_PROMPTS": str(cls.prompts)}
        for k in ("CRM_ALLOWED_EMAIL", "CRM_TUNNEL_HOST"):
            cls.env.pop(k, None)
        (cls.data / ".token").write_text("L" * 43)  # a leftover all-in-one token from an older version
        cls.proc = subprocess.Popen([sys.executable, str(HERE / "server.py")], env=cls.env, cwd=str(cls.tmp),
                                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        cls.http = Http(f"http://127.0.0.1:{cls.port}")
        for _ in range(60):
            try:
                urllib.request.urlopen(cls.http.base + "/", timeout=1)
            except urllib.error.HTTPError:
                break
            except Exception:
                time.sleep(0.25)
        else:
            cls.proc.kill()
            raise RuntimeError("test server did not start: " + cls.proc.stderr.read().decode()[-800:])
        cls.chats = None

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        try:
            cls.proc.wait(5)
        except Exception:
            cls.proc.kill()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    # ---- helpers ----
    def mint(self, ttl=crm_auth.BOOT_TTL):
        r = subprocess.run([sys.executable, str(HERE / "crm_auth.py"), "mint", "--ttl", str(ttl)], env=self.env,
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.strip()

    def login(self):
        st, _, hd = self.http.req("/?k=" + self.mint())
        self.assertEqual(st, 302)
        cookie = hd["Set-Cookie"].split(";", 1)[0]
        st, page, _ = self.http.req("/", headers={"Cookie": cookie})
        self.assertEqual(st, 200)
        token = re.search(r'const TOKEN\s*=\s*"([^"]+)"', page.decode()).group(1)
        return {"Cookie": cookie, "X-CRM-Token": token}

    def session(self):
        if not getattr(type(self), "_s", None):
            type(self)._s = self.login()
        return type(self)._s

    def api(self, path, body=None, s=None):
        return self.http.json(path, body, s or self.session())

    def linked_chats(self):
        st, chats = self.api("/api/chats")
        self.assertEqual(st, 200, chats)
        return sorted((c for c in chats if c["id"] >= 10_000_000), key=lambda c: c["id"])

    def set_store_account(self, acct):
        con = sqlite3.connect(str(self.store))
        con.execute("INSERT OR REPLACE INTO meta(k, v) VALUES ('me', ?)", (json.dumps({"id": acct + ":7@s.whatsapp.net"}),))
        con.commit()
        con.close()

    def prompts_sent(self):
        return [p.read_text() for p in sorted(self.prompts.glob("*.txt"), key=lambda p: p.stat().st_mtime)]

    # ---- 1. credentials ----
    def test_10_page_locked_and_bootstrap_is_one_time(self):
        self.assertEqual(self.http.req("/")[0], 401)
        key = self.mint()
        st, _, hd = self.http.req("/?k=" + key)
        self.assertEqual(st, 302)
        sc = hd["Set-Cookie"]
        self.assertIn("HttpOnly", sc)
        self.assertIn("SameSite=Strict", sc)
        self.assertNotIn(key, sc, "session cookie must not be the bootstrap key")
        self.assertEqual(self.http.req("/?k=" + key)[0], 401, "a bootstrap key works only once")
        self.assertEqual(self.http.req("/?k=" + "x" * 43)[0], 401)
        self.assertFalse((self.data / ".token").exists(), "the old all-in-one token is retired")
        self.assertEqual(self.http.req("/?k=" + "L" * 43)[0], 401, "the old token is not accepted as a key")
        boot = self.data / ".bootstrap"
        self.assertEqual(boot.stat().st_mode & 0o777, 0o700)
        self.assertFalse(any(key in f.name or key in f.read_text() for f in boot.iterdir()), "only a hash of the key is stored")

    def test_11_expired_bootstrap_key_is_refused(self):
        key = self.mint(ttl=30)
        f = self.data / ".bootstrap" / crm_auth._h(key)
        f.write_text(str(int(time.time()) - 5))
        self.assertEqual(self.http.req("/?k=" + key)[0], 401)
        self.assertFalse(f.exists(), "an expired key is spent, too")

    def test_12_api_needs_session_and_its_own_token(self):
        s = self.login()
        bridge_token = (self.data / ".bridge-token").read_text().strip()
        st, page, _ = self.http.req("/", headers={"Cookie": s["Cookie"]})
        self.assertNotIn(bridge_token, page.decode(), "the bridge token never reaches the browser")
        self.assertNotEqual(s["X-CRM-Token"], bridge_token)
        self.assertNotIn(s["X-CRM-Token"], s["Cookie"])
        self.assertEqual(self.http.req("/api/status", headers=s)[0], 200)
        self.assertEqual(self.http.req("/api/status", headers={"X-CRM-Token": s["X-CRM-Token"]})[0], 401, "token without session")
        self.assertEqual(self.http.req("/api/status", headers={"Cookie": s["Cookie"]})[0], 401, "session without token")
        self.assertEqual(self.http.req("/api/status", headers={"Cookie": s["Cookie"], "X-CRM-Token": bridge_token})[0], 401, "bridge token is not an API token")
        other = self.login()
        self.assertEqual(self.http.req("/api/status", headers={"Cookie": other["Cookie"], "X-CRM-Token": s["X-CRM-Token"]})[0], 401,
                         "one session's API token does not work with another session")
        self.assertEqual(self.http.req("/api/tasks/add", {"text": "x"}, {**s, "Origin": "https://evil.example"})[0], 403, "foreign Origin")
        sessions = self.data / ".sessions.json"
        self.assertEqual(sessions.stat().st_mode & 0o777, 0o600)
        self.assertNotIn(s["Cookie"].split("=", 1)[1], sessions.read_text(), "sessions are stored hashed")
        self.assertEqual((self.data / ".bridge-token").stat().st_mode & 0o777, 0o600)

    def test_13_revoke_other_sessions(self):
        a, b = self.login(), self.login()
        st, r = self.http.json("/api/session/revoke-others", {}, a)
        self.assertEqual(st, 200)
        self.assertGreaterEqual(r["revoked"], 1)
        self.assertEqual(self.http.req("/api/status", headers=b)[0], 401)
        self.assertEqual(self.http.req("/api/status", headers=a)[0], 200)
        type(self)._s = a

    def test_14_launchers_and_bridge_use_their_own_credentials(self):
        for f in ("open-crm.sh", "tunnel.sh"):
            src = (HERE / f).read_text()
            self.assertNotIn("data/.token", src, f)
            self.assertIn("crm_auth.py\" mint", src, f)
        self.assertIn("--ttl 900", (HERE / "tunnel.sh").read_text())
        b = (HERE / "bridge" / "index.mjs").read_text()
        self.assertIn("'.bridge-token'", b)
        self.assertIn("x-bridge-token", b)
        self.assertNotIn("'.token'", b)
        self.assertIn('"X-Bridge-Token": BRIDGE_TOKEN', (HERE / "server.py").read_text())

    # ---- 2. AI opt-in ----
    def test_20_ai_is_off_until_opted_in(self):
        st, s = self.api("/api/settings")
        self.assertEqual(st, 200)
        self.assertFalse(s["ai"]["enabled"])
        self.assertFalse(any(s["ai"]["context"].values()))
        self.assertFalse(s["ai"]["background"])
        chat = self.linked_chats()[0]
        self.assertFalse(chat["aiAllowed"])
        before = len(self.prompts_sent())
        for path, body in (("/api/draft", {"id": chat["id"], "mode": "reply"}), ("/api/summarize", {"id": chat["id"]}),
                           ("/api/learn", {"id": chat["id"]}), ("/api/digest", {"id": chat["id"]}),
                           ("/api/report/generate", {"kind": "day_end"})):
            st, r = self.api(path, body)
            self.assertEqual(st, 403, (path, r))
        self.assertEqual(len(self.prompts_sent()), before, "nothing reached Claude")

    def test_21_ai_scope_and_context_are_enforced(self):
        a, b = self.linked_chats()[:2]
        (self.data / "memory").mkdir(exist_ok=True)
        (self.data / "memory" / f"{a['id']}.md").write_text("SYN-MEMORY-MARKER")
        (self.data / "memory" / "global.md").write_text("SYN-ABOUT-ME-MARKER")
        self.assertEqual(self.api("/api/ai-settings", {"enabled": True})[0], 200)
        st, r = self.api("/api/draft", {"id": a["id"], "mode": "reply"})
        self.assertEqual(st, 403, "enabled, but no chat chosen yet")
        st, s = self.api("/api/ai-settings", {"chat": a["id"], "on": True})
        self.assertEqual(s["chats"], [a["id"]])
        st, r = self.api("/api/draft", {"id": a["id"], "mode": "reply"})
        self.assertEqual(st, 200, r)
        p = self.prompts_sent()[-1]
        self.assertIn("SYN hello", p)
        self.assertNotIn("SYN-MEMORY-MARKER", p, "memory is off by default")
        self.assertNotIn("SYN-ABOUT-ME-MARKER", p, "about-me is off by default")
        self.assertNotIn("SYN other chat text", p)
        self.assertEqual(self.api("/api/draft", {"id": b["id"], "mode": "reply"})[0], 403, "chat outside the scope")
        self.api("/api/ai-settings", {"context": {"memory": True, "aboutMe": True}})
        self.assertEqual(self.api("/api/draft", {"id": a["id"], "mode": "reply"})[0], 200)
        p = self.prompts_sent()[-1]
        self.assertIn("SYN-MEMORY-MARKER", p)
        self.assertIn("SYN-ABOUT-ME-MARKER", p)
        self.assertEqual(self.api("/api/report/generate", {"kind": "day_end"})[0], 403, "reports need their own opt-in")
        self.assertEqual(self.api("/api/project/status", {"pid": "nope"})[0] in (403, 500), True)
        by = {c["id"]: c for c in self.linked_chats()}
        self.assertTrue(by[a["id"]]["aiAllowed"])
        self.assertFalse(by[b["id"]]["aiAllowed"])
        for bad in ({"enabled": "yes"}, {"scope": "everything"}, {"context": {"secrets": True}}, {"chat": "x", "on": True}):
            self.assertEqual(self.api("/api/ai-settings", bad)[0], 500, bad)
        self.api("/api/ai-settings", {"enabled": False, "context": {"memory": False, "aboutMe": False}, "chat": a["id"], "on": False})

    def test_22_background_ai_needs_its_own_opt_in(self):
        src = (HERE / "server.py").read_text()
        for fn in ("first_run_setup", "report_scheduler"):
            body = src.split(f"def {fn}(", 1)[1].split("\ndef ", 1)[0]
            self.assertIn("ai_background_ok()", body, fn)
        body = src.split("def auto_refresh(", 1)[1].split("\ndef ", 1)[0]
        self.assertIn("ai_background_ok()", body)
        self.assertIn("if bg:\n                after_refresh()", body, "automatic re-summarizing waits for the background opt-in")
        ask = src.split("def ask_claude(", 1)[1].split("\ndef ", 1)[0]
        self.assertIn("require_ai()", ask, "the single Claude entry point checks the opt-in")

    # ---- 3. account isolation ----
    def test_30_account_change_fails_closed_and_moves_data_aside(self):
        st, acc = self.api("/api/account")
        self.assertEqual(st, 200)
        self.assertTrue(acc["ok"], acc)
        key_a = acc["key"]
        lc = self.linked_chats()[0]["id"]
        k = str(lc)
        marker = "SYN-ACCOUNT-A-PRIVATE"
        for name in ("summaries.json", "state.json", "drafts.json", "digests.json"):
            f = self.data / name
            d = json.loads(f.read_text()) if f.exists() else {}
            d[k] = {"summary": marker, "notes": marker, "text": marker}
            d["5"] = {"summary": "SYN-DESKTOP-KEEP", "text": "SYN-DESKTOP-KEEP"}  # a WhatsApp Desktop chat id: never moved
            f.write_text(json.dumps(d))
        (self.data / "memory").mkdir(exist_ok=True)
        (self.data / "memory" / f"{k}.md").write_text(marker)
        tasks = json.loads((self.data / "tasks.json").read_text()) if (self.data / "tasks.json").exists() else {"items": []}
        tasks["items"] += [{"id": "synA", "key": "cA", "text": marker, "status": "open", "chatId": lc, "source": "chat"},
                           {"id": "synMine", "key": "m1", "text": "SYN-MANUAL-KEEP", "status": "open", "chatId": None, "source": "manual"}]
        (self.data / "tasks.json").write_text(json.dumps(tasks))
        (self.data / "home.json").write_text(json.dumps({"folders": [], "watched": [{"id": lc, "folder": "x"}, {"id": 5, "folder": "x"}],
                                                         "projects": [{"pid": "synp", "name": "SYN project", "chats": [lc, 5], "roles": {k: marker}}],
                                                         "lastSeen": {k: "2026-01-01T00:00:00"}, "collapsed": [], "dismissed": [], "feed": [lc]}))
        # the linked device is now on another WhatsApp account
        self.set_store_account(ACCT_B)
        st, acc = self.api("/api/account")
        self.assertFalse(acc["ok"])
        self.assertEqual(acc["reason"], "changed")
        for path in ("/api/chats", f"/api/chat/{lc}", "/api/home", "/api/tasks", "/api/memories", "/api/analytics?days=30"):
            self.assertEqual(self.api(path)[0], 423, path)
        self.assertEqual(self.api("/api/draft", {"id": lc, "mode": "reply"})[0], 423)
        self.assertEqual(self.api("/api/state", {"id": lc, "notes": "x"})[0], 423)
        st, con = self.api("/api/connections")
        self.assertEqual(st, 200, "the Connections page still works")
        self.assertFalse(con["account"]["ok"])
        self.assertEqual(self.api("/api/account/switch", {})[0], 500, "needs an explicit confirmation")
        self.assertEqual(self.api("/api/chats")[0], 423, "still locked")
        # nothing was moved or deleted by the lock itself
        self.assertIn(marker, (self.data / "summaries.json").read_text())
        st, r = self.api("/api/account/switch", {"confirm": True})
        self.assertEqual(st, 200, r)
        self.assertTrue(r["ok"])
        aside = self.data / "accounts" / key_a
        self.assertTrue(aside.is_dir())
        for name in ("summaries.json", "state.json", "drafts.json", "digests.json"):
            live = json.loads((self.data / name).read_text())
            self.assertNotIn(k, live, name)
            self.assertIn("5", live, name + ": Desktop data stays")
            self.assertIn(marker, (aside / name).read_text(), name)
        self.assertFalse((self.data / "memory" / f"{k}.md").exists())
        self.assertEqual((aside / "memory" / f"{k}.md").read_text(), marker)
        live_tasks = json.loads((self.data / "tasks.json").read_text())["items"]
        self.assertFalse(any(t["id"] == "synA" for t in live_tasks))
        self.assertTrue(any(t["id"] == "synMine" for t in live_tasks), "your own tasks stay")
        h = json.loads((self.data / "home.json").read_text())
        self.assertEqual([w["id"] for w in h["watched"]], [5])
        self.assertEqual(h["projects"][0]["chats"], [5])
        self.assertNotIn(k, h["projects"][0]["roles"])
        self.assertEqual(h["projects"][0]["name"], "SYN project", "the project record itself stays")
        self.assertEqual(self.api("/api/chats")[0], 200, "unlocked for the new account")
        # the first account comes back: locked again, then its data returns
        self.set_store_account(ACCT_A)
        self.assertFalse(self.api("/api/account")[1]["ok"])
        st, r = self.api("/api/account/switch", {"confirm": True})
        self.assertEqual(st, 200, r)
        self.assertGreater(r["restored"], 0)
        self.assertIn(marker, json.loads((self.data / "summaries.json").read_text())[k]["summary"])
        self.assertEqual((self.data / "memory" / f"{k}.md").read_text(), marker)
        h = json.loads((self.data / "home.json").read_text())
        self.assertEqual(sorted(w["id"] for w in h["watched"]), sorted([5, lc]))
        self.assertIn(lc, h["projects"][0]["chats"])
        self.assertTrue(any(t["id"] == "synA" for t in json.loads((self.data / "tasks.json").read_text())["items"]))
        self.assertTrue(any(d.name.startswith(acc["current"]) or d.name.startswith(key_a) for d in (self.data / "accounts").iterdir()),
                        "set-aside folders are kept, not deleted")

    def test_31_unattributed_store_with_messages_fails_closed(self):
        con = sqlite3.connect(str(self.store))
        row = con.execute("SELECT v FROM meta WHERE k='me'").fetchone()
        con.execute("DELETE FROM meta WHERE k='me'")
        con.commit()
        try:
            st, acc = self.api("/api/account")
            self.assertFalse(acc["ok"])
            self.assertEqual(acc["reason"], "unknown")
            self.assertEqual(self.api("/api/chats")[0], 423)
            self.assertEqual(self.api("/api/account/switch", {"confirm": True})[0], 500)
        finally:
            con.execute("INSERT INTO meta(k, v) VALUES ('me', ?)", (row[0],))
            con.commit()
            con.close()
        self.assertTrue(self.api("/api/account")[1]["ok"])

    def test_32_bridge_checks_account_before_writing(self):
        b = (HERE / "bridge" / "index.mjs").read_text()
        self.assertIn("if (!storeAccount) { state.store.dropped++; return }", b, "no write before the account is verified")
        self.assertIn("verifyStoreAccount(sock.user?.id)", b)
        self.assertNotIn("rmSync(STORE_FILE", b, "the store is set aside, never deleted")


@unittest.skipUnless(NODE, "Node.js 22.13+ is needed")
class BridgeStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="crm-privacy-store-"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_disappearing_and_view_once_are_not_stored(self):
        db = self.tmp / "store.db"
        r = node(TRANSIENT_FIXTURE, (HERE / "bridge" / "store.mjs").as_uri(), db, cwd=self.tmp)
        self.assertEqual(r["stats"]["messages"], 1, r)
        self.assertFalse(r["plain"])
        con = sqlite3.connect(str(db))
        texts = [t for (t,) in con.execute("SELECT text FROM messages")]
        con.close()
        self.assertEqual(texts, ["SYN normal message"])
        raw = b"".join(p.read_bytes() for p in self.tmp.glob("store.db*"))
        for w in (b"EPHEMERAL", b"VIEWONCE"):
            self.assertNotIn(w, raw, "no copy anywhere in the database files")

    def test_event_log_has_no_bodies_and_store_swap_keeps_everything(self):
        r = node(PRIVACY_FIXTURE, (HERE / "bridge" / "privacy.mjs").as_uri(), self.tmp, cwd=self.tmp)
        self.assertEqual(r["line"], {"at": "x", "type": "message", "fromMe": True})
        self.assertEqual(r["conn"]["code"], 401)
        self.assertNotIn("972500000111", r["conn"]["msg"])
        self.assertGreaterEqual(r["scrubbed"], 3)
        self.assertNotIn("SYN OLD", r["log"])
        self.assertNotIn("whatsapp.net", r["log"])
        self.assertNotIn("g.us", r["log"])
        self.assertEqual(r["mode"], "600")
        self.assertTrue(r["tokenGood"])
        self.assertFalse(r["tokenBad"] or r["tokenShort"] or r["tokenType"])
        self.assertEqual(r["acct"], ACCT_A)
        self.assertEqual(r["first"], "new")
        self.assertEqual(r["afterFirst"], {"live": False, "asideA": "A-DATA", "asideWal": True})
        self.assertEqual(r["back"], "restored")
        self.assertEqual(r["afterBack"], {"live": "A-DATA", "wal": "A-WAL", "asideB": "B-DATA"})

    def test_bridge_never_logs_message_text(self):
        b = (HERE / "bridge" / "index.mjs").read_text()
        for call in re.findall(r"logEvent\(\{[^)]*\}\)", b):
            self.assertNotRegex(call, r"\b(text|jid)\b", call)
        self.assertIn("eventLine(", b)
        self.assertIn("scrubEventLog(EVENTS)", b)


class TranscriptionContainmentTests(unittest.TestCase):
    def test_voice_path_stays_inside_whatsapp_message_folder(self):
        tmp = Path(tempfile.mkdtemp(prefix="crm-privacy-voice-"))
        try:
            wa = tmp / "wa"
            (wa / "Message" / "Media" / "x").mkdir(parents=True)
            (wa / "Message" / "Media" / "x" / "ok.opus").write_bytes(b"OggS")
            (wa / "Message" / "Media" / "x" / "notes.txt").write_text("x")
            (tmp / "secret.opus").write_bytes(b"secret")
            (wa / "outside.opus").write_bytes(b"x")  # in WhatsApp's folder, but not in Message/
            (wa / "Message" / "Media" / "x" / "link.opus").symlink_to(tmp / "secret.opus")
            code = r'''
import json, sys
sys.path.insert(0, sys.argv[1])
import server
cases = ["Media/x/ok.opus", "Message/Media/x/ok.opus", "../outside.opus", "../../secret.opus", sys.argv[2],
         "Media/x/link.opus", "Media/x/notes.txt", "Media/x", "", None, "Media/x/ok.opus\x00.txt", "/etc/passwd"]
print(json.dumps([bool(server.voice_path(c)) for c in cases]))
'''
            env = {**os.environ, "CRM_DATA_DIR": str(tmp / "data"), "CRM_WA_DB": str(wa / "ChatStorage.sqlite"), "CRM_TEST": "1",
                   "CRM_BRIDGE_URL": DEAD_BRIDGE}
            r = subprocess.run([sys.executable, "-c", code, str(HERE), str(tmp / "secret.opus")], env=env, cwd=str(tmp),
                               capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr[-800:])
            got = json.loads(r.stdout.strip().splitlines()[-1])
            self.assertEqual(got, [True, True, False, False, False, False, False, False, False, False, False, False])
            src = (HERE / "server.py").read_text()
            body = src.split("def transcribe_msg(", 1)[1].split("\ndef ", 1)[0]
            self.assertIn("src = voice_path(", body)
            self.assertNotIn("c.exists()", body)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
