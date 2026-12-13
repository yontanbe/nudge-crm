// WhatsApp CRM - linked-device connection state machine.
// Dependency-free on purpose: the real Baileys socket (and the QR / auth-file / version helpers) are injected by
// index.mjs, so tests/bridge-connection.test.mjs drives the very same code with a fake socket.
//
// Guarantees (each one is covered by a test):
//  * at most ONE live socket: a connect attempt is single-flight, every socket carries a generation number, and events
//    of a superseded socket are ignored; the old socket is ended before a new one is created
//  * backoff is bounded and only resets after a connection stayed up for a while (no tight open/close loop)
//  * 401 wipes the link and offers a fresh QR; 440 (replaced by another client) does NOT fight back; 515 (restart
//    after pairing) reconnects at once; 500/411/403 back off slowly; "QR attempts ended" goes idle when nobody looks
//  * the pairing code is requested only once the socket finished its handshake (first QR), is never left stale, and an
//    abandoned code attempt does not poison the next login
//  * a socket that never answers is given up on (handshake watchdog)

export const CODE = { loggedOut: 401, forbidden: 403, timedOut: 408, multideviceMismatch: 411, connectionClosed: 428,
  connectionReplaced: 440, badSession: 500, unavailableService: 503, restartRequired: 515 }

export const DEFAULTS = {
  backoffBase: 2000, backoffMax: 60000, // generic errors: 2s, 4s, 8s ... 60s
  slowBackoffMax: 5 * 60e3, // 403 / 411: something a reconnect will not fix
  replacedRetry: 10 * 60e3, replacedRetryMax: 60 * 60e3, // 440: another client owns the session; look again rarely
  replacedViewRetry: 2 * 60e3, // ...or when the Connections page is opened (at most this often)
  restartDelay: 500, restartMax: 5, // 515 right after pairing: reconnect now, but not forever
  loggedOutDelay: 2000, qrDelay: 1500,
  stableAfter: 30e3, // a connection must stay up this long before the backoff counter resets
  handshakeTimeout: 60e3, // no QR and no open after this: the socket is stuck
  versionTimeout: 5000, endTimeout: 3000, logoutTimeout: 8000,
  pairReadyWait: 20e3, // how long /pair waits for the socket to be ready
  pairRequestTimeout: 15e3, pairTotal: 35e3, // the whole /pair call stays under server.py's 40 s
  pairTtl: 150e3, pairAttempts: 3,
  idleAfter: 10 * 60e3
}

export class HttpError extends Error {
  constructor (status, message) { super(message); this.status = status }
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms))
function withTimeout (p, ms, what) {
  let t
  return Promise.race([Promise.resolve(p), new Promise((_, rej) => { t = setTimeout(() => rej(new Error(`${what || 'operation'} timed out`)), ms) })]).finally(() => clearTimeout(t))
}

// Baileys writes me = { name: '~' } when a pairing code is requested; only `registered` (set when the phone accepted
// the code) or a real pair-success (a real name / lid) makes it a link.
export function isLinked (creds) {
  if (!creds?.me?.id) return false
  return creds.me.name !== '~' || !!creds.registered
}
const isAbandonedPairing = (creds) => !!creds?.me?.id && creds.me.name === '~' && !creds.registered

export function normalizePhone (phone) {
  const digits = String(phone || '').replace(/\D/g, '')
  if (digits.length < 9 || digits.length > 15) throw new HttpError(400, 'מספר טלפון לא תקין')
  if (digits.startsWith('0')) throw new HttpError(400, 'יש להקליד את המספר עם קידומת מדינה (למשל 972501234567) ובלי 0 בהתחלה')
  return digits
}

const MSG = {
  loggedOut: 'החיבור נותק מהטלפון. צריך לסרוק QR מחדש.',
  replaced: 'החשבון חובר ממקום אחר (חיבור שני לאותו מכשיר מקושר). הגשר לא מתחבר מחדש כדי לא להילחם בו – פתח את עמוד החיבורים כדי לנסות שוב.',
  mismatch: 'וואטסאפ בטלפון לא תומך במכשירים מקושרים (multi-device). עדכן את האפליקציה בטלפון.',
  forbidden: 'וואטסאפ סירב לחיבור (403). ייתכן שהמספר חסום זמנית – הגשר ינסה שוב לאט.',
  badSession: 'שגיאת הפעלה בחיבור המקושר. אם זה נמשך: נתק וחבר מחדש.',
  corrupt: 'קובץ החיבור היה פגום ונשמר בצד. צריך לסרוק QR מחדש.',
  stuck: 'וואטסאפ לא ענה בזמן'
}

export function createConnection (opts) {
  const cfg = { ...DEFAULTS, ...(opts.config || {}) }
  const state = opts.state
  const log = opts.log || (() => {})
  const now = opts.now || Date.now
  const rand = opts.random || Math.random

  let sock = null // the one live socket (or null)
  let gen = 0 // generation of the current connect attempt; events of older sockets are ignored
  let creds = null // creds object of the current socket
  let connecting = null // single-flight promise of the running connect attempt
  let timer = null // the one pending (re)connect timer
  let hsTimer = null // handshake watchdog of the current socket
  let pairTimer = null
  let pairing = null // in-flight /pair request
  let pairDigits = null // phone the shown code was requested for (kept in memory only)
  let waiters = [] // /pair requests waiting for the socket to be ready
  let qrSeq = 0
  let retry = 0, openedAt = null, restartStreak = 0, loggedOutStreak = 0, replacedStreak = 0, badStreak = 0
  let wipes = 0, lastReplacedAt = 0
  let lastSave = Promise.resolve() // the newest credentials write: awaited before the next connect reads them back
  Object.assign(state, { nextAttemptAt: null, pairExpiresAt: null })

  const iso = (ms) => new Date(ms).toISOString()
  const set = (patch) => Object.assign(state, patch)

  // ---------- timers ----------
  function schedule (ms) { // exactly one pending connect timer: a later request replaces an earlier one
    clearTimeout(timer)
    state.nextAttemptAt = ms > 0 ? iso(now() + ms) : null
    timer = setTimeout(() => { timer = null; state.nextAttemptAt = null; run() }, ms)
    timer.unref?.()
  }
  function backoff (max) {
    const wait = Math.min(max, cfg.backoffBase * 2 ** Math.min(retry, 16))
    retry++
    return Math.round(wait * (1 + rand() * 0.1)) // small jitter, bounded by max * 1.1
  }
  const clearHandshake = () => { clearTimeout(hsTimer); hsTimer = null }
  function clearPair () {
    clearTimeout(pairTimer); pairTimer = null; pairDigits = null
    state.pairCode = null; state.pairExpiresAt = null
  }

  // ---------- sockets ----------
  async function endSocket (s) {
    if (!s) return
    for (const ev of ['connection.update', 'creds.update']) { try { s.ev?.removeAllListeners?.(ev) } catch {} }
    try { await withTimeout(s.end?.(undefined), cfg.endTimeout, 'end') } catch {}
  }

  function run () { // single-flight: a request while an attempt is running is absorbed by it
    if (connecting) return connecting
    connecting = connectOnce()
      .catch((e) => {
        set({ status: 'reconnecting', qr: null, error: String(e?.message || e).slice(0, 200) })
        schedule(backoff(cfg.backoffMax))
      })
      .finally(() => { connecting = null })
    return connecting
  }

  async function connectOnce () {
    const myGen = ++gen
    clearHandshake()
    const old = sock; sock = null
    if (old) await endSocket(old)
    if (myGen !== gen) return
    set({ qr: null })
    clearPair()
    await lastSave
    let loaded
    try { loaded = await opts.loadAuth() } catch (e) {
      if (e?.name !== 'AuthFileCorruptError') throw e
      await opts.quarantineAuth?.(e) // never deleted: set aside for recovery by hand
      wipes++
      set({ status: 'loggedOut', me: null, error: MSG.corrupt })
      log({ type: 'authCorrupt' })
      schedule(cfg.loggedOutDelay)
      return
    }
    if (myGen !== gen) return
    const { auth, saveCreds } = loaded
    const linked = isLinked(auth.creds)
    if (!linked && isAbandonedPairing(auth.creds)) { // a pairing code nobody used would make the next connect log in as that phone
      auth.creds.me = undefined; auth.creds.pairingCode = undefined
      try { await saveCreds() } catch {}
    }
    let version
    if (opts.fetchVersion) {
      try { const v = await withTimeout(opts.fetchVersion(), cfg.versionTimeout, 'version'); version = v?.version || undefined } catch {}
      if (version) state.version = version.join('.')
    }
    if (myGen !== gen) return
    const link = opts.linkInfo ? opts.linkInfo(linked) : {}
    const s = await opts.makeSocket({ auth, version, link })
    if (myGen !== gen) { await endSocket(s); return }
    sock = s; creds = auth.creds
    s.ev.on('creds.update', () => {
      if (myGen !== gen) return // never write the credentials of a socket we already dropped (they could undo a logout wipe)
      lastSave = lastSave.then(saveCreds).catch((e) => log({ type: 'credsSaveFailed', msg: String(e?.message || e).slice(0, 120) }))
    })
    s.ev.on('connection.update', (u) => { onUpdate(myGen, s, u).catch((e) => log({ type: 'updateError', msg: String(e?.message || e).slice(0, 160) })) })
    opts.onSocket?.(s, { link, linked })
    hsTimer = setTimeout(() => { // never reached the QR / open stage
      if (myGen !== gen || sock !== s || state.status === 'qr' || state.status === 'open') return
      closed(myGen, s, Object.assign(new Error(MSG.stuck), { output: { statusCode: CODE.timedOut } }), true)
    }, cfg.handshakeTimeout)
    hsTimer.unref?.()
  }

  // ---------- events ----------
  async function onUpdate (myGen, s, u) {
    if (myGen !== gen || sock !== s) return // a superseded socket must not touch the state
    const { connection, lastDisconnect, qr } = u
    if (connection || lastDisconnect) log({ type: 'conn', connection, code: lastDisconnect?.error?.output?.statusCode, msg: String(lastDisconnect?.error?.message || '').slice(0, 200) })
    if (qr) {
      clearHandshake()
      loggedOutStreak = 0 // WhatsApp is handing out QR codes: registration works
      const seq = ++qrSeq
      set({ status: 'qr', error: null })
      let img = null
      try { img = await opts.qrToDataUrl(qr) } catch (e) { set({ error: 'QR: ' + e.message }) }
      if (myGen !== gen || sock !== s || state.status !== 'qr' || seq !== qrSeq) return // the connection moved on while the image was made
      set({ qr: img })
      const ready = waiters; waiters = []
      for (const w of ready) w(s)
    }
    if (connection === 'open') onOpen(s)
    if (connection === 'close') closed(myGen, s, lastDisconnect?.error, false)
  }

  function onOpen (s) {
    clearHandshake(); clearPair()
    openedAt = now()
    restartStreak = loggedOutStreak = replacedStreak = badStreak = 0
    set({ status: 'open', qr: null, error: null, since: iso(now()), me: s.user ? { id: s.user.id, name: s.user.name } : null, nextAttemptAt: null })
    log({ type: 'open' })
    opts.onOpen?.(s)
  }

  function closed (myGen, s, error, local) {
    if (myGen !== gen || sock !== s) return
    clearHandshake(); clearPair()
    sock = null
    qrSeq++
    const wasOpenFor = openedAt ? now() - openedAt : 0
    openedAt = null
    if (wasOpenFor >= cfg.stableAfter) retry = 0
    const code = error?.output?.statusCode
    const msg = String(error?.message || code || 'closed')
    opts.onClose?.()
    if (local) endSocket(s) // we gave up on it: make sure it is really gone
    else for (const ev of ['connection.update', 'creds.update']) { try { s.ev?.removeAllListeners?.(ev) } catch {} }
    const linked = isLinked(creds)
    const qrExpired = /QR refs attempts ended/i.test(msg)

    if (code === CODE.loggedOut) {
      wipeAndRestart(MSG.loggedOut, Math.min(cfg.backoffMax, cfg.loggedOutDelay * 2 ** Math.min(loggedOutStreak++, 10)))
      log({ type: 'loggedOut' })
    } else if (code === CODE.connectionReplaced) {
      // another client took this session over: reconnecting at once would just make both kick each other out forever
      lastReplacedAt = now()
      set({ status: 'replaced', qr: null, error: MSG.replaced })
      schedule(Math.min(cfg.replacedRetryMax, cfg.replacedRetry * 2 ** Math.min(replacedStreak++, 8)))
      log({ type: 'replaced' })
    } else if (code === CODE.restartRequired && restartStreak < cfg.restartMax) {
      restartStreak++ // normal right after pairing: WhatsApp asks for a fresh connection with the new credentials
      set({ status: 'reconnecting', qr: null, error: null })
      schedule(cfg.restartDelay)
    } else if (qrExpired && !linked) {
      if (now() - (opts.lastViewAt?.() ?? now()) > cfg.idleAfter) { // no one is scanning: stop asking WhatsApp for codes
        set({ status: 'idle', qr: null, error: null, nextAttemptAt: null })
        log({ type: 'idle' })
      } else {
        set({ status: 'reconnecting', qr: null, error: msg.slice(0, 200) })
        schedule(cfg.qrDelay) // an unscanned QR simply expired: a fresh one right away
      }
    } else if (code === CODE.multideviceMismatch || code === CODE.forbidden) {
      set({ status: 'error', qr: null, error: code === CODE.forbidden ? MSG.forbidden : MSG.mismatch })
      schedule(backoff(cfg.slowBackoffMax))
    } else if (code === CODE.badSession) {
      badStreak++
      if (!linked && badStreak >= 3) { // never linked and the saved state keeps being refused: start clean
        badStreak = 0
        wipeAndRestart(MSG.badSession, cfg.loggedOutDelay)
      } else {
        set({ status: 'reconnecting', qr: null, error: MSG.badSession })
        schedule(backoff(cfg.backoffMax))
      }
    } else {
      set({ status: 'reconnecting', qr: null, error: msg.slice(0, 200) })
      schedule(backoff(cfg.backoffMax))
    }
  }

  function wipeAndRestart (message, delay) {
    wipes++
    set({ status: 'loggedOut', qr: null, me: null, error: message })
    try { opts.wipeAuth() } catch (e) { state.error = 'wipe: ' + String(e?.message || e).slice(0, 160) }
    creds = null
    schedule(delay) // show a fresh QR
  }

  // ---------- public actions ----------
  function start () { schedule(0); return connecting || undefined }

  // The Connections page is open. Wake an idle bridge; give a "replaced" one an occasional new try.
  function view () {
    if (state.status === 'idle') { set({ status: 'starting' }); schedule(0) }
    else if (state.status === 'replaced' && now() - lastReplacedAt > cfg.replacedViewRetry) { lastReplacedAt = now(); set({ status: 'starting' }); schedule(0) }
  }

  function waitReady (deadline) { // resolves with the socket once it showed its first QR (= handshake finished)
    return new Promise((resolve, reject) => {
      if (sock && state.status === 'qr') return resolve(sock)
      let t
      const w = (s) => { clearTimeout(t); resolve(s) }
      t = setTimeout(() => { waiters = waiters.filter((x) => x !== w); reject(new HttpError(503, 'השירות עדיין מתחבר לוואטסאפ. נסה שוב בעוד כמה שניות.')) }, Math.max(1, deadline - now()))
      waiters.push(w)
    })
  }

  async function doPair (digits) {
    const deadline = now() + cfg.pairReadyWait
    if (state.status === 'idle') view()
    let lastErr
    for (let attempt = 0; attempt < cfg.pairAttempts; attempt++) {
      if (state.status === 'open' || isLinked(creds)) throw new HttpError(409, 'כבר מחובר')
      const s = await waitReady(deadline)
      const g = gen
      try {
        const code = await withTimeout(s.requestPairingCode(digits), cfg.pairRequestTimeout, 'pairing code')
        if (g !== gen || sock !== s) { lastErr = new Error('socket changed'); continue } // closed while waiting: ask the new one
        clearPair()
        pairDigits = digits
        set({ pairCode: code, pairExpiresAt: iso(now() + cfg.pairTtl) })
        pairTimer = setTimeout(() => { if (state.pairCode === code) clearPair() }, cfg.pairTtl)
        pairTimer.unref?.()
        log({ type: 'pairCode' })
        return code
      } catch (e) {
        lastErr = e
        if (g === gen && sock === s && !/closed|timed out|terminated/i.test(String(e?.message))) break // a real refusal: do not retry
        await sleep(100)
      }
    }
    throw new HttpError(502, 'לא הצלחתי לקבל קוד מוואטסאפ' + (lastErr ? ` (${String(lastErr.message || lastErr).slice(0, 120)})` : '') + '. נסה שוב.')
  }

  async function requestPairing (phone) {
    const digits = normalizePhone(phone)
    if (state.status === 'open' || isLinked(creds)) throw new HttpError(409, 'כבר מחובר')
    if (state.pairCode && pairDigits === digits) return state.pairCode // same phone, code still valid: do not invalidate it by asking again
    if (pairing) { try { await pairing } catch {} }
    if (state.pairCode && pairDigits === digits) return state.pairCode
    pairing = doPair(digits)
    const mine = pairing
    mine.catch(() => {}).finally(() => { if (pairing === mine) pairing = null })
    return await withTimeout(mine, cfg.pairTotal, 'pairing').catch((e) => { throw e instanceof HttpError ? e : new HttpError(504, 'וואטסאפ לא החזיר קוד בזמן. נסה שוב.') })
  }

  async function logout () {
    const before = wipes, s = sock
    let loggedOut = false
    if (s) { try { await withTimeout(s.logout?.(), cfg.logoutTimeout, 'logout'); loggedOut = true } catch {} }
    for (let i = 0; loggedOut && i < 100 && wipes === before; i++) await sleep(20) // the close(401) handler wipes the link
    if (wipes === before) { // the socket was not connected enough to log out: still forget the link locally
      gen++; connecting = null
      const old = sock; sock = null
      clearHandshake(); clearPair(); qrSeq++
      if (old) await endSocket(old)
      opts.onClose?.()
      wipeAndRestart(MSG.loggedOut, cfg.loggedOutDelay)
    }
  }

  async function stop () { // tests / shutdown
    gen++; clearTimeout(timer); timer = null; clearHandshake(); clearPair()
    const old = sock; sock = null
    for (const w of waiters) w(null)
    waiters = []
    await endSocket(old)
  }

  return { start, view, requestPairing, logout, stop, schedule, run,
    getSock: () => sock, generation: () => gen, isLinked: () => state.status === 'open' || isLinked(creds),
    _debug: () => ({ retry, restartStreak, loggedOutStreak, replacedStreak, badStreak, wipes, timer: !!timer, connecting: !!connecting, hs: !!hsTimer }) }
}
