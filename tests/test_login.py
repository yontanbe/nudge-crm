"""The CRM's own web login (crm_auth.py) and the Cloudflare Access check (crm_access.py), without a server or network.
One-time bootstrap key -> session -> API token; expiry; concurrency; damaged files.
Run: python3 -m unittest tests.test_login
"""
import json, os, stat, sys, tempfile, threading, time, types, unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import crm_auth  # noqa: E402
import crm_access  # noqa: E402


class Base(unittest.TestCase):
    def setUp(self):
        self._t = tempfile.TemporaryDirectory()
        self.addCleanup(self._t.cleanup)
        self.data = Path(self._t.name) / "data"
        self.auth = crm_auth.Auth(self.data)


class Bootstrap(Base):
    def test_key_works_exactly_once(self):
        k = crm_auth.mint_bootstrap(self.data)
        self.assertTrue(self.auth.consume_bootstrap(k))
        self.assertFalse(self.auth.consume_bootstrap(k))

    def test_only_a_hash_is_stored_and_files_are_private(self):
        k = crm_auth.mint_bootstrap(self.data)
        names = [p.name for p in (self.data / ".bootstrap").iterdir()]
        self.assertEqual(names, [crm_auth._h(k)])
        self.assertNotIn(k, names[0])
        self.assertEqual(stat.S_IMODE((self.data / ".bootstrap").stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((self.data / ".bootstrap" / names[0]).stat().st_mode), 0o600)

    def test_expired_key_is_refused_and_spent(self):
        k = crm_auth.mint_bootstrap(self.data)
        f = self.data / ".bootstrap" / crm_auth._h(k)
        f.write_text(str(int(time.time()) - 5))
        self.assertFalse(self.auth.consume_bootstrap(k))
        self.assertFalse(f.exists())

    def test_ttl_is_clamped(self):
        for ttl, lo, hi in ((1, 10, 10), (10 ** 9, 900, 900), (120, 120, 120)):
            k = crm_auth.mint_bootstrap(self.data, ttl)
            exp = int((self.data / ".bootstrap" / crm_auth._h(k)).read_text())
            self.assertTrue(lo - 2 <= exp - time.time() <= hi + 2, (ttl, exp - time.time()))

    def test_garbage_keys_are_refused(self):
        for bad in (None, "", "short", "x" * 200, "../" * 20, 123, ["a" * 40], "a" * 40 + "\n", "é" * 40):
            self.assertFalse(self.auth.consume_bootstrap(bad), repr(bad))

    def test_unknown_key_with_valid_shape_is_refused(self):
        self.assertFalse(self.auth.consume_bootstrap("A" * 43))

    def test_concurrent_consume_has_exactly_one_winner(self):
        for _ in range(5):
            k = crm_auth.mint_bootstrap(self.data)
            wins, barrier = [], threading.Barrier(12)

            def go():
                barrier.wait()
                wins.append(self.auth.consume_bootstrap(k))
            ts = [threading.Thread(target=go) for _ in range(12)]
            [t.start() for t in ts]
            [t.join() for t in ts]
            self.assertEqual(sum(wins), 1)

    def test_two_server_objects_cannot_both_spend_a_key(self):
        other = crm_auth.Auth(self.data)
        k = crm_auth.mint_bootstrap(self.data)
        self.assertEqual([self.auth.consume_bootstrap(k), other.consume_bootstrap(k)].count(True), 1)

    def test_minting_while_keys_are_consumed_never_breaks(self):
        """A launcher mints while the server tidies up the folder: the tidy-up must not delete the key's temp file."""
        errors, stop = [], threading.Event()

        def consumer():
            while not stop.is_set():
                try:
                    self.auth.consume_bootstrap(crm_auth.mint_bootstrap(self.data))
                except Exception as e:  # pragma: no cover - this is the failure being tested for
                    errors.append(e)
        ts = [threading.Thread(target=consumer) for _ in range(4)]
        [t.start() for t in ts]
        time.sleep(1.5)
        stop.set()
        [t.join() for t in ts]
        self.assertEqual(errors, [])

    def test_unreadable_key_record_counts_as_spent(self):
        k = crm_auth.mint_bootstrap(self.data)
        f = self.data / ".bootstrap" / crm_auth._h(k)
        f.write_text("not a number")
        self.assertFalse(self.auth.consume_bootstrap(k))
        self.assertFalse(f.exists())

    def test_tidy_up_removes_old_unused_keys_but_keeps_fresh_ones(self):
        old = crm_auth.mint_bootstrap(self.data)
        (self.data / ".bootstrap" / crm_auth._h(old)).write_text(str(int(time.time()) - 100))
        fresh = crm_auth.mint_bootstrap(self.data)
        self.assertTrue(self.auth.consume_bootstrap(crm_auth.mint_bootstrap(self.data)))
        left = {p.name for p in (self.data / ".bootstrap").iterdir()}
        self.assertEqual(left, {crm_auth._h(fresh)})

    def test_cli_mint(self):
        import subprocess
        out = subprocess.run([sys.executable, str(Path(crm_auth.__file__)), "mint", "--ttl", "30"], capture_output=True, text=True,
                             env={**os.environ, "CRM_DATA_DIR": str(self.data)}).stdout.strip()
        self.assertTrue(self.auth.consume_bootstrap(out))


class Sessions(Base):
    def test_session_and_api_token(self):
        sid = self.auth.new_session()
        self.assertTrue(self.auth.session_ok(sid))
        tok = self.auth.api_token(sid)
        self.assertTrue(self.auth.api_ok(sid, tok))
        self.assertFalse(self.auth.api_ok(sid, ""))
        self.assertFalse(self.auth.api_ok(sid, tok[:-1] + ("0" if tok[-1] != "0" else "1")))
        other = self.auth.new_session()
        self.assertFalse(self.auth.api_ok(sid, self.auth.api_token(other)), "a token only works with its own session")
        self.assertNotEqual(sid, tok)

    def test_cookie_value_is_not_stored_and_file_is_private(self):
        sid = self.auth.new_session()
        raw = (self.data / ".sessions.json").read_text()
        self.assertNotIn(sid, raw)
        self.assertEqual(stat.S_IMODE((self.data / ".sessions.json").stat().st_mode), 0o600)

    def test_non_ascii_token_header_is_just_refused(self):
        sid = self.auth.new_session()
        for bad in ("é" * 64, "‮" + "a" * 63, "ÿ" * 10):
            self.assertFalse(self.auth.api_ok(sid, bad), repr(bad))  # used to raise TypeError from hmac.compare_digest

    def test_session_expires_after_12_hours(self):
        sid = self.auth.new_session()
        self.assertEqual(crm_auth.SESSION_TTL, 12 * 3600)
        with mock.patch.object(crm_auth.time, "time", return_value=time.time() + 12 * 3600 + 5):
            self.assertFalse(self.auth.session_ok(sid))
            self.assertFalse(self.auth.api_ok(sid, self.auth.api_token(sid)))
        with mock.patch.object(crm_auth.time, "time", return_value=time.time() + 12 * 3600 - 60):
            self.assertTrue(self.auth.session_ok(sid))

    def test_expired_sessions_are_dropped_when_a_new_one_is_made(self):
        old = self.auth.new_session()
        with mock.patch.object(crm_auth.time, "time", return_value=time.time() + 13 * 3600):
            new = self.auth.new_session()
        data = json.loads((self.data / ".sessions.json").read_text())
        self.assertEqual(set(data), {crm_auth._h(new)})
        self.assertFalse(self.auth.session_ok(old))

    def test_sessions_survive_a_server_restart_but_the_api_token_follows_the_secret(self):
        sid = self.auth.new_session()
        tok = self.auth.api_token(sid)
        again = crm_auth.Auth(self.data)  # server restarted
        self.assertTrue(again.session_ok(sid))
        self.assertTrue(again.api_ok(sid, tok))

    def test_lost_web_secret_keeps_sessions_but_old_pages_need_a_reload(self):
        sid = self.auth.new_session()
        old_tok = self.auth.api_token(sid)
        (self.data / ".web-secret").unlink()
        again = crm_auth.Auth(self.data)
        self.assertTrue(again.session_ok(sid))  # the cookie still logs in: the page is served again with a fresh token
        self.assertFalse(again.api_ok(sid, old_tok))
        self.assertTrue(again.api_ok(sid, again.api_token(sid)))

    def test_max_sessions_keeps_the_newest(self):
        with mock.patch.object(crm_auth, "MAX_SESSIONS", 5):
            ids = []
            for i in range(8):
                with mock.patch.object(crm_auth.time, "time", return_value=time.time() + i):
                    ids.append(self.auth.new_session())
            ok = [self.auth.session_ok(s) for s in ids]
        self.assertEqual(ok, [False] * 3 + [True] * 5)

    def test_corrupt_sessions_file_means_logged_out_not_an_error(self):
        sid = self.auth.new_session()
        for junk in ("", "{not json", "[]", "null", '{"x": 5}', "\x00\x00"):
            (self.data / ".sessions.json").write_text(junk)
            self.assertFalse(self.auth.session_ok(sid), junk)
            self.assertTrue(self.auth.session_ok(self.auth.new_session()), "a new login repairs the file")

    def test_concurrent_logins_all_get_a_valid_session(self):
        out = []
        ts = [threading.Thread(target=lambda: out.append(self.auth.new_session())) for _ in range(15)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertTrue(all(self.auth.session_ok(s) for s in out))

    def test_revoke_others_keeps_only_this_one(self):
        a, b, c = (self.auth.new_session() for _ in range(3))
        self.assertEqual(self.auth.revoke_others(b), 2)
        self.assertEqual([self.auth.session_ok(x) for x in (a, b, c)], [False, True, False])

    def test_garbage_session_ids(self):
        for bad in (None, "", "x", "a" * 500, 5, "é" * 40):
            self.assertFalse(self.auth.session_ok(bad))
            self.assertFalse(self.auth.api_ok(bad, "t"))


class Secrets(Base):
    def test_secrets_are_private_and_distinct(self):
        self.assertNotEqual(self.auth.web_secret, self.auth.bridge_token)
        for n in (".web-secret", ".bridge-token"):
            self.assertEqual(stat.S_IMODE((self.data / n).stat().st_mode), 0o600)

    def test_old_shared_token_is_removed(self):
        (self.data / ".token").write_text("x" * 40)
        crm_auth.Auth(self.data)
        self.assertFalse((self.data / ".token").exists())

    def test_empty_or_damaged_secret_is_replaced_not_fatal(self):
        for name, junk in ((".web-secret", ""), (".web-secret", "short"), (".bridge-token", "has spaces and ! punctuation 1234567890123"), (".bridge-token", "\xff\xfe")):
            (self.data / name).write_bytes(junk.encode("latin-1"))
            a = crm_auth.Auth(self.data)
            value = (self.data / name).read_text().strip()
            self.assertRegex(value, r"[A-Za-z0-9_-]{32,128}")
            self.assertTrue(a.session_ok(a.new_session()))
            self.assertTrue((self.data / (name + ".damaged")).exists(), "kept aside, not deleted")

    def test_two_processes_starting_together_agree_on_one_secret(self):
        d = Path(self._t.name) / "race"
        d.mkdir()
        got, barrier = [], threading.Barrier(8)

        def go():
            barrier.wait()
            got.append(crm_auth._secret(d / ".bridge-token"))
        ts = [threading.Thread(target=go) for _ in range(8)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(len(set(got)), 1)


class Access(unittest.TestCase):
    """Cloudflare Access check. PyJWT is only needed for remote access, so a fake `jwt` module stands in here."""

    def fake_jwt(self, claims=None, error=None):
        m = types.ModuleType("jwt")

        class PyJWTError(Exception):
            pass
        m.PyJWTError = PyJWTError
        m.seen = {}

        def decode(token, key, **kw):
            m.seen = kw
            if error:
                raise error(PyJWTError)
            return claims

        class Client:
            def __init__(self, url, timeout=5):
                m.url = url

            def get_signing_key_from_jwt(self, t):
                return types.SimpleNamespace(key="K")
        m.decode, m.PyJWKClient = decode, Client
        return m

    def run_check(self, jwtmod, **over):
        args = dict(assertion="a.b.c", team="myteam", audience="aud", email="me@example.com")
        args.update(over)
        crm_access._keys.cache_clear()
        with mock.patch.dict(sys.modules, {"jwt": jwtmod}):
            return crm_access.authorized(**args)

    def test_matching_identity_is_allowed_and_case_insensitive(self):
        m = self.fake_jwt({"email": "Me@Example.com"})
        self.assertTrue(self.run_check(m))
        self.assertEqual(m.url, "https://myteam.cloudflareaccess.com/cdn-cgi/access/certs")
        self.assertEqual(m.seen["issuer"], "https://myteam.cloudflareaccess.com")
        self.assertEqual(m.seen["audience"], "aud")
        self.assertEqual(m.seen["algorithms"], ["RS256"])

    def test_small_clock_differences_are_tolerated(self):
        m = self.fake_jwt({"email": "me@example.com"})
        self.run_check(m)
        self.assertGreaterEqual(m.seen["leeway"], 30)

    def test_wrong_identity_missing_assertion_bad_team_and_bad_token_are_refused(self):
        self.assertFalse(self.run_check(self.fake_jwt({"email": "other@example.com"})))
        self.assertFalse(self.run_check(self.fake_jwt({"email": 5})))
        self.assertFalse(self.run_check(self.fake_jwt({"email": "me@example.com"}), assertion=""))
        self.assertFalse(self.run_check(self.fake_jwt({"email": "me@example.com"}), assertion=None))
        self.assertFalse(self.run_check(self.fake_jwt({"email": "me@example.com"}), audience=""))
        self.assertFalse(self.run_check(self.fake_jwt({"email": "me@example.com"}), email=""))
        for team in ("", "a.b", "evil.com/x", "-x", "UPPER", "x" * 70):
            self.assertFalse(self.run_check(self.fake_jwt({"email": "me@example.com"}), team=team), team)
        self.assertFalse(self.run_check(self.fake_jwt(error=lambda base: base("expired"))))
        self.assertFalse(self.run_check(self.fake_jwt(error=ValueError)))

    def test_missing_pyjwt_means_refused(self):
        crm_access._keys.cache_clear()
        with mock.patch.dict(sys.modules, {"jwt": None}):
            self.assertFalse(crm_access.authorized("a.b.c", "myteam", "aud", "me@example.com"))


if __name__ == "__main__":
    unittest.main()
