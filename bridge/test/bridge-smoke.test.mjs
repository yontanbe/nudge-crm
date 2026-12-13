// The REAL bridge process (index.mjs + real Baileys sockets) against a local fake "WhatsApp" websocket that just
// hangs up. No internet, no WhatsApp account. Checks the wiring that the fake-socket tests cannot: the HTTP API,
// the bridge token, the reconnect loop with real Baileys sockets (bounded), /pair validation, and that a second
// bridge refuses to start (it would fight the first for the same WhatsApp link).
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { spawn } from 'node:child_process'
import fs from 'node:fs'
import net from 'node:net'
import os from 'node:os'
import path from 'node:path'
import http from 'node:http'
import { fileURLToPath } from 'node:url'
import { WebSocketServer } from 'ws'

const BRIDGE = path.join(path.dirname(fileURLToPath(import.meta.url)), '..', 'index.mjs')
const TOKEN = 'T'.repeat(43)
const sleep = (ms) => new Promise((r) => setTimeout(r, ms))
const freePort = () => new Promise((res) => { const s = net.createServer().listen(0, '127.0.0.1', () => { const p = s.address().port; s.close(() => res(p)) }) })

function call (port, method, route, { token = TOKEN, body, host } = {}) {
  return new Promise((resolve, reject) => {
    const req = http.request({ host: '127.0.0.1', port, method, path: route, headers: { ...(token ? { 'X-Bridge-Token': token } : {}), ...(host ? { Host: host } : {}), 'Content-Type': 'application/json' } }, (res) => {
      let b = ''; res.on('data', (c) => { b += c }); res.on('end', () => resolve({ status: res.statusCode, json: (() => { try { return JSON.parse(b) } catch { return null } })() }))
    })
    req.on('error', reject); req.setTimeout(3000, () => req.destroy(new Error('timeout')))
    req.end(body ? JSON.stringify(body) : undefined)
  })
}
async function waitFor (fn, ms, what) { const t = Date.now(); while (Date.now() - t < ms) { const v = await Promise.resolve().then(fn).catch(() => null); if (v) return v; await sleep(50) } throw new Error('timeout: ' + what) }

test('real bridge process: API, token, bounded reconnects, /pair validation, single instance', { timeout: 40000 }, async (t) => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'nudge-bridge-'))
  fs.writeFileSync(path.join(dir, '.bridge-token'), TOKEN, { mode: 0o600 })
  const wsPort = await freePort(), port = await freePort()
  const hits = []
  const wss = new WebSocketServer({ host: '127.0.0.1', port: wsPort })
  wss.on('connection', (ws) => { hits.push(Date.now()); ws.close() }) // WhatsApp "hangs up"
  const env = { ...process.env, CRM_DATA_DIR: dir, CRM_BRIDGE_PORT: String(port), CRM_WA_WS_URL: `ws://127.0.0.1:${wsPort}/ws/chat` }
  const run = (extra = {}) => { const p = spawn(process.execPath, ['--no-warnings', BRIDGE], { env: { ...env, ...extra }, stdio: ['ignore', 'pipe', 'pipe'] }); p.out = ''; p.stdout.on('data', (d) => { p.out += d }); p.stderr.on('data', (d) => { p.out += d }); return p }
  const bridge = run()
  t.after(async () => { bridge.kill('SIGKILL'); wss.close(); fs.rmSync(dir, { recursive: true, force: true }) })

  await waitFor(() => call(port, 'GET', '/status').then((r) => r.status === 200), 10000, 'bridge up')

  // auth: wrong / missing token and foreign Host headers are refused
  assert.equal((await call(port, 'GET', '/status', { token: 'x'.repeat(43) })).status, 401)
  assert.equal((await call(port, 'GET', '/status', { token: null })).status, 401)
  assert.equal((await call(port, 'GET', '/status', { host: 'evil.example.com' })).status, 403)

  // the status endpoint answers instantly whatever the connection is doing
  for (let i = 0; i < 20; i++) {
    const t0 = Date.now(); const r = await call(port, 'GET', '/status?view=1')
    assert.equal(r.status, 200); assert.ok(Date.now() - t0 < 500, 'status is fast')
    assert.ok(['starting', 'reconnecting', 'qr', 'open', 'loggedOut', 'idle'].includes(r.json.status), r.json.status)
    await sleep(20)
  }

  // reconnect loop with real Baileys sockets: bounded backoff, not a hot loop, nothing crashes
  await waitFor(() => hits.length >= 1, 8000, 'first connection attempt')
  const st = await waitFor(() => call(port, 'GET', '/status').then((r) => r.json.status === 'reconnecting' && r.json), 8000, 'reconnecting')
  assert.ok(st.error, 'the reason is shown'); assert.equal(st.qr, null); assert.equal(st.pairCode, null)
  await sleep(5000)
  assert.ok(hits.length >= 2 && hits.length <= 5, 'backoff keeps attempts rare: ' + hits.length)

  // /send refuses while not connected; /pair validates input; no stale code results from a failed pair
  assert.equal((await call(port, 'POST', '/send', { body: { jid: '972500000001@s.whatsapp.net', text: 'x', account: 'a' } })).status, 409)
  assert.equal((await call(port, 'POST', '/pair', { body: { phone: '12' } })).status, 400)
  const local = await call(port, 'POST', '/pair', { body: { phone: '0501234567' } })
  assert.equal(local.status, 400); assert.match(local.json.error, /קידומת/)
  assert.equal((await call(port, 'GET', '/status')).json.pairCode, null)

  // a second bridge on the same port must not connect to WhatsApp at all: it exits at once
  const before = hits.length
  const second = run()
  const code = await new Promise((res) => second.on('exit', res))
  assert.equal(code, 1); assert.match(second.out, /cannot listen/)
  await sleep(300)
  assert.ok(hits.length - before <= 1, 'the second bridge made no connection of its own')

  // logout with nothing linked still answers and leaves a usable state
  assert.equal((await call(port, 'POST', '/logout', { body: {} })).status, 200)
  await waitFor(() => call(port, 'GET', '/status').then((r) => ['reconnecting', 'loggedOut', 'starting'].includes(r.json.status)), 5000, 'state after logout')
  assert.equal(bridge.exitCode, null, 'the bridge is still running')
})
