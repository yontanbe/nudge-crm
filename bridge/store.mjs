// WhatsApp CRM - local store for the linked device: data/linked/store.db (SQLite).
// Keeps what the CRM needs to read WhatsApp without the Desktop app: chats, contacts, group members and
// messages (text, sender, chat, time, fromMe, media *type*). No media is downloaded.
// Disappearing messages and view-once media are never stored (not their text, not a placeholder): the sender
// chose that they don't stay, so the CRM keeps no copy.
// Written only by the bridge, from what WhatsApp sends to the linked device (history sync + live messages).
// The CRM server reads it read-only. Nothing here talks to WhatsApp, so nothing here can change WhatsApp.
// Needs Node 22.13+ (built-in node:sqlite). Dependency-free, so validate.py can test it on its own.
import { DatabaseSync } from 'node:sqlite'

// Chat ids start here so they never collide with WhatsApp Desktop chat ids (CRM memory/notes are keyed by chat id).
export const CHAT_ID_BASE = 10_000_000

const SCHEMA = `
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA journal_size_limit = 67108864;
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS chats (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  jid TEXT NOT NULL UNIQUE,          -- phone JID (@s.whatsapp.net) when known, else @lid / @g.us / @newsletter
  alt_jid TEXT,                      -- the other address of the same person (@lid <-> phone)
  kind TEXT NOT NULL,                -- person | group | community | channel
  name TEXT,                         -- group subject / chat name from the phone
  unread INTEGER NOT NULL DEFAULT 0,
  archived INTEGER NOT NULL DEFAULT 0,
  pinned INTEGER NOT NULL DEFAULT 0,
  removed INTEGER NOT NULL DEFAULT 0, -- chat was deleted on the phone: hidden, like WhatsApp Desktop does
  updated_at INTEGER);
CREATE INDEX IF NOT EXISTS chats_alt ON chats(alt_jid);
CREATE TABLE IF NOT EXISTS contacts (jid TEXT PRIMARY KEY, name TEXT, notify TEXT, verified TEXT, updated_at INTEGER);
CREATE TABLE IF NOT EXISTS lid_map (lid TEXT PRIMARY KEY, pn TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS members (
  id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL, jid TEXT NOT NULL,
  active INTEGER NOT NULL DEFAULT 0, admin TEXT, push_name TEXT, UNIQUE(chat_id, jid));
CREATE INDEX IF NOT EXISTS members_jid ON members(jid);
CREATE TABLE IF NOT EXISTS messages (
  pk INTEGER PRIMARY KEY AUTOINCREMENT,
  chat_id INTEGER NOT NULL,
  msg_id TEXT NOT NULL,
  from_me INTEGER NOT NULL DEFAULT 0,
  sender TEXT,                       -- group messages from others: the member's JID
  ts INTEGER NOT NULL,               -- unix seconds
  media TEXT,                        -- NULL = text; image|video|gif|audio|document|sticker|contact|location|poll|event|deleted|other
  text TEXT,                         -- text or caption
  duration INTEGER,                  -- audio / video seconds
  source TEXT,                       -- history | notify | append
  UNIQUE(chat_id, msg_id));
CREATE INDEX IF NOT EXISTS messages_chat_ts ON messages(chat_id, ts);
CREATE INDEX IF NOT EXISTS messages_ts ON messages(ts);
CREATE INDEX IF NOT EXISTS messages_sender ON messages(sender);
-- "deleted for everyone" that arrived before the original message (history sync can come after the delete):
-- the original is stored as media='deleted' when it shows up. Bounded: see pruneTombstones().
CREATE TABLE IF NOT EXISTS deleted_msgs (chat_id INTEGER NOT NULL, msg_id TEXT NOT NULL, at INTEGER NOT NULL, PRIMARY KEY (chat_id, msg_id));
CREATE INDEX IF NOT EXISTS deleted_msgs_at ON deleted_msgs(at);
`
const TOMBSTONE_DAYS = 90
const TOMBSTONE_MAX = 50_000

// ---------- JIDs ----------
export function norm (jid) {
  if (!jid || typeof jid !== 'string') return null
  const at = jid.indexOf('@')
  if (at <= 0) return null
  const user = jid.slice(0, at).split(':')[0].split('_')[0]
  let server = jid.slice(at + 1)
  if (server === 'c.us') server = 's.whatsapp.net'
  return user ? `${user}@${server}` : null
}
const isPn = (j) => !!j && /@(s\.whatsapp\.net|hosted)$/.test(j)
const isLid = (j) => !!j && /@(lid|hosted\.lid)$/.test(j)
export function kindOf (jid) {
  if (!jid) return null
  if (jid.endsWith('@g.us')) return 'group'
  if (jid.endsWith('@newsletter')) return 'channel'
  if (isPn(jid) || isLid(jid)) return 'person'
  return null // status@broadcast, broadcast lists, bots, calls: not chats in the CRM
}

export function num (v) {
  if (v == null) return null
  if (typeof v === 'number') return v
  if (typeof v === 'bigint') return Number(v)
  if (typeof v === 'string') return Number(v) || null
  if (typeof v.toNumber === 'function') return v.toNumber()
  if (typeof v === 'object' && 'low' in v) return (v.high >>> 0) * 4294967296 + (v.low >>> 0)
  return null
}
const str = (v, n = 4000) => (typeof v === 'string' && v.trim() ? v.slice(0, n) : null)

// ---------- message content ----------
const WRAPPERS = ['ephemeralMessage', 'viewOnceMessage', 'viewOnceMessageV2', 'viewOnceMessageV2Extension', 'documentWithCaptionMessage',
  'deviceSentMessage', 'groupMentionedMessage', 'botInvokeMessage', 'lottieStickerMessage', 'editedMessage', 'associatedChildMessage']
const NOT_A_MESSAGE = new Set(['reactionMessage', 'encReactionMessage', 'pollUpdateMessage', 'keepInChatMessage', 'pinInChatMessage',
  'senderKeyDistributionMessage', 'messageContextInfo', 'encEventResponseMessage', 'secretEncryptedMessage', 'call', 'bcallMessage'])
function unwrap (m) {
  for (let i = 0; i < 6 && m; i++) {
    const k = WRAPPERS.find((w) => m[w]?.message)
    if (!k) break
    m = m[k].message
  }
  return m || null
}

// Disappearing ("ephemeral") or view-once? Checked on the raw message, before unwrap() hides the wrapper.
const VIEW_ONCE = ['viewOnceMessage', 'viewOnceMessageV2', 'viewOnceMessageV2Extension']
export function isTransient (msg, info = {}) {
  if (num(info.ephemeralDuration) > 0 || num(info.ephemeralStartTimestamp) > 0) return true
  let m = msg
  for (let i = 0; i < 8 && m && typeof m === 'object'; i++) {
    if (m.ephemeralMessage || VIEW_ONCE.some((k) => m[k])) return true
    for (const v of Object.values(m)) {
      if (!v || typeof v !== 'object') continue
      if (v.viewOnce === true || num(v.contextInfo?.expiration) > 0) return true
    }
    const k = WRAPPERS.find((w) => m[w]?.message)
    m = k ? m[k].message : null
  }
  return false
}

// -> {media, text, duration} | {revoke: id} | {edit: id, text} | null (not stored: reactions, system messages, ...)
export function parseContent (msg) {
  const m = unwrap(msg)
  if (!m) return null
  const t = (text) => ({ media: null, text: str(text) })
  const md = (media, text, seconds) => ({ media, text: str(text), duration: num(seconds) || null })
  if (m.conversation != null && m.conversation !== '') return t(m.conversation)
  if (m.extendedTextMessage) return t(m.extendedTextMessage.text)
  if (m.imageMessage) return md('image', m.imageMessage.caption)
  if (m.videoMessage) return md(m.videoMessage.gifPlayback ? 'gif' : 'video', m.videoMessage.caption, m.videoMessage.seconds)
  if (m.ptvMessage) return md('video', m.ptvMessage.caption, m.ptvMessage.seconds)
  if (m.audioMessage) return md('audio', null, m.audioMessage.seconds)
  if (m.documentMessage) return md('document', m.documentMessage.caption || m.documentMessage.fileName || m.documentMessage.title)
  if (m.stickerMessage) return md('sticker')
  if (m.contactMessage) return md('contact', m.contactMessage.displayName)
  if (m.contactsArrayMessage) return md('contact', m.contactsArrayMessage.displayName)
  if (m.locationMessage) return md('location', m.locationMessage.name || m.locationMessage.address)
  if (m.liveLocationMessage) return md('location', m.liveLocationMessage.caption)
  const poll = m.pollCreationMessage || m.pollCreationMessageV2 || m.pollCreationMessageV3 || m.pollCreationMessageV5
  if (poll) return { media: 'poll', text: str('📊 ' + (poll.name || '')) }
  if (m.eventMessage) return { media: 'event', text: str('📅 ' + (m.eventMessage.name || '')) }
  const reply = m.buttonsResponseMessage?.selectedDisplayText || m.templateButtonReplyMessage?.selectedDisplayText ||
    m.listResponseMessage?.title || m.interactiveResponseMessage?.body?.text
  if (reply) return t(reply)
  const rich = m.buttonsMessage?.contentText || m.templateMessage?.hydratedTemplate?.hydratedContentText ||
    m.interactiveMessage?.body?.text || m.listMessage?.description
  if (rich) return t(rich)
  if (m.protocolMessage) {
    const pm = m.protocolMessage
    if (pm.type === 0 && pm.key?.id) return { revoke: pm.key.id } // REVOKE ("delete for everyone")
    if (pm.type === 14 && pm.key?.id) { // MESSAGE_EDIT
      const e = parseContent(pm.editedMessage)
      return e && !e.revoke && !e.edit ? { edit: pm.key.id, text: e.text } : null
    }
    return null
  }
  const keys = Object.keys(m).filter((k) => m[k] != null && !NOT_A_MESSAGE.has(k))
  return keys.length ? { media: 'other', text: null } : null
}

// ---------- store ----------
export function openStore (file, { busyTimeout = 5000 } = {}) {
  const db = new DatabaseSync(file)
  db.exec(`PRAGMA busy_timeout = ${Math.max(0, Math.floor(Number(busyTimeout)) || 0)}`) // before anything that can hit a lock
  db.exec(SCHEMA)
  db.prepare(`INSERT INTO sqlite_sequence(name, seq) SELECT 'chats', ? WHERE NOT EXISTS
              (SELECT 1 FROM sqlite_sequence WHERE name = 'chats')`).run(CHAT_ID_BASE)
  const q = {}
  const S = (k, sql) => (q[k] ??= db.prepare(sql))
  const now = () => Math.floor(Date.now() / 1000)
  let depth = 0
  // re-entrant: nested calls join the outer transaction. `depth` only counts a transaction that really started
  // (BEGIN IMMEDIATE takes the write lock up front, so a busy database fails here, not halfway through), and is always restored.
  const tx = (fn) => {
    if (depth) { depth++; try { return fn() } finally { depth-- } }
    db.exec('BEGIN IMMEDIATE') // if this throws, nothing was started and depth stays 0
    depth = 1
    try {
      const r = fn(); db.exec('COMMIT'); return r
    } catch (e) {
      try { db.exec('ROLLBACK') } catch {} // never mask the original error
      resetCaches() // ids / lid pairs learned inside the rolled-back transaction no longer exist
      throw e
    } finally { depth = 0 }
  }

  // lid -> phone JID (WhatsApp hides some numbers behind @lid ids; the phone tells us the pairs it knows)
  const lid2pn = new Map(); const pn2lid = new Map()
  const loadMaps = () => {
    lid2pn.clear(); pn2lid.clear()
    for (const r of S('maps', 'SELECT lid, pn FROM lid_map').all()) { lid2pn.set(r.lid, r.pn); pn2lid.set(r.pn, r.lid) }
  }
  loadMaps()
  const canon = (jid) => { const j = norm(jid); return j && isLid(j) ? (lid2pn.get(j) || j) : j }
  const chatCache = new Map()
  function resetCaches () { chatCache.clear(); try { loadMaps() } catch {} }

  // tombstones for deletes that arrived before the message: kept 90 days, at most TOMBSTONE_MAX rows
  let tombstoneWrites = 0
  function pruneTombstones () {
    S('tsAge', 'DELETE FROM deleted_msgs WHERE at < ?').run(now() - TOMBSTONE_DAYS * 86400)
    S('tsCap', `DELETE FROM deleted_msgs WHERE rowid IN (SELECT rowid FROM deleted_msgs ORDER BY at DESC, rowid DESC LIMIT -1 OFFSET ?)`).run(TOMBSTONE_MAX)
  }
  try { pruneTombstones() } catch {}

  function mergeChats (keep, other) { // two rows turned out to be the same chat (same person by @lid and by phone)
    S('mvMsg', 'UPDATE OR IGNORE messages SET chat_id = ? WHERE chat_id = ?').run(keep, other)
    S('dupMsg', 'DELETE FROM messages WHERE chat_id = ?').run(other) // only copies of messages `keep` already has
    S('mvMem', 'UPDATE OR IGNORE members SET chat_id = ? WHERE chat_id = ?').run(keep, other)
    S('dupMem', 'DELETE FROM members WHERE chat_id = ?').run(other)
    S('mergeRow', `UPDATE chats SET name = COALESCE(name, (SELECT name FROM chats WHERE id = :o)),
                   unread = MAX(unread, (SELECT unread FROM chats WHERE id = :o)),
                   pinned = MAX(pinned, (SELECT pinned FROM chats WHERE id = :o)) WHERE id = :k`).run({ k: keep, o: other })
    S('mvDel', 'UPDATE OR IGNORE deleted_msgs SET chat_id = ? WHERE chat_id = ?').run(keep, other) // tombstones follow the merge
    S('dupDel', 'DELETE FROM deleted_msgs WHERE chat_id = ?').run(other)
    S('dropRow', 'DELETE FROM chats WHERE id = ?').run(other)
  }

  function learn (lidRaw, pnRaw) {
    const lid = norm(lidRaw); const pn = norm(pnRaw)
    if (!isLid(lid) || !isPn(pn) || lid2pn.get(lid) === pn) return false
    lid2pn.set(lid, pn); pn2lid.set(pn, lid); chatCache.clear()
    tx(() => {
      S('map', 'INSERT OR REPLACE INTO lid_map(lid, pn) VALUES (?, ?)').run(lid, pn)
      // contacts / members / senders recorded under the @lid id move to the phone JID
      S('ctMove', `INSERT INTO contacts(jid, name, notify, verified, updated_at) SELECT :pn, name, notify, verified, updated_at
                   FROM contacts WHERE jid = :lid ON CONFLICT(jid) DO UPDATE SET name = COALESCE(contacts.name, excluded.name),
                   notify = COALESCE(contacts.notify, excluded.notify), verified = COALESCE(contacts.verified, excluded.verified)`).run({ pn, lid })
      S('ctDrop', 'DELETE FROM contacts WHERE jid = ?').run(lid)
      S('memMerge', `UPDATE members SET active = MAX(active, (SELECT m2.active FROM members m2 WHERE m2.chat_id = members.chat_id AND m2.jid = :lid)),
                     push_name = COALESCE(push_name, (SELECT m2.push_name FROM members m2 WHERE m2.chat_id = members.chat_id AND m2.jid = :lid))
                     WHERE jid = :pn AND chat_id IN (SELECT chat_id FROM members WHERE jid = :lid)`).run({ pn, lid })
      S('memMove', 'UPDATE OR IGNORE members SET jid = ? WHERE jid = ?').run(pn, lid)
      S('memDrop', 'DELETE FROM members WHERE jid = ?').run(lid)
      S('sndMove', 'UPDATE messages SET sender = ? WHERE sender = ?').run(pn, lid)
      const rows = S('findPerson', 'SELECT id FROM chats WHERE jid IN (:a, :b) OR alt_jid IN (:a, :b) ORDER BY id').all({ a: pn, b: lid })
      if (rows.length) {
        for (const r of rows.slice(1)) mergeChats(rows[0].id, r.id)
        S('setPerson', 'UPDATE chats SET jid = ?, alt_jid = COALESCE(?, alt_jid) WHERE id = ?').run(pn, lid, rows[0].id)
      }
    })
    return true
  }

  // CRM chat id for a WhatsApp chat JID (created on first sight). alt = the other address of the same person, if known.
  function chatId (rawJid, rawAlt, create = true) {
    const j = norm(rawJid); const a = norm(rawAlt)
    const kind = kindOf(j)
    if (!kind) return null
    if (kind !== 'person') {
      if (chatCache.has(j)) return chatCache.get(j)
      let id = S('chatByJid', 'SELECT id FROM chats WHERE jid = ?').get(j)?.id
      if (!id && create) id = Number(S('newChat', 'INSERT INTO chats(jid, kind, updated_at) VALUES (?, ?, ?)').run(j, kind, now()).lastInsertRowid)
      if (id) chatCache.set(j, id)
      return id || null
    }
    let pn = isPn(j) ? j : isPn(a) ? a : null
    let lid = isLid(j) ? j : isLid(a) ? a : null
    if (lid && pn) learn(lid, pn)
    pn = pn || lid2pn.get(lid) || null
    lid = lid || pn2lid.get(pn) || null
    const key = pn || lid
    if (chatCache.has(key)) return chatCache.get(key)
    const rows = S('findPerson', 'SELECT id FROM chats WHERE jid IN (:a, :b) OR alt_jid IN (:a, :b) ORDER BY id').all({ a: pn || '', b: lid || '' })
    let id
    if (rows.length) {
      id = rows[0].id
      if (rows.length > 1) tx(() => { for (const r of rows.slice(1)) mergeChats(id, r.id) })
      if (pn) S('setPerson', 'UPDATE chats SET jid = ?, alt_jid = COALESCE(?, alt_jid) WHERE id = ?').run(pn, lid, id)
      else S('setAlt', 'UPDATE chats SET alt_jid = COALESCE(alt_jid, ?) WHERE id = ?').run(lid, id)
    } else if (create) {
      id = Number(S('newPerson', 'INSERT INTO chats(jid, alt_jid, kind, updated_at) VALUES (?, ?, \'person\', ?)').run(key, pn ? lid : null, now()).lastInsertRowid)
    }
    if (id) chatCache.set(key, id)
    return id || null
  }

  function contact (jid, { name, notify, verified } = {}) {
    const j = canon(jid)
    if (!j || !kindOf(j)) return
    name = str(name, 200); notify = str(notify, 200); verified = str(verified, 200)
    if (!name && !notify && !verified) return
    S('contact', `INSERT INTO contacts(jid, name, notify, verified, updated_at) VALUES (?, ?, ?, ?, ?)
                  ON CONFLICT(jid) DO UPDATE SET name = COALESCE(excluded.name, name), notify = COALESCE(excluded.notify, notify),
                  verified = COALESCE(excluded.verified, verified), updated_at = excluded.updated_at`).run(j, name, notify, verified, now())
  }

  function addMessage (m, source) {
    const key = m?.key
    if (!key?.id || !key.remoteJid) return 0
    if (key.participant && key.participantAlt) learn(key.participant, key.participantAlt)
    if (key.participant && key.participantAlt) learn(key.participantAlt, key.participant)
    if (m.message && isTransient(m.message, m)) return 0 // disappearing / view-once: never stored
    let parsed = m.message ? parseContent(m.message) : null
    if (!parsed && !m.message && num(m.messageStubType) === 1) parsed = { media: 'deleted', text: null } // deleted before we saw it
    if (!parsed) return 0
    const cid = chatId(key.remoteJid, key.remoteJidAlt)
    if (!cid) return 0
    if (parsed.revoke) { markDeleted(cid, parsed.revoke); return 0 }
    if (parsed.edit) { if (parsed.text) editText(cid, parsed.edit, parsed.text); return 0 }
    const fromMe = key.fromMe ? 1 : 0
    const group = norm(key.remoteJid).endsWith('@g.us')
    const sender = !fromMe && group ? canon(key.participant || m.participant) : null
    const push = !fromMe ? str(m.pushName || m.verifiedBizName, 200) : null
    if (sender) {
      S('member', `INSERT INTO members(chat_id, jid, push_name) VALUES (?, ?, ?)
                   ON CONFLICT(chat_id, jid) DO UPDATE SET push_name = COALESCE(excluded.push_name, push_name)`).run(cid, sender, push)
    }
    if (push) contact(sender || key.remoteJid, { notify: push })
    const ts = num(m.messageTimestamp) || now()
    if (parsed.media !== 'deleted' && S('tsHas', 'SELECT 1 FROM deleted_msgs WHERE chat_id = ? AND msg_id = ?').get(cid, key.id)) {
      parsed = { media: 'deleted', text: null, duration: null } // the delete arrived first: keep it deleted
    }
    const r = S('msg', `INSERT INTO messages(chat_id, msg_id, from_me, sender, ts, media, text, duration, source)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(chat_id, msg_id) DO NOTHING`)
      .run(cid, key.id, fromMe, sender, ts, parsed.media, parsed.text, parsed.duration || null, source)
    if (r.changes) S('unhide', 'UPDATE chats SET removed = 0 WHERE id = ? AND removed = 1').run(cid)
    return Number(r.changes)
  }

  function markDeleted (cid, msgId) {
    const r = S('del', 'UPDATE messages SET media = \'deleted\', text = NULL, duration = NULL WHERE chat_id = ? AND msg_id = ?').run(cid, msgId)
    if (r.changes) return
    // the message is not here (yet): remember the delete, so a late history sync / upsert of the original stays deleted
    S('tsAdd', 'INSERT INTO deleted_msgs(chat_id, msg_id, at) VALUES (?, ?, ?) ON CONFLICT(chat_id, msg_id) DO UPDATE SET at = excluded.at').run(cid, msgId, now())
    if (++tombstoneWrites % 500 === 0) pruneTombstones()
  }
  function editText (cid, msgId, text) { // an edit never brings back the text of a deleted message
    S('edit', 'UPDATE messages SET text = ? WHERE chat_id = ? AND msg_id = ? AND media IS NOT \'deleted\'').run(text, cid, msgId)
  }

  function chat (c, absoluteUnread) {
    const id = chatId(c?.id, c?.pnJid || c?.lidJid)
    if (!id) return
    const bit = (v) => (v === undefined ? null : v ? 1 : 0)
    let unread = null
    const u = num(c.unreadCount)
    if (u != null) unread = absoluteUnread ? Math.max(u, 0) : u
    S('chatUpd', `UPDATE chats SET name = COALESCE(?, name), archived = COALESCE(?, archived), pinned = COALESCE(?, pinned),
                  unread = CASE WHEN ? IS NULL THEN unread WHEN ? = 1 THEN ? WHEN ? > 0 THEN unread + ? WHEN ? < 0 THEN MAX(unread, 1) ELSE 0 END,
                  updated_at = ? WHERE id = ?`)
      .run(str(c.name, 300) || str(c.displayName, 300), bit(c.archived), c.pinned === undefined ? null : (num(c.pinned) ? 1 : 0),
        unread, absoluteUnread ? 1 : 0, unread, unread, unread, unread, now(), id)
  }

  function group (g) {
    const id = chatId(g?.id)
    if (!id) return
    if (str(g.subject)) S('subject', 'UPDATE chats SET name = ? WHERE id = ?').run(str(g.subject, 300), id)
    if (g.isCommunity) S('community', 'UPDATE chats SET kind = \'community\' WHERE id = ?').run(id)
    if (Array.isArray(g.participants)) {
      S('memReset', 'UPDATE members SET active = 0 WHERE chat_id = ?').run(id)
      participants(id, g.participants, 1)
    }
  }

  function participants (cid, list, active) {
    for (const p0 of list || []) {
      const p = typeof p0 === 'string' ? { id: p0 } : (p0 || {})
      const ids = [p.id, p.phoneNumber, p.lid].map(norm)
      const lid = ids.find(isLid); const pn = ids.find(isPn)
      if (lid && pn) learn(lid, pn)
      const j = canon(pn || lid || p.id)
      if (!j) continue
      S('memSet', `INSERT INTO members(chat_id, jid, active, admin) VALUES (?, ?, ?, ?)
                   ON CONFLICT(chat_id, jid) DO UPDATE SET active = excluded.active, admin = COALESCE(excluded.admin, admin)`)
        .run(cid, j, active, typeof p.admin === 'string' ? p.admin : null)
    }
  }

  const api = {
    file,
    // messaging-history.set
    history ({ chats = [], contacts = [], messages = [], lidPnMappings = [] } = {}) {
      return tx(() => {
        for (const mp of lidPnMappings || []) learn(mp.lid, mp.pn)
        for (const c of contacts || []) api._contact(c)
        for (const c of chats || []) chat(c, true)
        let n = 0
        for (const m of messages || []) n += addMessage(m, 'history')
        return n
      })
    },
    // messages.upsert (type: notify = live, append = offline / sent by me)
    messages (list, type) { return tx(() => (list || []).reduce((n, m) => n + addMessage(m, type || 'notify'), 0)) },
    // messages.update: edits and "deleted for everyone"
    updates (list) {
      tx(() => {
        for (const { key, update } of list || []) {
          if (!key?.id || !update) continue
          const gone = update.message === null && num(update.messageStubType) === 1
          const cid = chatId(key.remoteJid, key.remoteJidAlt, gone) // a delete may come before the chat is known: keep it
          if (!cid) continue
          if (gone) markDeleted(cid, key.id)
          const edited = update.message?.editedMessage?.message
          if (edited) {
            const e = parseContent(edited)
            if (e?.text) editText(cid, key.id, e.text)
          }
        }
      })
    },
    chats (list, absoluteUnread = true) { tx(() => { for (const c of list || []) chat(c, absoluteUnread) }) },
    removeChats (ids) { tx(() => { for (const j of ids || []) { const id = chatId(j, null, false); if (id) S('hide', 'UPDATE chats SET removed = 1 WHERE id = ?').run(id) } }) },
    _contact (c) {
      if (!c?.id) return
      const ids = [c.id, c.lid, c.phoneNumber].map(norm)
      const lid = ids.find(isLid); const pn = ids.find(isPn)
      if (lid && pn) learn(lid, pn)
      contact(pn || lid || c.id, { name: c.name, notify: c.notify, verified: c.verifiedName })
    },
    contacts (list) { tx(() => { for (const c of list || []) api._contact(c) }) },
    mappings (list) { tx(() => { for (const mp of list || []) learn(mp.lid, mp.pn) }) },
    groups (list) { tx(() => { for (const g of list || []) group(g) }) },
    participantsUpdate ({ id, participants: list, action } = {}) {
      const cid = chatId(id, null, false)
      if (!cid || !['add', 'remove'].includes(action)) return
      tx(() => participants(cid, list, action === 'add' ? 1 : 0))
    },
    setMeta (k, v) { S('setMeta', 'INSERT OR REPLACE INTO meta(k, v) VALUES (?, ?)').run(k, typeof v === 'string' ? v : JSON.stringify(v)) },
    getMeta (k) { const r = S('getMeta', 'SELECT v FROM meta WHERE k = ?').get(k); try { return r ? JSON.parse(r.v) : null } catch { return r?.v ?? null } },
    stats () {
      return { ...S('stats', `SELECT (SELECT COUNT(*) FROM chats WHERE removed = 0) AS chats, COUNT(*) AS messages,
                              MIN(ts) AS oldest, MAX(ts) AS newest FROM messages`).get() }
    },
    close () { try { db.close() } catch {} }
  }
  return api
}
