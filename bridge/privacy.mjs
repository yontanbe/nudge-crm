// WhatsApp CRM - privacy helpers for the linked-device bridge. Dependency-free (validate / tests import it alone).
import crypto from 'node:crypto'
import fs from 'node:fs'
import path from 'node:path'

// ---------- credentials ----------
// The bridge accepts only data/.bridge-token (server.py <-> bridge). The web session / API token of the browser never work here.
export function tokenOk (given, expected) {
  if (typeof given !== 'string' || typeof expected !== 'string' || expected.length < 32) return false
  const a = Buffer.from(given); const b = Buffer.from(expected)
  return a.length === b.length && crypto.timingSafeEqual(a, b)
}

// ---------- account ----------
// '972500000001:12@s.whatsapp.net' -> '972500000001'. Same rule as wa_source.account_of.
export function accountOf (jid) {
  if (typeof jid !== 'string' || !jid.includes('@')) return null
  return jid.split('@')[0].split(':')[0].trim() || null
}
// Short, stable name for an account that does not put the phone number in a file name. Same as server.account_key.
export const accountKey = (acct) => crypto.createHash('sha256').update('wa-crm-account:' + acct).digest('hex').slice(0, 16)

const storeFiles = (file) => [file, file + '-wal', file + '-shm']

// The store of one account is never read or written while another account is linked. Set it aside as
// <dir>/accounts/<key>.db (an older one of the same account is kept with a time stamp), and put back the store of
// `nextKey` if it was set aside before. Nothing is deleted. The caller closes the store first.
export function swapStore (file, prevKey, nextKey) {
  const dir = path.join(path.dirname(file), 'accounts')
  fs.mkdirSync(dir, { recursive: true, mode: 0o700 })
  const aside = (key) => path.join(dir, `${key}.db`)
  if (fs.existsSync(file)) {
    let to = aside(prevKey || `unknown-${Date.now()}`)
    if (fs.existsSync(to)) to = aside(`${prevKey}.${new Date().toISOString().replace(/[:.]/g, '-')}`)
    storeFiles(file).forEach((f, i) => { if (fs.existsSync(f)) fs.renameSync(f, storeFiles(to)[i]) })
  }
  const back = nextKey && aside(nextKey)
  if (back && fs.existsSync(back)) {
    storeFiles(back).forEach((f, i) => { if (fs.existsSync(f)) fs.renameSync(f, storeFiles(file)[i]) })
    return 'restored'
  }
  return 'new'
}

// ---------- event log ----------
// data/linked/events.jsonl is a connection diagnostics log. It never holds message text, phone numbers or chat ids.
const EVENT_KEYS = new Set(['at', 'type', 'connection', 'code', 'msg', 'fromMe', 'count', 'result'])
export function eventLine (obj) {
  const out = {}
  for (const [k, v] of Object.entries(obj || {})) {
    if (!EVENT_KEYS.has(k) || v === undefined) continue
    out[k] = k === 'msg' ? String(v).replace(/\d{6,}/g, '…').slice(0, 200) : v
  }
  return JSON.stringify(out)
}
// Older bridges logged message text and chat ids: rewrite such a log once, keeping only the diagnostics.
export function scrubEventLog (file) {
  let raw
  try { raw = fs.readFileSync(file, 'utf8') } catch { return 0 }
  let changed = 0
  const lines = raw.split('\n').filter(Boolean).map((l) => {
    let o
    try { o = JSON.parse(l) } catch { changed++; return null }
    const clean = eventLine(o)
    if (clean !== JSON.stringify(o)) changed++
    return clean
  }).filter(Boolean)
  if (changed) {
    const tmp = `${file}.${process.pid}.tmp`
    fs.writeFileSync(tmp, lines.join('\n') + (lines.length ? '\n' : ''), { mode: 0o600 })
    fs.renameSync(tmp, file)
  }
  try { fs.chmodSync(file, 0o600) } catch {}
  return changed
}
