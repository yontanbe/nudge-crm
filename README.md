<div align="center">

# Nudge CRM | נאדג׳

**A private CRM on top of your WhatsApp. Everything stays on your Mac.**
**CRM פרטי מעל הוואטסאפ שלך. הכול נשאר על ה-Mac שלך.**

[Website / אתר](https://yontanbe.github.io/nudge-crm/) · [Install / התקנה](#install--התקנה) · [Hebrew guide / מדריך מלא בעברית](README.he.md)

</div>

---

## Guides and website

- Website and demo: https://yontanbe.github.io/nudge-crm/
- Full guide in English: https://jonathanai.io/blog/nudge-crm-whatsapp-crm-open-source
- מדריך מלא בעברית: https://theailazyleader.com/he/blog/nudge-crm-whatsapp-private-crm-guide-hebrew
- More free tools: https://github.com/yontanbe/free-tools


## English

Nudge turns your WhatsApp chats into follow ups, tasks, clients and projects. It reads and it sends. It never deletes, archives or leaves a chat or a group.

**What you get**

- Waiting for you: chats where the other side wrote last and expects an answer. Thanks and emoji do not count.
- Tasks collected from every chat and group, closed only when the chat shows they were done.
- Clients and projects on a kanban board, with roles, memory and a timeline.
- Draft replies in your voice with Claude. Nothing is sent until you press send.
- Daily and weekly reports, analytics, and a photo feed from the groups you choose.

**Privacy and safety**

- WhatsApp's database is opened read only. Delete, archive and leave actions are blocked in code.
- No message goes out without your click.
- AI is off by default. You choose which chats Claude may see.
- The server listens on 127.0.0.1 only. Voice transcription runs locally.

**Ways to connect**

| Mode | Reads | Sends |
|---|---|---|
| WhatsApp Desktop | Full history | Prepares the text, you press Enter |
| WhatsApp Web | Reading comes from the other modes | Opens in the browser, you press send |
| Linked device (QR) | Real time, no desktop app needed | Sends right after you confirm |

The linked device mode uses an unofficial WhatsApp Web protocol (Baileys). WhatsApp could block a number that uses it. Understand that risk before you connect.

## Install / התקנה

Requirements: macOS or Windows, Python 3, and either WhatsApp Desktop (macOS) or a linked device (Node.js 22.13+). Claude Code is recommended for summaries, drafts and reports.

Windows (experimental, not yet tested on a real Windows machine): messages come through the linked device (QR), because WhatsApp Desktop for Windows has no database the CRM can read. Run `powershell -ExecutionPolicy Bypass -File .\install.ps1`. It registers Task Scheduler jobs and a desktop shortcut. Voice transcription needs ffmpeg and whisper-cli on PATH. Please open an issue with anything that breaks.

```bash
git clone https://github.com/yontanbe/nudge-crm.git ~/Applications/nudge-crm
cd ~/Applications/nudge-crm
./install.sh --minimal   # basic, uses WhatsApp Desktop
./install.sh             # interactive, includes linked device and voice transcription
```

When macOS asks about data from other apps, press Allow. If Refresh fails with `authorization denied` and no permission window appears (newer macOS versions), either link a device on the Connections page (no macOS permission needed; the installer offers a private copy of Node.js if you have none), or start it with `Start CRM in Terminal.command` after turning on Full Disk Access for Terminal. Open the system from then on through `WhatsApp CRM.app`, which the installer creates in the folder. Opening the address directly shows a lock screen on purpose.

The interface is in Hebrew for now, right to left. You can read and write messages in any language. Full details: [HOW-TO-USE.txt](HOW-TO-USE.txt) and [OVERVIEW.txt](OVERVIEW.txt). To use it remotely, see [CLOUDFLARE.md](CLOUDFLARE.md).

Tests: `python3 validate.py` (add `--ai` for AI checks), `python3 -m unittest discover -s tests`, `python3 stress_test.py`, and for the linked-device bridge `cd bridge && node --test "test/*.test.mjs"` (Node 22.13+; a fake WhatsApp socket, no account needed).

Linking a phone without a QR scan: on the Connections page choose "link with a phone number", type the number with its country code and no leading 0, and enter the 8-character code in WhatsApp > Linked devices > Link a device > "Link with phone number instead". If the same WhatsApp account is opened by another linked-device client at the same time, the bridge stops reconnecting by itself (it shows "connected from another place") instead of fighting over the session.

---

## עברית

נאדג׳ הופך את שיחות הוואטסאפ שלך למשימות, לקוחות ופרויקטים. הוא קורא ושולח. הוא לא מוחק, לא מארכב ולא עוזב שיחה או קבוצה.

**מה יש בפנים**

- ממתינים לך: שיחות שהצד השני כתב בהן אחרון ומחכה לתשובה. תודה ואימוג׳י לא נספרים.
- משימות שנאספות מכל השיחות והקבוצות, ונסגרות רק כשהשיחה מראה שבוצעו.
- לקוחות ופרויקטים בלוח קנבן, עם תפקידים, זיכרון וציר זמן.
- טיוטות תשובה בסגנון שלך עם Claude. שום דבר לא נשלח עד שאתה לוחץ שלח.
- דוחות יומיים ושבועיים, ניתוח נתונים ופיד תמונות מהקבוצות שבחרת.

**פרטיות ובטיחות**

- מסד הנתונים של וואטסאפ נפתח לקריאה בלבד. פעולות מחיקה, ארכוב ועזיבה חסומות בקוד.
- שום הודעה לא יוצאת בלי הלחיצה שלך.
- AI כבוי כברירת מחדל. אתה בוחר לאילו שיחות Claude יכול להסתכל.
- השרת מאזין רק ל-127.0.0.1. תמלול הקלטות רץ מקומית.

**התקנה**

דרישות: macOS, Python 3, ואפליקציית WhatsApp Desktop או מכשיר מקושר (Node.js 22.13 ומעלה). מומלץ Claude Code.

```bash
git clone https://github.com/yontanbe/nudge-crm.git ~/Applications/nudge-crm
cd ~/Applications/nudge-crm
./install.sh --minimal   # בסיסי, עם WhatsApp Desktop
./install.sh             # עם בחירת רכיבים, כולל מכשיר מקושר ותמלול
```

כש-macOS שואל על גישה לנתוני אפליקציות אחרות, לחץ Allow. מכאן פותחים תמיד דרך `WhatsApp CRM.app` שהמתקין יוצר בתיקייה. המדריך המלא בעברית: [README.he.md](README.he.md).

---

Open source under the [MIT license](LICENSE). An independent project, not affiliated with WhatsApp or Meta.
קוד פתוח ברישיון MIT. הפרויקט עצמאי ואינו קשור ל-WhatsApp או ל-Meta.
