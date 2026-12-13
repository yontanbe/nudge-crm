// node --test bridge/test   (Node 22.13+). Synthetic events only, temp database files.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { DatabaseSync } from 'node:sqlite'
import { openStore } from '../store.mjs'

const P = '972500000111@s.whatsapp.net'
const L = '1234567890@lid'
const G = '120363000000001@g.us'

function tmpDb () {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'nudge-store-'))
  return { dir, file: path.join(dir, 'store.db'), done: () => fs.rmSync(dir, { recursive: true, force: true }) }
}
const text = (jid, id, body, extra = {}) => ({ key: { remoteJid: jid, id, fromMe: false }, messageTimestamp: 1700000000, message: { conversation: body }, ...extra })
const revoke = (jid, id) => ({ key: { remoteJid: jid, id: 'rv-' + id, fromMe: false }, messageTimestamp: 1700000100,
  message: { protocolMessage: { type: 0, key: { id } } } })
const row = (file, id) => { const d = new DatabaseSync(file); try { return d.prepare('SELECT chat_id, media, text FROM messages WHERE msg_id = ?').get(id) } finally { d.close() } }
const count = (file, sql) => { const d = new DatabaseSync(file); try { return d.prepare(sql).get().n } finally { d.close() } }

test('baseline: stores text and media types, ignores reactions, delete-after still works', () => {
  const t = tmpDb(); const st = openStore(t.file)
  try {
    assert.equal(st.messages([text(P, 'a1', 'hello'), { key: { remoteJid: P, id: 'a2' }, messageTimestamp: 1700000001, message: { imageMessage: { caption: 'pic' } } },
      { key: { remoteJid: P, id: 'a3' }, message: { reactionMessage: { text: 'x' } } }], 'notify'), 2)
    assert.deepEqual({ ...row(t.file, 'a1') }, { chat_id: row(t.file, 'a1').chat_id, media: null, text: 'hello' })
    assert.equal(row(t.file, 'a2').media, 'image')
    assert.equal(row(t.file, 'a3'), undefined)
    assert.equal(st.stats().messages, 2)
    st.messages([revoke(P, 'a1')], 'notify') // delete AFTER the original
    assert.equal(row(t.file, 'a1').media, 'deleted'); assert.equal(row(t.file, 'a1').text, null)
    assert.equal(count(t.file, 'SELECT COUNT(*) n FROM deleted_msgs'), 0, 'no tombstone needed when the row existed')
    // transient messages are never stored
    assert.equal(st.messages([text(P, 'e1', 'secret', { ephemeralDuration: 60 })], 'notify'), 0)
  } finally { st.close(); t.done() }
})

test('delete before original: live upsert path stays deleted', () => {
  const t = tmpDb(); const st = openStore(t.file)
  try {
    st.messages([revoke(P, 'x1')], 'notify')
    assert.equal(count(t.file, 'SELECT COUNT(*) n FROM deleted_msgs'), 1)
    st.messages([text(P, 'x1', 'should not come back')], 'append')
    assert.equal(row(t.file, 'x1').media, 'deleted'); assert.equal(row(t.file, 'x1').text, null)
    st.messages([text(P, 'x2', 'unrelated')], 'notify')
    assert.equal(row(t.file, 'x2').text, 'unrelated')
  } finally { st.close(); t.done() }
})

test('delete before original: history path stays deleted (also in a group, and across reopen)', () => {
  const t = tmpDb(); let st = openStore(t.file)
  try {
    st.messages([revoke(P, 'h1'), revoke(G, 'g1')], 'notify')
    st.close(); st = openStore(t.file) // tombstones are persisted
    const inG = { key: { remoteJid: G, id: 'g1', fromMe: false, participant: P }, messageTimestamp: 1700000000, message: { conversation: 'group secret' } }
    assert.equal(st.history({ messages: [text(P, 'h1', 'old text'), inG, text(P, 'h2', 'keep me')] }), 3)
    assert.equal(row(t.file, 'h1').media, 'deleted'); assert.equal(row(t.file, 'h1').text, null)
    assert.equal(row(t.file, 'g1').media, 'deleted'); assert.equal(row(t.file, 'g1').text, null)
    assert.equal(row(t.file, 'h2').text, 'keep me')
  } finally { st.close(); t.done() }
})

test('delete before original via messages.update (stub type 1), even before the chat is known', () => {
  const t = tmpDb(); const st = openStore(t.file)
  try {
    st.updates([{ key: { remoteJid: P, id: 'u1' }, update: { message: null, messageStubType: 1 } }])
    st.history({ messages: [text(P, 'u1', 'late original')] })
    assert.equal(row(t.file, 'u1').media, 'deleted'); assert.equal(row(t.file, 'u1').text, null)
    // and after the original exists
    st.messages([text(P, 'u2', 'present')], 'notify')
    st.updates([{ key: { remoteJid: P, id: 'u2' }, update: { message: null, messageStubType: 1 } }])
    assert.equal(row(t.file, 'u2').media, 'deleted')
  } finally { st.close(); t.done() }
})

test('an edit never brings back a deleted message', () => {
  const t = tmpDb(); const st = openStore(t.file)
  try {
    st.messages([text(P, 'e1', 'v1')], 'notify')
    st.messages([revoke(P, 'e1')], 'notify')
    st.updates([{ key: { remoteJid: P, id: 'e1' }, update: { message: { editedMessage: { message: { conversation: 'v2' } } } } }])
    assert.equal(row(t.file, 'e1').text, null)
    st.messages([text(P, 'e2', 'v1')], 'notify')
    st.updates([{ key: { remoteJid: P, id: 'e2' }, update: { message: { editedMessage: { message: { conversation: 'v2' } } } } }])
    assert.equal(row(t.file, 'e2').text, 'v2') // normal edits unchanged
  } finally { st.close(); t.done() }
})

test('tombstones follow a lid / phone chat merge', () => {
  const t = tmpDb(); const st = openStore(t.file)
  try {
    st.messages([text(P, 'p0', 'phone chat first')], 'notify') // phone chat gets the lower id
    st.messages([revoke(L, 'm1')], 'notify') // delete seen under the @lid address: separate chat row + tombstone
    assert.equal(count(t.file, 'SELECT COUNT(*) n FROM chats'), 2)
    st.mappings([{ lid: L, pn: P }]) // now known to be the same person: chats merge
    assert.equal(count(t.file, 'SELECT COUNT(*) n FROM chats'), 1)
    st.messages([text(P, 'm1', 'late original under the phone address')], 'append')
    assert.equal(row(t.file, 'm1').media, 'deleted'); assert.equal(row(t.file, 'm1').text, null)
    assert.equal(count(t.file, 'SELECT COUNT(*) n FROM deleted_msgs WHERE chat_id NOT IN (SELECT id FROM chats)'), 0)
  } finally { st.close(); t.done() }
})

test('tombstones are pruned by age and by count when the store opens', () => {
  const t = tmpDb(); openStore(t.file).close()
  const d = new DatabaseSync(t.file)
  const nowS = Math.floor(Date.now() / 1000)
  d.exec('BEGIN')
  const ins = d.prepare('INSERT INTO deleted_msgs(chat_id, msg_id, at) VALUES (?, ?, ?)')
  ins.run(1, 'old', nowS - 200 * 86400)
  for (let i = 0; i < 50_010; i++) ins.run(1, 'n' + i, nowS - 10 - (i % 1000))
  d.exec('COMMIT'); d.close()
  const st = openStore(t.file)
  try {
    assert.equal(count(t.file, 'SELECT COUNT(*) n FROM deleted_msgs'), 50_000)
    assert.equal(count(t.file, "SELECT COUNT(*) n FROM deleted_msgs WHERE msg_id = 'old'"), 0)
  } finally { st.close(); t.done() }
})

test('a BEGIN that fails (database write-locked) leaves no half-open state; later writes are atomic again', () => {
  const t = tmpDb(); const st = openStore(t.file, { busyTimeout: 20 })
  const other = new DatabaseSync(t.file)
  try {
    other.exec('BEGIN IMMEDIATE') // second connection holds the write lock
    assert.throws(() => st.messages([text(P, 'b1', 'blocked')], 'notify'), /locked|busy/i)
    assert.throws(() => st.history({ messages: [text(P, 'b2', 'blocked')] }), /locked|busy/i)
    other.exec('ROLLBACK')
    assert.equal(count(t.file, 'SELECT COUNT(*) n FROM messages'), 0)
    // depth must be back to 0: a failure in the middle of a batch rolls the whole batch back
    const bomb = { get key () { throw new Error('boom') } }
    assert.throws(() => st.messages([text(P, 'b3', 'first'), bomb], 'notify'), /boom/)
    assert.equal(count(t.file, 'SELECT COUNT(*) n FROM messages'), 0, 'partial batch must not be committed')
    assert.equal(st.messages([text(P, 'b4', 'works again')], 'notify'), 1)
    assert.equal(row(t.file, 'b4').text, 'works again')
  } finally { try { other.close() } catch {} st.close(); t.done() }
})

test('after a rollback, cached chat ids of the rolled-back transaction are not reused', () => {
  const t = tmpDb(); const st = openStore(t.file)
  try {
    const bomb = { get key () { throw new Error('boom') } }
    assert.throws(() => st.messages([text('972500000999@s.whatsapp.net', 'c1', 'in rolled back tx'), bomb], 'notify'), /boom/)
    assert.equal(count(t.file, 'SELECT COUNT(*) n FROM chats'), 0)
    st.messages([text('972500000999@s.whatsapp.net', 'c2', 'after')], 'notify')
    assert.equal(count(t.file, 'SELECT COUNT(*) n FROM messages m JOIN chats c ON c.id = m.chat_id'), 1, 'no orphan messages')
  } finally { st.close(); t.done() }
})

test('a failing ROLLBACK does not mask the original error', () => {
  const t = tmpDb(); const st = openStore(t.file)
  try {
    const bomb = { get key () { st.close(); throw new Error('original') } } // closing the database makes ROLLBACK fail too
    assert.throws(() => st.messages([bomb], 'notify'), /original/)
  } finally { st.close(); t.done() }
})

test('schema stays readable the way wa_source.py reads it', () => {
  const t = tmpDb(); const st = openStore(t.file)
  try {
    const d = new DatabaseSync(t.file)
    const cols = (tb) => d.prepare(`PRAGMA table_info(${tb})`).all().map((r) => r.name)
    assert.deepEqual(cols('messages'), ['pk', 'chat_id', 'msg_id', 'from_me', 'sender', 'ts', 'media', 'text', 'duration', 'source'])
    assert.deepEqual(cols('chats'), ['id', 'jid', 'alt_jid', 'kind', 'name', 'unread', 'archived', 'pinned', 'removed', 'updated_at'])
    for (const tb of ['contacts', 'members', 'meta', 'lid_map']) assert.ok(cols(tb).length)
    assert.equal(d.prepare('PRAGMA journal_mode').get().journal_mode, 'wal')
    d.close()
  } finally { st.close(); t.done() }
})
