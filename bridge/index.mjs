// WhatsApp CRM - linked-device bridge.
// Connects to WhatsApp as a linked device (QR scan, like WhatsApp Web) and runs in the background.
// Local only: listens on 127.0.0.1:8766 and requires the bridge token (data/.bridge-token) on every request. That token
// is shared only with server.py - the browser's session cookie / API token are never accepted here.
// Sends only when the CRM asks (after the user approved the message in the CRM).
import http from 'node:http'
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import makeWASocket, { useMultiFileAuthState, Browsers, fetchLatestBaileysVersion } from '@whiskeysockets/baileys'
import QRCode from 'qrcode'
import P from 'pino'
import { tokenOk, accountOf, accountKey, swapStore, eventLine, scrubEventLog } from './privacy.mjs'
import { createConnection, HttpError } from './connection.mjs'

const HERE = path.dirname(fileURLToPath(import.meta.url))
const DATA = process.env.CRM_DATA_DIR || path.join(HERE, '..', 'data') // CRM_DATA_DIR / CRM_BRIDGE_PORT / CRM_WA_WS_URL: for tests only
const AUTH = path.join(DATA, 'linked', 'auth')
const EVENTS = path.join(DATA, 'linked', 'events.jsonl')
const STORE_FILE = path.join(DATA, 'linked', 'store.db')
const LINK_INFO = path.join(AUTH, 'crm-link.json') // how this device was linked; removed with the link on logout
const PORT = Number(process.env.CRM_BRIDGE_PORT) || 8766
fs.mkdirSync(AUTH, { recursive: true, mode: 0o700 })
const TOKEN = () => { try { return fs.readFileSync(path.join(DATA, '.bridge-token'), 'utf8').trim() } catch { return null } }
try { scrubEventLog(EVENTS) } catch {} // logs of older versions held message text: keep only the diagnostics
const readJson = (f) => { try { return JSON.parse(fs.readFileSync(f, 'utf8')) } catch { return null } }

const state = { status: 'starting', qr: null, pairCode: null, me: null, since: null, lastMessageAt: null, received: 0, sent: 0, error: null, version: null,
  store: { ok: false, error: null, lastWriteAt: null, fullHistory: null, account: 'unverified', dropped: 0 } }
// Not linked yet: WhatsApp gives a QR that expires every ~3 minutes. Keep making new ones only while someone is
// looking at the Connections page (or for 10 minutes after start); otherwise rest until the page is opened.
let lastViewAt = Date.now()
const IDLE_AFTER = 10 * 60e3

// Local copy of what WhatsApp sends this linked device (chats, contacts, messages: text only, no media), so the CRM
// can read WhatsApp without the Desktop app. Needs Node 22.13+ (node:sqlite); without it the bridge still sends.
let store = null
let openStore = null
try {
  ({ openStore } = await import('./store.mjs'))
  store = openStore(STORE_FILE)
  try { fs.chmodSync(STORE_FILE, 0o600) } catch {} // message text: owner only
  state.store.ok = true
} catch (e) {
  state.store.error = /sqlite/i.test(String(e?.message)) ? 'צריך Node 22.13 ומעלה כדי לשמור הודעות מהמכשיר המקושר' : String(e?.message || e).slice(0, 200)
}
// The store holds one WhatsApp account. Nothing is written until the linked account is checked against the store's
// account (on every connect). A different account gets its own store; the previous one is set aside, never deleted.
let storeAccount = null // the account (user part) the open store was verified for in this connection
function verifyStoreAccount (meId) {
  storeAccount = null
  state.store.account = 'unverified'
  const acct = accountOf(meId)
  if (!store || !acct) return
  const have = accountOf(store.getMeta('me')?.id)
  const hasData = !!store.stats().messages
  if ((have && have !== acct) || (!have && hasData)) { // another account's (or an unattributed) store
    store.close(); store = null
    const r = swapStore(STORE_FILE, have ? accountKey(have) : null, accountKey(acct))
    store = openStore(STORE_FILE)
    try { fs.chmodSync(STORE_FILE, 0o600) } catch {}
    logEvent({ type: 'accountChanged', result: r })
  }
  storeAccount = acct
  state.store.account = 'ok'
}
function save (what, fn) { // a store problem never breaks the connection or sending
  if (!store) return
  if (!storeAccount) { state.store.dropped++; return } // fail closed: account not verified yet
  try { fn(store); state.store.lastWriteAt = new Date().toISOString(); state.store.error = null } catch (e) { state.store.error = `${what}: ${String(e?.message || e).slice(0, 160)}` }
}

// Full history from the phone is requested when WhatsApp Desktop isn't on this Mac (or the CRM is set to read from
// the linked device). The phone sends history once, when the device is linked.
function wantFullHistory () {
  if (process.env.CRM_FULL_HISTORY) return process.env.CRM_FULL_HISTORY === '1'
  if (readJson(path.join(DATA, 'settings.json'))?.readFrom === 'linked') return true
  return !['/Applications/WhatsApp.app', path.join(process.env.HOME || '', 'Applications/WhatsApp.app')].some((p) => fs.existsSync(p))
}
const HISTORY_TYPES = { 0: 'INITIAL_BOOTSTRAP', 1: 'INITIAL_STATUS_V3', 2: 'FULL', 3: 'RECENT', 4: 'PUSH_NAME', 5: 'NON_BLOCKING_DATA', 6: 'ON_DEMAND' }
let lastGroupFetch = 0

function logEvent (obj) { // diagnostics only: eventLine() drops message text, chat ids and phone numbers
  try {
    fs.appendFileSync(EVENTS, eventLine({ at: new Date().toISOString(), ...obj }) + '\n', { mode: 0o600 })
    const st = fs.statSync(EVENTS)
    if (st.size > 5_000_000) fs.writeFileSync(EVENTS, fs.readFileSync(EVENTS, 'utf8').split('\n').slice(-5000).join('\n'))
  } catch {}
}

// A crash that is not understood should not leave a half-working bridge behind: log it, and exit when it repeats so
// the supervisor (launchd KeepAlive / the Windows task) starts a clean one. A single stray error only shows in /status.
const crashes = []
function noteCrash (kind, e) {
  state.error = `${kind}: ${String(e?.message || e).slice(0, 200)}`
  logEvent({ type: kind, msg: String(e?.message || e).slice(0, 200) })
  const t = Date.now(); crashes.push(t)
  while (crashes.length && t - crashes[0] > 60e3) crashes.shift()
  if (crashes.length >= 5) { console.error('too many unhandled errors, exiting for a clean restart'); process.exit(1) }
}
process.on('unhandledRejection', (e) => noteCrash('unhandled', e))
process.on('uncaughtException', (e) => noteCrash('uncaught', e))

// WhatsApp refuses to link clients that report an outdated web version - always use the current one. The lookup is
// bounded by the connection manager (offline / blocked network): then Baileys' bundled version is used.
const conn = createConnection({
  state,
  log: logEvent,
  lastViewAt: () => lastViewAt,
  config: { idleAfter: IDLE_AFTER },
  fetchVersion: process.env.CRM_WA_WS_URL ? undefined : fetchLatestBaileysVersion,
  loadAuth: async () => { const { state: auth, saveCreds } = await useMultiFileAuthState(AUTH); return { auth, saveCreds } },
  quarantineAuth: () => { fs.renameSync(AUTH, `${AUTH}.corrupt-${Date.now()}`); fs.mkdirSync(AUTH, { recursive: true, mode: 0o700 }) },
  wipeAuth: () => { fs.rmSync(AUTH, { recursive: true, force: true }); fs.mkdirSync(AUTH, { recursive: true, mode: 0o700 }) },
  qrToDataUrl: (qr) => QRCode.toDataURL(qr, { margin: 1, width: 300 }),
  // A device that is already linked keeps the identity it was linked with; a new link decides now.
  linkInfo: (linked) => {
    const link = linked ? (readJson(LINK_INFO) || { fullHistory: false }) : { fullHistory: wantFullHistory() }
    if (!linked) try { fs.writeFileSync(LINK_INFO, JSON.stringify(link), { mode: 0o600 }) } catch {}
    state.store.fullHistory = link.fullHistory
    return link
  },
  makeSocket: ({ auth, version, link }) => {
    const sock = makeWASocket({
      auth,
      ...(version ? { version } : {}),
      logger: P({ level: 'silent' }),
      // A desktop client + syncFullHistory asks the phone for the full message history; otherwise recent only.
      // (WhatsApp refuses web clients that claim to be the Mac desktop app with full sync - Windows desktop is accepted.)
      browser: link.fullHistory ? Browsers.windows('Desktop') : Browsers.macOS('Chrome'),
      markOnlineOnConnect: false, // keep phone notifications working
      syncFullHistory: link.fullHistory,
      ...(process.env.CRM_WA_WS_URL ? { waWebSocketUrl: process.env.CRM_WA_WS_URL } : {}),
      connectTimeoutMs: 30000, keepAliveIntervalMs: 25000, defaultQueryTimeoutMs: 60000,
      ...(link.fullHistory ? { shouldSyncHistoryMessage: () => true } : {})
    })
    lockDown(sock)
    return sock
  },
  onSocket: (sock, { link }) => wireStore(sock, link),
  onOpen: (sock) => onOpen(sock),
  onClose: () => { storeAccount = null; state.store.account = 'unverified' } // re-checked on the next connect
})

// SAFETY: this CRM only sends text messages. Every API that can delete, clear, archive, leave or change
// chats, groups, contacts or messages is disabled here, so nothing in the CRM can ever do that.
function lockDown (sock) {
  const BLOCKED = ['chatModify', 'groupLeave', 'groupParticipantsUpdate', 'groupUpdateSubject', 'groupUpdateDescription',
    'groupSettingUpdate', 'groupRevokeInvite', 'groupCreate', 'groupToggleEphemeral', 'groupMemberAddMode', 'groupJoinApprovalMode',
    'updateBlockStatus', 'removeProfilePicture', 'updateProfilePicture', 'updateProfileName', 'updateProfileStatus',
    'sendMessageAck', 'readMessages', 'star', 'addOrEditContact', 'removeContact', 'addLabel', 'addChatLabel', 'removeChatLabel',
    'communityLeave', 'communityParticipantsUpdate', 'newsletterDelete', 'newsletterUnfollow',
    'appPatch', 'relayMessage', 'sendNode', 'query', 'updateDefaultDisappearingMode', 'chatModify', 'resyncAppState',
    'sendReceipt', 'sendReceipts', 'rejectCall', 'updateMediaMessage', 'groupAcceptInvite', 'groupInviteCode']
  for (const m of BLOCKED) if (typeof sock[m] === 'function') sock[m] = () => { throw new Error(`blocked by WhatsApp CRM: ${m}`) }
  const rawSend = sock.sendMessage.bind(sock)
  sock.sendMessage = (jid, content, opts) => {
    if (!content || typeof content.text !== 'string' || Object.keys(content).some((k) => k !== 'text')) throw new Error('blocked: only plain text can be sent')
    return rawSend(jid, { text: content.text }, opts)
  }
}

function onOpen (sock) {
  const link = { fullHistory: state.store.fullHistory }
  try { verifyStoreAccount(sock.user?.id) } catch (e) { storeAccount = null; state.store.error = 'account: ' + String(e?.message || e).slice(0, 160) }
  save('meta', (s) => {
    s.setMeta('me', state.me)
    s.setMeta('fullHistory', !!link.fullHistory)
    if (!s.getMeta('linkedAt')) s.setMeta('linkedAt', new Date().toISOString())
  })
  // group names and members (read-only query), at most every 6 hours
  if (store && Date.now() - lastGroupFetch > 6 * 3600e3) {
    setTimeout(async () => {
      if (conn.getSock() !== sock || state.status !== 'open') return
      try { const g = await sock.groupFetchAllParticipating(); lastGroupFetch = Date.now(); save('groups', (s) => s.groups(Object.values(g || {}))) } catch {}
    }, 8000)
  }
}

function wireStore (sock) {
  sock.ev.on('messages.upsert', ({ messages, type }) => {
    save('messages', (s) => s.messages(messages, type)) // live ('notify') and offline / sent-by-me ('append')
    if (type !== 'notify') return
    for (const m of messages) {
      state.lastMessageAt = new Date().toISOString()
      if (!m.key.fromMe) state.received++
    }
  })
  // ---- keep the local store in step with what the phone sends (read-only: nothing here acts on WhatsApp) ----
  sock.ev.on('messaging-history.set', (h) => {
    save('history', (s) => {
      const n = s.history(h)
      const prev = s.getMeta('history') || {}
      s.setMeta('history', { ...prev, lastType: HISTORY_TYPES[h.syncType] || String(h.syncType ?? ''), progress: h.progress ?? prev.progress ?? null,
        isLatest: !!h.isLatest, chunks: (prev.chunks || 0) + 1, messages: (prev.messages || 0) + n, at: new Date().toISOString() })
    })
  })
  sock.ev.on('messaging-history.status', ({ syncType, status }) => {
    save('history', (s) => { const prev = s.getMeta('history') || {}; s.setMeta('history', { ...prev, phases: { ...(prev.phases || {}), [HISTORY_TYPES[syncType] || syncType]: status } }) })
  })
  sock.ev.on('messages.update', (u) => save('updates', (s) => s.updates(u)))
  sock.ev.on('chats.upsert', (c) => save('chats', (s) => s.chats(c, true)))
  sock.ev.on('chats.update', (c) => save('chats', (s) => s.chats(c, false)))
  sock.ev.on('chats.delete', (ids) => save('chats', (s) => s.removeChats(ids)))
  sock.ev.on('contacts.upsert', (c) => save('contacts', (s) => s.contacts(c)))
  sock.ev.on('contacts.update', (c) => save('contacts', (s) => s.contacts(c)))
  sock.ev.on('lid-mapping.update', (m) => save('contacts', (s) => s.mappings(Array.isArray(m) ? m : [m])))
  sock.ev.on('groups.upsert', (g) => save('groups', (s) => s.groups(g)))
  sock.ev.on('groups.update', (g) => save('groups', (s) => s.groups(g)))
  sock.ev.on('group-participants.update', (u) => save('groups', (s) => s.participantsUpdate(u)))
}

function body (req) {
  return new Promise((resolve) => {
    let b = ''
    req.on('data', (c) => { b += c; if (b.length > 1e6) req.destroy() })
    req.on('end', () => { try { resolve(JSON.parse(b || '{}')) } catch { resolve({}) } })
    req.on('close', () => resolve({})) // oversized / aborted body: never leave the request hanging
    req.on('error', () => resolve({}))
  })
}

const server = http.createServer(async (req, res) => {
  const send = (code, obj) => { res.writeHead(code, { 'Content-Type': 'application/json; charset=utf-8' }); res.end(JSON.stringify(obj)) }
  const host = (req.headers.host || '').split(':')[0]
  if (!['127.0.0.1', 'localhost'].includes(host)) return send(403, { error: 'forbidden' })
  const tok = TOKEN()
  if (!tok || !tokenOk(req.headers['x-bridge-token'], tok)) return send(401, { error: 'bad token' })
  try {
    const url = new URL(req.url, 'http://127.0.0.1')
    if (req.method === 'GET' && url.pathname === '/status') {
      if (url.searchParams.get('view') === '1') {
        lastViewAt = Date.now()
        conn.view() // the user opened Connections: wake an idle bridge (fresh QR), give a replaced one another try
      }
      return send(200, state)
    }
    if (req.method === 'POST' && req.url === '/send') {
      const { jid, text, account } = await body(req)
      if (state.status !== 'open') return send(409, { error: 'המכשיר המקושר לא מחובר' })
      const sock = conn.getSock()
      const activeAccount = accountOf(sock?.user?.id)
      if (!activeAccount || accountKey(activeAccount) !== account) return send(409, { error: 'חשבון השליחה השתנה' })
      // @lid: people whose number WhatsApp keeps private (known only from the linked device)
      if (!jid || !/^[0-9-]+@(s\.whatsapp\.net|g\.us|lid)$/.test(jid) || !text?.trim()) return send(400, { error: 'bad request' })
      const r = await sock.sendMessage(jid, { text: text.trim() })
      state.sent++
      logEvent({ type: 'sent' })
      return send(200, { ok: true, id: r?.key?.id || null })
    }
    if (req.method === 'POST' && req.url === '/pair') {
      const { phone } = await body(req)
      return send(200, { code: await conn.requestPairing(phone) }) // waits for the socket to be ready; HttpError -> 4xx/5xx
    }
    if (req.method === 'POST' && req.url === '/logout') {
      await conn.logout() // also forgets the link locally when the socket was too far gone to log out properly
      return send(200, { ok: true })
    }
    send(404, { error: 'not found' })
  } catch (e) {
    send(e instanceof HttpError ? e.status : 500, { error: String(e?.message || e).slice(0, 300) })
  }
})
// Port taken = another bridge is running with the same WhatsApp link. A second one would connect too and the two
// would keep replacing each other (440): so do not connect at all, and exit (the supervisor retries later).
server.on('error', (e) => { console.error('bridge cannot listen on ' + PORT + ': ' + e.message); process.exit(1) })
server.listen(PORT, '127.0.0.1', () => { console.log(`bridge listening on 127.0.0.1:${PORT}`); conn.start() })
