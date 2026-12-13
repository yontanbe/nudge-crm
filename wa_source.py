"""Where the CRM reads WhatsApp from. Used by server.py and extract.py.

* desktop - WhatsApp Desktop's own database, opened READ-ONLY (mode=ro). Primary whenever it exists on this Mac.
* linked  - data/linked/store.db, the linked device's local copy (written by bridge/store.mjs from what the phone
            sends). Used when there is no WhatsApp Desktop. Opened query-only and shown through TEMP views that
            have Desktop's table and column names, so every query in the CRM works the same on both sources.

Override with settings.json {"readFrom": "auto" | "desktop" | "linked"} or the CRM_SOURCE environment variable.
CRM_WA_DB points at a different Desktop database path (validate.py uses it to simulate a Mac without the app).
"""
import json, os, sqlite3, threading, time, urllib.parse
from pathlib import Path

EPOCH = 978307200  # Apple reference date -> unix
# Only macOS WhatsApp Desktop has a readable database. On Windows and Linux this path simply does not exist,
# so the CRM falls back to the linked device (QR) automatically.
DESKTOP_DB = Path(os.environ.get("CRM_WA_DB") or (Path.home() / "Library/Group Containers/group.net.whatsapp.WhatsApp.shared/ChatStorage.sqlite"))
NO_STORE = "אין עדיין נתונים מהמכשיר המקושר: חבר מכשיר בעמוד 'חיבורים' (סריקת QR), וההודעות ייטענו מהטלפון."
SOURCES = ("desktop", "linked")
# macOS (TCC) refused this process access to WhatsApp Desktop's folder. No prompt will come for it, so say what to do.
DENIED = ("macOS חוסם את הגישה של Nudge CRM לנתוני WhatsApp Desktop (authorization denied), ולא יוצג חלון הרשאה. "
          "שתי דרכים לפתור: (1) עמוד 'חיבורים' › מכשיר מקושר (סריקת QR) – עובד בלי הרשאות macOS. "
          "(2) הפעל דרך הקובץ 'Start CRM in Terminal.command' ותן ל-Terminal הרשאת Full Disk Access "
          "ב-System Settings › Privacy & Security.")


class AccessDeniedError(RuntimeError):
    """macOS privacy protection refused the read of WhatsApp Desktop's database."""


def _unreadable():
    """Is WhatsApp Desktop's file itself refused by the OS? (SQLite often reports that only as 'unable to open
    database file'.) Only called after SQLite already failed, so it never waits on a permission prompt."""
    try:
        with open(DESKTOP_DB, "rb"):
            return False
    except PermissionError:
        return True
    except OSError as e:
        return getattr(e, "errno", None) in (1, 13)  # EPERM, EACCES
    except Exception:
        return False


def is_denied(e):
    msg = str(e).lower()
    if isinstance(e, PermissionError) or "authorization denied" in msg or "operation not permitted" in msg or "permission denied" in msg:
        return True
    return "unable to open database file" in msg and DESKTOP_DB.exists() and _unreadable()

# The linked store, in WhatsApp Desktop's shape. TEMP views live only in this connection; nothing is written to the file.
VIEWS = f"""
CREATE TEMP VIEW ZWACHATSESSION AS
SELECT c.id AS Z_PK,
  CASE c.kind WHEN 'person' THEN 0 WHEN 'group' THEN 1 WHEN 'community' THEN 4 WHEN 'channel' THEN 5 ELSE 9 END AS ZSESSIONTYPE,
  c.jid AS ZCONTACTJID, c.alt_jid AS ZCONTACTIDENTIFIER,
  CASE WHEN c.kind = 'person' THEN COALESCE(NULLIF(k.name, ''), NULLIF(c.name, ''), NULLIF(k.verified, ''))
       ELSE COALESCE(NULLIF(c.name, ''), NULLIF(k.name, '')) END AS ZPARTNERNAME,
  c.unread AS ZUNREADCOUNT, c.archived AS ZARCHIVED,
  CASE WHEN c.pinned THEN 2000000000  -- Desktop marks pinned chats with a far-future date
       ELSE (SELECT MAX(ts) FROM main.messages WHERE chat_id = c.id) - {EPOCH} END AS ZLASTMESSAGEDATE,
  NULL AS ZLASTMESSAGETEXT, c.removed AS ZREMOVED
FROM main.chats c LEFT JOIN main.contacts k ON k.jid = c.jid;

CREATE TEMP VIEW ZWAMESSAGE AS
SELECT m.pk AS Z_PK, m.chat_id AS ZCHATSESSION, m.from_me AS ZISFROMME,
  CASE COALESCE(m.media, 'text') WHEN 'text' THEN 0 WHEN 'poll' THEN 0 WHEN 'event' THEN 0 WHEN 'image' THEN 1
    WHEN 'video' THEN 2 WHEN 'audio' THEN 3 WHEN 'contact' THEN 4 WHEN 'location' THEN 5 WHEN 'document' THEN 8
    WHEN 'gif' THEN 11 WHEN 'deleted' THEN 14 WHEN 'sticker' THEN 15 ELSE 99 END AS ZMESSAGETYPE,
  m.text AS ZTEXT, m.ts - {EPOCH} AS ZMESSAGEDATE, m.ts * 1000000 + m.pk % 1000000 AS ZSORT,
  (SELECT g.id FROM main.members g WHERE g.chat_id = m.chat_id AND g.jid = m.sender) AS ZGROUPMEMBER,
  CASE WHEN m.media IS NOT NULL THEN m.pk END AS ZMEDIAITEM
FROM main.messages m;

CREATE TEMP VIEW ZWAGROUPMEMBER AS
SELECT g.id AS Z_PK, g.chat_id AS ZCHATSESSION, NULLIF(k.name, '') AS ZCONTACTNAME,
  COALESCE(NULLIF(k.notify, ''), NULLIF(g.push_name, ''), NULLIF(k.verified, '')) AS ZFIRSTNAME,
  g.jid AS ZMEMBERJID, g.active AS ZISACTIVE
FROM main.members g LEFT JOIN main.contacts k ON k.jid = g.jid;

CREATE TEMP VIEW ZWAPROFILEPUSHNAME AS
SELECT jid AS ZJID, notify AS ZPUSHNAME FROM main.contacts WHERE notify IS NOT NULL AND notify <> '';

-- no media is downloaded by the linked device: no local paths, no WhatsApp voice transcripts
CREATE TEMP VIEW ZWAMEDIAITEM AS
SELECT pk AS Z_PK, NULL AS ZMETADATA, duration AS ZMOVIEDURATION, NULL AS ZMEDIALOCALPATH, NULL AS ZTITLE
FROM main.messages WHERE media IS NOT NULL;
"""


def store_path(data):
    return Path(data) / "linked" / "store.db"


_present = {"at": 0, "v": None}


def desktop_present():
    """Does WhatsApp Desktop's database exist? Checked in a thread: macOS may hold access to another app's
    data behind a permission prompt, and the CRM must not hang on it. Cached for 30 seconds."""
    if time.time() - _present["at"] < 30:
        return _present["v"]
    box = {}
    t = threading.Thread(target=lambda: box.setdefault("v", DESKTOP_DB.exists()), daemon=True)
    t.start()
    t.join(3)
    _present.update(at=time.time(), v=box.get("v", True))  # still waiting on macOS: the database is there
    return _present["v"]


_readable = {"at": 0, "v": None, "t": None}


def _probe():
    try:
        con = sqlite3.connect(f"file:{urllib.parse.quote(str(DESKTOP_DB))}?mode=ro", uri=True, timeout=3, check_same_thread=False)
        try:
            con.execute("SELECT 1 FROM ZWACHATSESSION LIMIT 1").fetchone()
        finally:
            con.close()
        return True
    except Exception as e:
        return False if is_denied(e) else None  # None: some other trouble (busy, missing) - not a privacy refusal


_probe_lock = threading.Lock()


def desktop_denied():
    """True only when macOS clearly refuses the read (not while a permission prompt is still open). Cached 60 seconds.
    The answer is sticky: once refused it stays refused until a probe really succeeds, so an inconclusive probe (busy
    database, timeout) can never flip the CRM between Desktop and the linked device from one minute to the next."""
    if time.time() - _readable["at"] < 60:
        return _readable["v"] is False
    with _probe_lock:  # one probe at a time; concurrent callers wait for it and share the answer
        if time.time() - _readable["at"] < 60:
            return _readable["v"] is False
        if _readable["t"] is not None and _readable["t"].is_alive():
            return _readable["v"] is False  # an earlier check is still waiting on macOS (a prompt is on screen)
        box = {}
        t = threading.Thread(target=lambda: box.setdefault("v", _probe()), daemon=True)
        t.start()
        t.join(3)
        result = box.get("v")
        _readable.update(at=time.time(), v=_readable["v"] if result is None else result, t=t)
        return _readable["v"] is False


def preference(data):
    env = os.environ.get("CRM_SOURCE", "")
    if env in SOURCES:
        return env
    try:
        p = json.loads((Path(data) / "settings.json").read_text()).get("readFrom")
    except Exception:
        p = None
    return p if p in SOURCES else "auto"


def linked_has_messages(data):
    """Does the linked device's store hold messages? The bridge creates an empty store.db as soon as it starts, so the
    file alone does not mean a device was linked. A file whose layout cannot be inspected counts as data (as before)."""
    p = store_path(data)
    if not p.exists():
        return False
    try:
        con = connect("linked", data)
    except Exception:
        return True
    try:
        return bool(con.execute("SELECT EXISTS(SELECT 1 FROM ZWAMESSAGE)").fetchone()[0])
    except Exception:
        return True
    finally:
        con.close()


def active(data):
    """'desktop' or 'linked'. Desktop stays primary whenever its database exists, unless the user chose otherwise."""
    pref = preference(data)
    if pref in SOURCES:
        return pref
    if desktop_present():
        # macOS refuses the Desktop database and the linked device already holds messages: read from it instead of failing.
        # (An empty linked store is no help: keep "desktop" so the error says how to grant access.)
        if store_path(data).exists() and desktop_denied() and linked_has_messages(data):
            return "linked"
        return "desktop"
    return "linked"  # no WhatsApp Desktop: the linked device is the only source (until linked, reads say "link a device")


def connect(source, data):
    if source == "linked":
        p = store_path(data)
        if not p.exists():
            raise RuntimeError(NO_STORE)
        # mode=rw (never creates the file): a read-only open can't attach to the bridge's WAL journal once the bridge
        # has closed it. query_only below makes this connection refuse every write.
        con = sqlite3.connect(f"file:{urllib.parse.quote(str(p))}?mode=rw", uri=True, timeout=5, check_same_thread=False)
        try:
            con.executescript(VIEWS)
            con.execute("PRAGMA query_only = 1")
            con.execute("SELECT 1 FROM ZWACHATSESSION LIMIT 1").fetchone()
        except BaseException:
            con.close()  # a half-built connection must not leak a file handle
            raise
    else:
        try:
            con = sqlite3.connect(f"file:{urllib.parse.quote(str(DESKTOP_DB))}?mode=ro", uri=True, timeout=5, check_same_thread=False)
            try:
                con.execute("SELECT 1 FROM ZWACHATSESSION LIMIT 1").fetchone()
            except BaseException:
                con.close()
                raise
        except (sqlite3.Error, OSError) as e:
            if is_denied(e):
                raise AccessDeniedError(DENIED) from e
            raise
    con.row_factory = sqlite3.Row
    return con


def linked_coverage(data):
    """What the linked store holds: how many chats/messages and how far back the history goes."""
    if not store_path(data).exists():
        return {"exists": False}
    con = connect("linked", data)
    try:
        r = con.execute("""SELECT COUNT(*) messages, MIN(ts) oldest, MAX(ts) newest, COUNT(DISTINCT chat_id) chatsWithMessages,
                                  SUM(ts > strftime('%s','now') - 30*86400) last30,
                                  (SELECT COUNT(*) FROM main.chats WHERE removed = 0) chats,
                                  (SELECT COUNT(*) FROM main.chats WHERE removed = 0 AND kind IN ('group', 'community')) groups
                           FROM main.messages""").fetchone()
        meta = {}
        for k, v in con.execute("SELECT k, v FROM main.meta"):
            try:
                meta[k] = json.loads(v)
            except Exception:
                meta[k] = v
    finally:
        con.close()
    iso = lambda t: time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(t)) if t else None
    hist = meta.get("history") if isinstance(meta.get("history"), dict) else {}
    return {"exists": True, "chats": r["chats"] or 0, "groups": r["groups"] or 0, "messages": r["messages"] or 0,
            "chatsWithMessages": r["chatsWithMessages"] or 0, "last30": r["last30"] or 0,
            "oldest": iso(r["oldest"]), "newest": iso(r["newest"]),
            "historyDays": int((time.time() - r["oldest"]) // 86400) if r["oldest"] else 0,
            "fullHistory": meta.get("fullHistory"), "linkedAt": meta.get("linkedAt"),
            "history": {k: hist.get(k) for k in ("lastType", "progress", "isLatest", "chunks", "messages", "at", "phases")}}


def account_of(jid):
    """'972500000001:12@s.whatsapp.net' -> '972500000001' (the account, without the device number)."""
    if not isinstance(jid, str) or "@" not in jid:
        return None
    user = jid.split("@", 1)[0].split(":", 1)[0].strip()
    return user or None


def linked_account(data):
    """Which WhatsApp account the linked store holds (as the bridge recorded it), and whether it holds messages."""
    if not store_path(data).exists():
        return {"exists": False}
    con = connect("linked", data)
    try:
        row = con.execute("SELECT v FROM main.meta WHERE k = 'me'").fetchone()
        n = con.execute("SELECT EXISTS(SELECT 1 FROM main.messages)").fetchone()[0]
    finally:
        con.close()
    try:
        me = json.loads(row[0]) if row else None
    except Exception:
        me = None
    return {"exists": True, "account": account_of((me or {}).get("id") if isinstance(me, dict) else None), "messages": int(n or 0)}
