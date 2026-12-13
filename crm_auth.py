#!/usr/bin/env python3
"""Credentials of the WhatsApp CRM. Each one does one job, so a leak of one never unlocks the others.

* bootstrap key - one-time and short-lived. The launcher (open-crm.sh / tunnel.sh) mints it and puts it in the
                  URL it opens (?k=...). The server swaps it for a session once, then it is gone, so a URL left in
                  browser history or a log is useless. Only its SHA-256 sits on disk (data/.bootstrap/, 0700).
* web session   - a random id in an HttpOnly, SameSite=Strict cookie (plus Secure over the Cloudflare tunnel).
                  Stored hashed in data/.sessions.json (0600). Expires after 12 hours. Can be revoked.
* API token     - per session, HMAC(data/.web-secret, session). Put into the page the session loads, and sent as
                  X-CRM-Token. The API wants both the cookie and the matching token, so neither one works alone.
* bridge token  - data/.bridge-token (0600). Only server.py <-> bridge/index.mjs on 127.0.0.1. Never sent to a
                  browser, never in a URL, never through the tunnel.

The old shared data/.token (used for all four) is retired: it is removed on start and no longer accepted.

CLI (used by the launchers):  python3 crm_auth.py mint [--ttl SECONDS]   -> prints a fresh bootstrap key
"""
import tempfile, hashlib, hmac, json, os, re, secrets, sys, threading, time
from pathlib import Path

BOOT_TTL = 120            # launcher opens the browser right away
BOOT_TTL_MAX = 900        # tunnel: time to open the printed link on another device
SESSION_TTL = 12 * 3600
MAX_SESSIONS = 50
_KEY = re.compile(r"[A-Za-z0-9_-]{32,128}")
_BOOT_FILE = re.compile(r"[0-9a-f]{64}")  # a spent/unspent bootstrap key on disk (the SHA-256 of the key); temp files never match


def _h(s):
    return hashlib.sha256(s.encode()).hexdigest()


def _write_private(p, text):
    """Atomic write of a file only the owner can read."""
    p = Path(p)
    tmp = p.with_name(f".{p.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, p)
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass


def _publish_secret(p):
    # Server and bridge may start together. Publish a complete secret only if we win the race.
    with tempfile.NamedTemporaryFile(mode="w", dir=p.parent) as candidate:
        candidate.write(secrets.token_urlsafe(32))
        candidate.flush()
        os.fsync(candidate.fileno())
        try:
            os.link(candidate.name, p)
        except FileExistsError:
            pass


def _secret(p):
    """The secret in file `p`, created (once, atomically) when missing.
    A damaged file (empty after a power cut, hand-edited) is set aside as <name>.damaged and replaced instead of
    stopping the CRM from starting: a new web secret only means open pages must be reloaded, a new bridge token is
    picked up by the bridge on its next request (it re-reads the file every time)."""
    p = Path(p)
    for _ in range(3):
        if not p.exists():
            _publish_secret(p)
        try:
            value = p.read_text().strip()
        except FileNotFoundError:
            continue  # removed between the checks: create it again
        except (OSError, UnicodeDecodeError):
            value = ""
        if _KEY.fullmatch(value):
            return value
        try:
            os.replace(p, p.with_name(p.name + ".damaged"))
        except FileNotFoundError:
            pass
    raise RuntimeError(f"Invalid credential file: {p.name}")


def _boot_dir(data):
    d = Path(data) / ".bootstrap"
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(d, 0o700)
    return d


def mint_bootstrap(data, ttl=BOOT_TTL):
    """A new one-time key, valid for `ttl` seconds (max 15 minutes)."""
    ttl = max(10, min(int(ttl), BOOT_TTL_MAX))
    key = secrets.token_urlsafe(32)
    _write_private(_boot_dir(data) / _h(key), str(int(time.time() + ttl)))
    return key


class Auth:
    def __init__(self, data):
        self.data = Path(data)
        self.data.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()
        self.web_secret = _secret(self.data / ".web-secret")
        self.bridge_token = _secret(self.data / ".bridge-token")
        self.sessions_f = self.data / ".sessions.json"
        try:  # the old all-in-one token was embedded in every page: no longer accepted anywhere
            (self.data / ".token").unlink()
        except FileNotFoundError:
            pass

    # ---- bootstrap ----
    def consume_bootstrap(self, key):
        """True once for a valid, unexpired key. The key is spent whether or not it was still valid."""
        if not isinstance(key, str) or not _KEY.fullmatch(key):
            return False
        d = _boot_dir(self.data)
        f = d / _h(key)
        with self.lock:
            try:
                exp = int(f.read_text().strip() or 0)
            except FileNotFoundError:
                return False
            except (ValueError, OSError):  # unreadable record: it can never be valid, so it is spent
                try:
                    f.unlink()
                except OSError:
                    pass
                return False
            try:
                f.unlink()
            except FileNotFoundError:
                return False  # another request spent it first
            for old in d.iterdir():  # tidy up keys nobody used (never the temp file of a key being minted right now)
                if not _BOOT_FILE.fullmatch(old.name):
                    continue
                try:
                    if int(old.read_text().strip() or 0) < time.time():
                        old.unlink()
                except Exception:
                    pass
        return exp >= time.time()

    # ---- sessions ----
    def _load(self):
        try:
            s = json.loads(self.sessions_f.read_text())
            return s if isinstance(s, dict) else {}
        except Exception:
            return {}

    def _save(self, s):
        _write_private(self.sessions_f, json.dumps(s))

    def new_session(self):
        sid = secrets.token_urlsafe(32)
        now = time.time()
        with self.lock:
            s = {k: v for k, v in self._load().items() if isinstance(v, dict) and v.get("exp", 0) > now}
            s[_h(sid)] = {"created": int(now), "exp": int(now + SESSION_TTL)}
            if len(s) > MAX_SESSIONS:
                s = dict(sorted(s.items(), key=lambda kv: kv[1].get("created", 0))[-MAX_SESSIONS:])
            self._save(s)
        return sid

    def session_ok(self, sid):
        if not isinstance(sid, str) or not _KEY.fullmatch(sid):
            return False
        v = self._load().get(_h(sid))
        return isinstance(v, dict) and v.get("exp", 0) > time.time()

    def revoke_others(self, keep_sid=None):
        """Sign out every other browser. Returns how many sessions were removed."""
        keep = _h(keep_sid) if keep_sid else None
        with self.lock:
            s = self._load()
            n = len([k for k in s if k != keep])
            self._save({k: v for k, v in s.items() if k == keep})
        return n

    # ---- API token (per session) ----
    def api_token(self, sid):
        return hmac.new(self.web_secret.encode(), b"api\0" + sid.encode(), hashlib.sha256).hexdigest()

    def api_ok(self, sid, token):
        if not token or not self.session_ok(sid):
            return False
        try:
            return hmac.compare_digest(str(token).encode("utf-8"), self.api_token(sid).encode())  # bytes: str with non-ASCII would raise
        except Exception:
            return False


if __name__ == "__main__":
    data = Path(os.environ.get("CRM_DATA_DIR") or (Path(__file__).resolve().parent / "data"))
    args = sys.argv[1:]
    if args[:1] != ["mint"]:
        sys.exit("usage: crm_auth.py mint [--ttl SECONDS]")
    ttl = int(args[args.index("--ttl") + 1]) if "--ttl" in args else BOOT_TTL
    print(mint_bootstrap(data, ttl))
