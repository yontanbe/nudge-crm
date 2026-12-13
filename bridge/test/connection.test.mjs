// node --test bridge/test   Drives bridge/connection.mjs (the real state machine) with a FAKE WhatsApp socket.
// No network, no WhatsApp, no Baileys: the socket emits qr / open / close(401|408|428|440|500|515) like Baileys does.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { EventEmitter } from 'node:events'
import { createConnection, HttpError, isLinked, normalizePhone } from '../connection.mjs'

const sleep = (ms) => new Promise((r) => setTimeout(r, ms))
async function until (fn, ms = 1500, what = 'condition') {
  const t0 = Date.now()
  while (Date.now() - t0 < ms) { if (await fn()) return; await sleep(5) }
  throw new Error('timed out waiting for ' + what)
}
const boom = (code, message) => Object.assign(new Error(message || 'closed ' + code), { output: { statusCode: code } })

// Baileys' socket as far as the bridge uses it. After a close it is "ended" (autoConnect sockets destroy themselves).
class FakeSock {
  constructor (h, n) {
    this.h = h; this.n = n; this.ev = new EventEmitter(); this.ev.removeAllListeners = this.ev.removeAllListeners.bind(this.ev)
    this.ended = false; this.endCalls = 0; this.handshaken = false; this.pairCalls = []; this.user = null
    this.authState = h.auth
  }
  update (u) { if (!this.ended) this.ev.emit('connection.update', u) }
  qr (ref = 'ref' + this.n) { this.handshaken = true; this.update({ qr: ref }) }
  open () { this.user = { id: '972500000001:7@s.whatsapp.net', name: 'Me' }; this.update({ connection: 'open' }) }
  close (code, message) { this.update({ connection: 'close', lastDisconnect: { error: boom(code, message), date: new Date() } }); this.ended = true }
  async end () { this.endCalls++; this.ended = true }
  async logout () {
    if (this.h.logoutHangs) return new Promise(() => {})
    if (this.h.logoutThrows) throw new Error('Connection Closed')
    queueMicrotask(() => this.close(401, 'Intentional Logout'))
  }
  async requestPairingCode (phone) {
    this.pairCalls.push(phone)
    if (this.h.pairDelay) await sleep(this.h.pairDelay)
    if (this.ended || !this.handshaken) throw new Error('Connection Closed') // what Baileys does before the handshake finished
    if (this.h.pairFails) throw new Error('rate-overlimit')
    this.h.auth.creds.me = { id: phone + '@s.whatsapp.net', name: '~' }
    this.ev.emit('creds.update', {})
    return this.h.code || 'ABCD1234'
  }
}

function harness (over = {}, cfg = {}) {
  const h = {
    sockets: [], wipes: 0, saves: 0, quarantined: 0, violations: 0, calls: [], lastView: Date.now(), logs: [],
    auth: { creds: { me: undefined, registered: false } }, loadDelay: 0, loadError: null,
    ...over
  }
  const state = { status: 'starting', qr: null, pairCode: null, me: null, since: null, error: null, version: null, store: {} }
  const conn = createConnection({
    state,
    log: (o) => h.logs.push(o),
    random: () => 0,
    lastViewAt: () => h.lastView,
    config: { backoffBase: 20, backoffMax: 160, slowBackoffMax: 320, replacedRetry: 400, replacedRetryMax: 800, replacedViewRetry: 0, restartDelay: 5,
      loggedOutDelay: 10, qrDelay: 10, stableAfter: 150, handshakeTimeout: 150, versionTimeout: 40, endTimeout: 100, logoutTimeout: 80, pairReadyWait: 400,
      pairRequestTimeout: 150, pairTotal: 800, pairTtl: 300, idleAfter: 1000, ...cfg },
    loadAuth: async () => {
      if (h.loadDelay) await sleep(h.loadDelay)
      if (h.loadError) { const e = h.loadError; h.loadError = null; throw e }
      return { auth: h.auth, saveCreds: async () => { h.saves++ } }
    },
    quarantineAuth: () => { h.quarantined++ },
    wipeAuth: () => { h.wipes++; h.auth = { creds: { me: undefined, registered: false } } },
    fetchVersion: h.fetchVersion,
    qrToDataUrl: async (qr) => { if (h.qrDelay) await sleep(h.qrDelay); return 'data:image/png;base64,' + Buffer.from(qr).toString('base64') },
    makeSocket: async ({ auth, version }) => {
      if (h.sockets.some((s) => !s.ended)) h.violations++ // two live sockets at once = a leak / a fight
      const s = new FakeSock(h, h.sockets.length + 1)
      s.version = version; h.calls.push(Date.now())
      h.sockets.push(s)
      return s
    }
  })
  h.state = state; h.conn = conn
  h.live = () => h.sockets.filter((s) => !s.ended)
  h.last = () => h.sockets[h.sockets.length - 1]
  return h
}
const stopAll = async (h) => { await h.conn.stop() }

test('QR scan: starting -> qr (with image) -> open; one socket', async () => {
  const h = harness()
  h.conn.start()
  await until(() => h.last()?.ev.listenerCount('connection.update') > 0)
  h.last().update({ connection: 'connecting' })
  h.last().qr('qr-one')
  await until(() => h.state.status === 'qr' && h.state.qr)
  assert.match(h.state.qr, /^data:image\/png;base64,/)
  h.last().qr('qr-two') // WhatsApp rotates the code
  await until(() => h.state.qr === 'data:image/png;base64,' + Buffer.from('qr-two').toString('base64'))
  h.last().open()
  await until(() => h.state.status === 'open')
  assert.equal(h.state.qr, null); assert.equal(h.state.error, null); assert.equal(h.state.me.name, 'Me'); assert.ok(h.state.since)
  assert.equal(h.sockets.length, 1); assert.equal(h.violations, 0)
  await stopAll(h)
})

test('a QR image that finishes after "open" never resurrects the QR (race)', async () => {
  const h = harness({ qrDelay: 60 })
  h.conn.start(); await until(() => h.last())
  h.last().qr('late'); h.last().open()
  await until(() => h.state.status === 'open')
  await sleep(120)
  assert.equal(h.state.status, 'open'); assert.equal(h.state.qr, null)
  await stopAll(h)
})

test('repeated 428 closes: backoff grows, is bounded, and there is never more than one live socket', async () => {
  const h = harness()
  h.conn.start(); await until(() => h.sockets.length === 1)
  for (let i = 0; i < 7; i++) {
    const n = h.sockets.length
    h.last().close(428, 'Connection Terminated')
    assert.equal(h.state.status, 'reconnecting')
    await until(() => h.sockets.length === n + 1, 1000, 'reconnect ' + i)
  }
  const gaps = h.calls.slice(1).map((t, i) => t - h.calls[i])
  assert.ok(gaps[3] > gaps[0], 'backoff grows: ' + gaps)
  assert.ok(Math.max(...gaps) < 160 * 1.1 + 80, 'backoff is capped: ' + gaps) // cap + scheduler slack
  assert.equal(h.violations, 0); assert.equal(h.live().length, 1)
  await stopAll(h)
})

test('flapping connection (open then close at once) does not reset the backoff; a stable one does', async () => {
  const h = harness()
  h.conn.start(); await until(() => h.sockets.length === 1)
  for (let i = 0; i < 3; i++) { h.last().open(); h.last().close(428); await until(() => h.sockets.length === i + 2, 1000) }
  assert.ok(h.conn._debug().retry >= 3, 'retry kept counting: ' + h.conn._debug().retry)
  h.last().open(); await sleep(190) // stays up past stableAfter
  h.last().close(408, 'Timed Out')
  assert.equal(h.conn._debug().retry, 1, 'reset by the stable connection, then one step for this failure')
  await until(() => h.sockets.length === 5)
  await stopAll(h)
})

test('401 loggedOut: link wiped, state cleared, a fresh socket shows a QR', async () => {
  const h = harness({ auth: { creds: { me: { id: '972500000001:1@s.whatsapp.net', name: 'Me' }, registered: true } } })
  h.conn.start(); await until(() => h.sockets.length === 1)
  h.last().open(); await until(() => h.state.status === 'open')
  h.last().close(401, 'Logged Out')
  assert.equal(h.state.status, 'loggedOut'); assert.equal(h.state.me, null); assert.equal(h.wipes, 1)
  assert.match(h.state.error, /QR/)
  await until(() => h.sockets.length === 2)
  assert.equal(h.auth.creds.me, undefined, 'the new socket starts from empty credentials')
  h.last().qr(); await until(() => h.state.status === 'qr')
  assert.equal(h.wipes, 1); assert.equal(h.violations, 0)
  await stopAll(h)
})

test('401 again and again (WhatsApp refuses): bounded delay, one wipe per close, no socket pile-up', async () => {
  const h = harness()
  h.conn.start(); await until(() => h.sockets.length === 1)
  for (let i = 0; i < 4; i++) { h.last().close(401); await until(() => h.sockets.length === i + 2, 1500) }
  assert.equal(h.wipes, 4); assert.equal(h.violations, 0)
  await stopAll(h)
})

test('440 connectionReplaced: does NOT reconnect by itself (no fight); a page view retries', async () => {
  const h = harness()
  h.conn.start(); await until(() => h.sockets.length === 1)
  h.last().open(); await until(() => h.state.status === 'open')
  h.last().close(440, 'Stream Errored (conflict)')
  assert.equal(h.state.status, 'replaced'); assert.match(h.state.error, /חובר ממקום אחר/)
  assert.equal(h.wipes, 0, 'a replaced link is kept')
  await sleep(250) // longer than any normal backoff
  assert.equal(h.sockets.length, 1, 'no reconnect loop')
  h.conn.view()
  await until(() => h.sockets.length === 2)
  assert.equal(h.violations, 0)
  await stopAll(h)
})

test('440 retries only on the slow timer, and the slow timer grows', async () => {
  const h = harness({}, { replacedRetry: 60, replacedRetryMax: 200 })
  h.conn.start(); await until(() => h.sockets.length === 1)
  h.last().close(440); const t1 = Date.now()
  await until(() => h.sockets.length === 2, 1000); const gap1 = Date.now() - t1
  h.last().close(440); const t2 = Date.now()
  await until(() => h.sockets.length === 3, 1000); const gap2 = Date.now() - t2
  assert.ok(gap2 > gap1, `${gap1} -> ${gap2}`)
  await stopAll(h)
})

test('515 restartRequired right after the QR scan reconnects at once, and is not an error', async () => {
  const h = harness()
  h.conn.start(); await until(() => h.sockets.length === 1)
  h.last().qr(); await until(() => h.state.status === 'qr')
  h.auth.creds.me = { id: '972500000001:2@s.whatsapp.net', name: 'Me' } // pair-success wrote the identity
  const t = Date.now()
  h.last().close(515, 'Stream Errored (restart required)')
  assert.equal(h.state.status, 'reconnecting'); assert.equal(h.state.error, null); assert.equal(h.wipes, 0)
  await until(() => h.sockets.length === 2)
  assert.ok(Date.now() - t < 100)
  h.last().open(); await until(() => h.state.status === 'open')
  assert.equal(h.conn._debug().restartStreak, 0)
  await stopAll(h)
})

test('515 over and over falls back to the backoff instead of spinning', async () => {
  const h = harness({}, { restartMax: 3, restartDelay: 1, backoffBase: 60, backoffMax: 60 })
  h.conn.start(); await until(() => h.sockets.length === 1)
  for (let i = 0; i < 3; i++) { h.last().close(515); await until(() => h.sockets.length === i + 2) }
  const t = Date.now(); h.last().close(515)
  await until(() => h.sockets.length === 5, 1000)
  assert.ok(Date.now() - t >= 55, 'normal backoff after restartMax')
  await stopAll(h)
})

test('500 badSession: never-linked state is wiped after 3 in a row; a linked session is kept', async () => {
  const h = harness()
  h.conn.start(); await until(() => h.sockets.length === 1)
  for (let i = 0; i < 3; i++) { h.last().close(500, 'Bad Session'); await until(() => h.sockets.length === i + 2, 1500) }
  assert.equal(h.wipes, 1)
  const l = harness({ auth: { creds: { me: { id: '972500000001:1@s.whatsapp.net', name: 'Me' }, registered: true } } })
  l.conn.start(); await until(() => l.sockets.length === 1)
  for (let i = 0; i < 5; i++) { l.last().close(500, 'Bad Session'); await until(() => l.sockets.length === i + 2, 1500) }
  assert.equal(l.wipes, 0); assert.equal(l.state.status, 'reconnecting'); assert.match(l.state.error, /שגיאת הפעלה/)
  await stopAll(h); await stopAll(l)
})

test('411 / 403: reported, slow retry, never wiped', async () => {
  const h = harness()
  h.conn.start(); await until(() => h.sockets.length === 1)
  h.last().close(411); assert.equal(h.state.status, 'error'); assert.match(h.state.error, /multi-device/)
  await until(() => h.sockets.length === 2)
  h.last().close(403); assert.equal(h.state.status, 'error'); assert.match(h.state.error, /403/)
  assert.equal(h.wipes, 0)
  await stopAll(h)
})

test('"QR refs attempts ended": fresh QR while viewed, idle when nobody looks, wakes on a view', async () => {
  const h = harness({}, { idleAfter: 100 })
  h.conn.start(); await until(() => h.sockets.length === 1)
  h.last().qr(); await until(() => h.state.status === 'qr')
  h.lastView = Date.now()
  h.last().close(408, 'QR refs attempts ended')
  await until(() => h.sockets.length === 2) // a fresh QR right away
  h.last().qr(); await until(() => h.state.status === 'qr')
  h.lastView = Date.now() - 5000 // nobody has looked for a while
  h.state.pairCode = 'STALE0000'
  h.last().close(408, 'QR refs attempts ended')
  assert.equal(h.state.status, 'idle'); assert.equal(h.state.qr, null); assert.equal(h.state.pairCode, null)
  await sleep(120); assert.equal(h.sockets.length, 2, 'idle: no more QR requests')
  h.conn.view(); assert.equal(h.state.status, 'starting')
  await until(() => h.sockets.length === 3)
  await stopAll(h)
})

test('single flight: many simultaneous reconnect requests and close storms create exactly one socket per attempt', async () => {
  const h = harness({ loadDelay: 30 })
  for (let i = 0; i < 10; i++) h.conn.run()
  h.conn.start(); h.conn.view()
  await until(() => h.sockets.length >= 1)
  await sleep(100)
  assert.equal(h.sockets.length, 1)
  const first = h.last()
  // the same socket reports its death three times (close + transport + timeout paths): only the first counts
  first.update({ connection: 'close', lastDisconnect: { error: boom(428) } })
  first.ended = false
  first.update({ connection: 'close', lastDisconnect: { error: boom(428) } })
  first.update({ connection: 'close', lastDisconnect: { error: boom(408) } })
  first.ended = true
  h.conn.schedule(0); h.conn.schedule(0)
  await until(() => h.sockets.length === 2); await sleep(150)
  assert.equal(h.sockets.length, 2); assert.equal(h.violations, 0)
  await stopAll(h)
})

test('events from a superseded socket are ignored', async () => {
  const h = harness()
  h.conn.start(); await until(() => h.sockets.length === 1)
  const old = h.last()
  const ghost = old.ev.listeners('connection.update')[0] // a handler that outlived the socket (in-flight callback)
  old.close(428); await until(() => h.sockets.length === 2)
  h.last().qr(); await until(() => h.state.status === 'qr')
  ghost({ connection: 'open' }); ghost({ connection: 'close', lastDisconnect: { error: boom(401) } }); await sleep(10)
  assert.equal(h.state.status, 'qr', 'a ghost open/close did not change the state'); assert.equal(h.wipes, 0)
  assert.equal(h.sockets.length, 2)
  await stopAll(h)
})

test('a live socket is ended before a new one is created (view on a wedged state / forced restart)', async () => {
  const h = harness()
  h.conn.start(); await until(() => h.sockets.length === 1)
  const first = h.last(); first.qr()
  h.conn.schedule(0)
  await until(() => h.sockets.length === 2)
  assert.ok(first.ended && first.endCalls >= 1, 'old socket was ended')
  assert.equal(h.violations, 0); assert.equal(h.live().length, 1)
  await stopAll(h)
})

test('handshake watchdog: a socket that never produces a QR or open is dropped and retried with backoff', async () => {
  const h = harness()
  h.conn.start(); await until(() => h.sockets.length === 1)
  await until(() => h.sockets.length === 2, 1000, 'retry after the stuck socket')
  assert.ok(h.sockets[0].ended); assert.equal(h.violations, 0)
  assert.match(h.state.error || '', /לא ענה בזמן/)
  await stopAll(h)
})

test('fetchLatestBaileysVersion that hangs or fails does not block connecting', async () => {
  const hang = harness({ fetchVersion: () => new Promise(() => {}) })
  hang.conn.start(); await until(() => hang.sockets.length === 1, 500)
  assert.equal(hang.sockets[0].version, undefined)
  const bad = harness({ fetchVersion: async () => { throw new Error('getaddrinfo ENOTFOUND') } })
  bad.conn.start(); await until(() => bad.sockets.length === 1)
  const ok = harness({ fetchVersion: async () => ({ version: [2, 3000, 1] }) })
  ok.conn.start(); await until(() => ok.sockets.length === 1)
  assert.deepEqual(ok.sockets[0].version, [2, 3000, 1]); assert.equal(ok.state.version, '2.3000.1')
  await stopAll(hang); await stopAll(bad); await stopAll(ok)
})

test('corrupt credentials are set aside (not deleted) and a fresh QR follows', async () => {
  const h = harness({ loadError: Object.assign(new Error('Auth file is corrupt'), { name: 'AuthFileCorruptError' }) })
  h.conn.start()
  await until(() => h.quarantined === 1)
  assert.equal(h.state.status, 'loggedOut')
  await until(() => h.sockets.length === 1)
  h.last().qr(); await until(() => h.state.status === 'qr')
  await stopAll(h)
})

test('other load errors (disk) back off and retry instead of crashing', async () => {
  const h = harness({ loadError: new Error('EACCES') })
  h.conn.start()
  await until(() => h.state.status === 'reconnecting' && /EACCES/.test(h.state.error))
  await until(() => h.sockets.length === 1)
  await stopAll(h)
})

test('credentials of a dropped socket are never saved (cannot undo a logout wipe)', async () => {
  const h = harness()
  h.conn.start(); await until(() => h.sockets.length === 1)
  const old = h.last()
  old.close(428); await until(() => h.sockets.length === 2)
  const before = h.saves
  old.ev.emit('creds.update', {}); await sleep(20)
  assert.equal(h.saves, before)
  h.last().ev.emit('creds.update', {}); await until(() => h.saves === before + 1)
  await stopAll(h)
})

// ---------------- pairing code ----------------
test('pairing code requested before the socket is ready waits for the first QR (handshake) and asks exactly once', async () => {
  const h = harness({ loadDelay: 30 })
  h.conn.start()
  const p = h.conn.requestPairing('+972 50-123-4567') // immediately: no socket exists yet
  await until(() => h.sockets.length === 1)
  await sleep(40)
  assert.deepEqual(h.last().pairCalls, [], 'not asked before the handshake')
  h.last().update({ connection: 'connecting' }); await sleep(10)
  assert.deepEqual(h.last().pairCalls, [], 'not asked on "connecting" either')
  h.last().qr()
  const code = await p
  assert.equal(code, 'ABCD1234'); assert.equal(h.state.pairCode, 'ABCD1234'); assert.ok(h.state.pairExpiresAt)
  assert.deepEqual(h.last().pairCalls, ['972501234567'])
  await stopAll(h)
})

test('pairing code: same phone again returns the same code without asking WhatsApp again; concurrent calls share one request', async () => {
  const h = harness({ pairDelay: 30 })
  h.conn.start(); await until(() => h.last()); h.last().qr(); await until(() => h.state.status === 'qr')
  const [a, b] = await Promise.all([h.conn.requestPairing('972501234567'), h.conn.requestPairing('972501234567')])
  assert.equal(a, b); assert.equal(h.last().pairCalls.length, 1)
  assert.equal(await h.conn.requestPairing('972501234567'), a); assert.equal(h.last().pairCalls.length, 1)
  await h.conn.requestPairing('972509999999') // another phone: a new code
  assert.equal(h.last().pairCalls.length, 2)
  await stopAll(h)
})

test('pairing code is cleared on expiry, on close, and on open (never stale)', async () => {
  const h = harness()
  h.conn.start(); await until(() => h.last()); h.last().qr(); await until(() => h.state.status === 'qr')
  await h.conn.requestPairing('972501234567'); assert.ok(h.state.pairCode)
  await until(() => h.state.pairCode === null && h.state.pairExpiresAt === null, 1000, 'expiry') // pairTtl 300ms
  await h.conn.requestPairing('972501234567'); assert.ok(h.state.pairCode)
  h.last().close(428); assert.equal(h.state.pairCode, null)
  await until(() => h.sockets.length === 2); h.last().qr(); await until(() => h.state.status === 'qr')
  await h.conn.requestPairing('972501234567'); assert.ok(h.state.pairCode)
  h.last().open(); assert.equal(h.state.pairCode, null); assert.equal(h.state.status, 'open')
  await stopAll(h)
})

test('pairing code survives the QR rotating on the same socket', async () => {
  const h = harness()
  h.conn.start(); await until(() => h.last()); h.last().qr(); await until(() => h.state.status === 'qr')
  await h.conn.requestPairing('972501234567')
  h.last().qr('next-qr'); await sleep(20)
  assert.equal(h.state.pairCode, 'ABCD1234'); assert.equal(h.state.status, 'qr')
  await stopAll(h)
})

test('the socket dies while the code is being requested: it is asked again on the next socket', async () => {
  const h = harness({ pairDelay: 60 })
  h.conn.start(); await until(() => h.last()); h.last().qr(); await until(() => h.state.status === 'qr')
  const p = h.conn.requestPairing('972501234567')
  await sleep(15)
  const first = h.last(); first.close(428)
  await until(() => h.sockets.length === 2); h.last().qr()
  assert.equal(await p, 'ABCD1234')
  assert.equal(h.last().pairCalls.length, 1); assert.equal(h.state.pairCode, 'ABCD1234')
  await stopAll(h)
})

test('pairing errors: bad numbers 400, already linked 409, WhatsApp refusal 502, not ready 503 - and no stale code', async () => {
  const h = harness({}, { pairReadyWait: 80 })
  await assert.rejects(h.conn.requestPairing('12'), (e) => e instanceof HttpError && e.status === 400)
  await assert.rejects(h.conn.requestPairing('0501234567'), (e) => e.status === 400 && /קידומת/.test(e.message))
  await assert.rejects(h.conn.requestPairing('1'.repeat(16)), (e) => e.status === 400)
  assert.equal(normalizePhone('+44 7700 900123'), '447700900123')
  h.conn.start(); await until(() => h.last())
  await assert.rejects(h.conn.requestPairing('972501234567'), (e) => e.status === 503) // QR never came
  assert.equal(h.state.pairCode, null)
  h.last().qr(); await until(() => h.state.status === 'qr')
  h.pairFails = true
  await assert.rejects(h.conn.requestPairing('972501234567'), (e) => e.status === 502 && /rate-overlimit/.test(e.message))
  assert.equal(h.state.pairCode, null); assert.equal(h.last().pairCalls.length, 1, 'a real refusal is not retried blindly')
  h.pairFails = false
  h.last().open(); await until(() => h.state.status === 'open')
  await assert.rejects(h.conn.requestPairing('972501234567'), (e) => e.status === 409)
  await stopAll(h)
})

test('an abandoned pairing attempt does not poison the next connect (stale me {name:"~"} is reset)', async () => {
  const h = harness()
  h.conn.start(); await until(() => h.last()); h.last().qr(); await until(() => h.state.status === 'qr')
  await h.conn.requestPairing('972501234567')
  assert.equal(h.auth.creds.me.name, '~'); assert.equal(isLinked(h.auth.creds), false)
  h.last().close(408, 'QR refs attempts ended')
  await until(() => h.sockets.length === 2)
  assert.equal(h.auth.creds.me, undefined, 'the next socket registers (QR) instead of logging in as that phone')
  assert.equal(h.wipes, 0)
  assert.ok(h.saves >= 1)
  await stopAll(h)
})

test('a pairing code that WAS accepted (registered) is a link and survives the 515 restart', async () => {
  const h = harness()
  h.conn.start(); await until(() => h.last()); h.last().qr(); await until(() => h.state.status === 'qr')
  await h.conn.requestPairing('972501234567')
  h.auth.creds.registered = true // the phone accepted the code
  assert.equal(isLinked(h.auth.creds), true)
  h.last().close(515)
  await until(() => h.sockets.length === 2)
  assert.deepEqual(h.auth.creds.me && h.auth.creds.me.id, '972501234567@s.whatsapp.net', 'identity kept for the login')
  await stopAll(h)
})

// ---------------- logout ----------------
test('logout of an open link: one wipe, fresh QR afterwards', async () => {
  const h = harness({ auth: { creds: { me: { id: '972500000001:1@s.whatsapp.net', name: 'Me' }, registered: true } } })
  h.conn.start(); await until(() => h.last()); h.last().open(); await until(() => h.state.status === 'open')
  await h.conn.logout()
  assert.equal(h.wipes, 1); assert.equal(h.state.status === 'loggedOut' || h.state.status === 'starting' || h.state.status === 'qr', true)
  await until(() => h.sockets.length === 2); h.last().qr(); await until(() => h.state.status === 'qr')
  assert.equal(h.wipes, 1)
  await stopAll(h)
})

test('logout when the socket cannot log out (hangs / throws): the link is still forgotten locally', async () => {
  for (const mode of ['logoutHangs', 'logoutThrows']) {
    const h = harness({ [mode]: true, auth: { creds: { me: { id: '972500000001:1@s.whatsapp.net', name: 'Me' }, registered: true } } })
    h.conn.start(); await until(() => h.last()); h.last().open(); await until(() => h.state.status === 'open')
    const old = h.last()
    await h.conn.logout()
    assert.equal(h.wipes, 1, mode); assert.equal(h.state.me, null); assert.ok(old.ended)
    await until(() => h.sockets.length === 2); h.last().qr(); await until(() => h.state.status === 'qr')
    assert.equal(h.violations, 0)
    await stopAll(h)
  }
})

test('logout while only a QR is showing (no link yet) also ends in a clean fresh QR', async () => {
  const h = harness({ logoutThrows: true })
  h.conn.start(); await until(() => h.last()); h.last().qr(); await until(() => h.state.status === 'qr')
  await h.conn.logout()
  await until(() => h.sockets.length === 2); h.last().qr(); await until(() => h.state.status === 'qr')
  assert.equal(h.violations, 0)
  await stopAll(h)
})

test('status object is a plain, always-available object (the /status route returns it as is)', async () => {
  const h = harness()
  assert.doesNotThrow(() => JSON.stringify(h.state))
  h.conn.start(); await until(() => h.last())
  assert.doesNotThrow(() => JSON.stringify(h.state))
  await stopAll(h)
})
