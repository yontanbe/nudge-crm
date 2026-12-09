#!/usr/bin/env python3
"""Read-only extract of WhatsApp into CRM data: from WhatsApp Desktop's database (read-only), or, on a Mac
without WhatsApp Desktop, from the linked device's local store (see wa_source.py).

Usage: python3 extract.py [transcripts_dir] [days]
Writes data/chats.json next to this script. If transcripts_dir is given,
also writes one text transcript per chat active in the last `days` days
(default 30), for summarizing.
"""
import json, os, sys, time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import wa_source  # noqa: E402

DATA = Path(os.environ.get("CRM_DATA_DIR") or (HERE / "data"))
EPOCH = 978307200  # Apple reference date -> unix
TYPES = {0: "person", 1: "group", 4: "community", 5: "channel"}
MEDIA = {1: "[תמונה]", 2: "[וידאו]", 3: "[הודעה קולית]", 4: "[איש קשר]", 5: "[מיקום]",
         8: "[מסמך]", 11: "[GIF]", 14: "[הודעה נמחקה]", 15: "[סטיקר]"}
PER_CHAT_MSGS = 150  # cap per transcript


def iso(t):
    return None if t is None else time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(t + EPOCH))


def phone(jid):
    if jid and jid.endswith("@s.whatsapp.net"):
        return "+" + jid.split("@")[0]
    return None


def main():
    out_dir = Path(sys.argv[1]) if len(sys.argv) > 1 else None
    days = int(sys.argv[2]) if len(sys.argv) > 2 else 30
    source = wa_source.active(DATA)
    con = wa_source.connect(source, DATA)  # Desktop: read-only file; linked store: query-only
    now = time.time() - EPOCH

    push = {r["ZJID"]: r["ZPUSHNAME"] for r in con.execute("SELECT ZJID, ZPUSHNAME FROM ZWAPROFILEPUSHNAME")}

    stats = {r["c"]: dict(r) for r in con.execute(f"""
        SELECT ZCHATSESSION c, COUNT(*) total, SUM(ZISFROMME) mine,
               MIN(ZMESSAGEDATE) first,
               SUM(ZMESSAGEDATE > {now - 30*86400}) last30,
               SUM(ZMESSAGEDATE > {now - 7*86400}) last7
        FROM ZWAMESSAGE WHERE ZMESSAGETYPE NOT IN (6, 10) GROUP BY ZCHATSESSION""")}
    last = {r["c"]: dict(r) for r in con.execute("""
        SELECT m.ZCHATSESSION c, m.Z_PK pk, m.ZISFROMME fromme, m.ZMESSAGEDATE d, m.ZTEXT txt, m.ZMESSAGETYPE mt
        FROM ZWAMESSAGE m JOIN (SELECT ZCHATSESSION, MAX(ZSORT) s FROM ZWAMESSAGE
              WHERE ZMESSAGETYPE NOT IN (6, 10) GROUP BY ZCHATSESSION) x
          ON x.ZCHATSESSION = m.ZCHATSESSION AND x.s = m.ZSORT""")}
    members = {r["c"]: r["n"] for r in con.execute(
        "SELECT ZCHATSESSION c, COUNT(*) n FROM ZWAGROUPMEMBER WHERE ZISACTIVE=1 GROUP BY 1")}

    chats = []
    for s in con.execute("""SELECT Z_PK, ZSESSIONTYPE, ZCONTACTJID, ZCONTACTIDENTIFIER, ZPARTNERNAME, ZUNREADCOUNT,
            ZARCHIVED, ZLASTMESSAGEDATE, ZLASTMESSAGETEXT FROM ZWACHATSESSION
            WHERE ZREMOVED=0 AND ZSESSIONTYPE IN (0,1,4,5)"""):
        pk, st, lm = s["Z_PK"], stats.get(s["Z_PK"], {}), last.get(s["Z_PK"], {})
        jid = s["ZCONTACTJID"]
        name = s["ZPARTNERNAME"] or push.get(jid) or phone(jid) or jid
        chats.append({
            "id": pk,
            "type": TYPES[s["ZSESSIONTYPE"]],
            "name": name,
            # privacy (@lid) chats keep the phone JID in ZCONTACTIDENTIFIER
            "phone": phone(jid) or phone(s["ZCONTACTIDENTIFIER"]),
            "jid": jid,
            "unread": s["ZUNREADCOUNT"] or 0,
            "archived": bool(s["ZARCHIVED"]),
            "members": members.get(pk),
            # pinned chats carry a far-future session date; use the real last message date
            "pinned": bool(s["ZLASTMESSAGEDATE"] and s["ZLASTMESSAGEDATE"] > now + 365 * 86400),
            "lastAt": iso(lm.get("d")) if lm else iso(min(s["ZLASTMESSAGEDATE"] or 0, now) or None),
            "lastMessageId": lm.get("pk"),
            "lastText": ((lm.get("txt") or MEDIA.get(lm.get("mt"), "[מדיה]")) if lm else "")[:160],
            "lastFromMe": bool(lm.get("fromme")) if lm else None,
            "firstAt": iso(st.get("first")),
            "total": st.get("total", 0),
            "mine": st.get("mine", 0) or 0,
            "last30": st.get("last30", 0) or 0,
            "last7": st.get("last7", 0) or 0,
        })
    chats.sort(key=lambda c: c["lastAt"] or "", reverse=True)
    data = DATA
    data.mkdir(exist_ok=True)
    tmp = data / f".chats.json.{os.getpid()}.tmp"  # atomic: readers never see a half-written file
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(json.dumps(chats, ensure_ascii=False, indent=1))
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, data / "chats.json")
    print(f"chats.json: {len(chats)} chats ({source})")

    if not out_dir:
        return
    out_dir.mkdir(parents=True, exist_ok=True)
    gm = {r["Z_PK"]: (r["ZCONTACTNAME"] or r["ZFIRSTNAME"] or push.get(r["ZMEMBERJID"])
                      or phone(r["ZMEMBERJID"]) or "?")
          for r in con.execute("SELECT Z_PK, ZCONTACTNAME, ZFIRSTNAME, ZMEMBERJID FROM ZWAGROUPMEMBER")}
    n = 0
    for c in chats:
        if c["type"] not in ("person", "group") or not c["lastAt"]:
            continue
        rows = con.execute(f"""SELECT ZISFROMME, ZMESSAGETYPE, ZTEXT, ZMESSAGEDATE, ZGROUPMEMBER
            FROM ZWAMESSAGE WHERE ZCHATSESSION=? AND ZMESSAGEDATE > ? AND ZMESSAGETYPE NOT IN (6, 10)
            ORDER BY ZSORT DESC LIMIT {PER_CHAT_MSGS}""", (c["id"], now - days * 86400)).fetchall()
        if not rows:
            continue
        lines = [f"# chat_id={c['id']} | {c['type']} | {c['name']}"]
        for r in reversed(rows):
            who = "אני" if r["ZISFROMME"] else (gm.get(r["ZGROUPMEMBER"], "?") if c["type"] == "group" else c["name"])
            txt = (r["ZTEXT"] or "").replace("\n", " ").strip()
            body = txt if txt else MEDIA.get(r["ZMESSAGETYPE"], "[מדיה]")
            if r["ZMESSAGETYPE"] not in (0,) and txt and r["ZMESSAGETYPE"] in MEDIA:
                body = f"{MEDIA[r['ZMESSAGETYPE']]} {txt}"
            lines.append(f"[{iso(r['ZMESSAGEDATE'])[5:16].replace('T', ' ')}] {who}: {body[:600]}")
        (out_dir / f"{c['id']}.txt").write_text("\n".join(lines))
        n += 1
    print(f"transcripts: {n} chats -> {out_dir}")


if __name__ == "__main__":
    main()
