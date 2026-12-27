import { test } from 'node:test'
import assert from 'node:assert/strict'
import { DraftAutosave, DraftCollision } from '../src/api/drafts.ts'

const input = body => ({ account_id: null, content: { to_addresses: [], cc: [], subject: '', body } })
const success = version => Response.json({ id: 'abc', version })

test('输入暂停 600 毫秒后只存最后一份', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const fetch = t.mock.method(globalThis, 'fetch', async () => success(1))
  const editor = new DraftAutosave(null)
  editor.edit(input('1'))
  t.mock.timers.tick(500)
  editor.edit(input('12'))
  t.mock.timers.tick(599)
  assert.equal(fetch.mock.callCount(), 0)
  t.mock.timers.tick(1)
  assert.equal(fetch.mock.callCount(), 1)
  await editor.flush()
  assert.equal(JSON.parse(fetch.mock.calls[0].arguments[1].body).content.body, '12')
  assert.equal(editor.state, 'saved')
})

test('保存未完成时继续输入并多次强制提交，只串行发送最新快照', async t => {
  const first = Promise.withResolvers()
  const fetch = t.mock.method(globalThis, 'fetch', async (_, opts) =>
    opts.method === 'POST' ? first.promise : success(2))
  const editor = new DraftAutosave(8)
  editor.edit(input('A'))
  const a = editor.flush()
  editor.edit(input('B'))
  editor.edit(input('C'))
  const b = editor.flush()
  assert.equal(fetch.mock.callCount(), 1)
  first.resolve(success(1))
  const results = await Promise.all([a, b])
  assert.deepEqual(results.map(r => r.version), [2, 2])
  assert.equal(fetch.mock.callCount(), 2)
  const [url, opts] = fetch.mock.calls[1].arguments
  assert.equal(url, '/api/drafts/abc')
  assert.equal(opts.method, 'PUT')
  assert.deepEqual(JSON.parse(opts.body), { ...input('C'), expected_version: 1 })
})

test('断线后保留编辑和创建标识，遇到冲突停止自动重试', async t => {
  const fetch = t.mock.method(globalThis, 'fetch', async () => {
    throw new Error('offline')
  })
  const editor = new DraftAutosave(null)
  editor.edit(input('A'))
  await assert.rejects(editor.flush(), /offline/)
  assert.equal(editor.state, 'failed')
  fetch.mock.mockImplementation(async () => Response.json(
    { detail: { message: '版本冲突', current: { version: 3 } } }, { status: 409 }))
  await assert.rejects(editor.flush(), DraftCollision)
  assert.equal(fetch.mock.calls[0].arguments[1].body, fetch.mock.calls[1].arguments[1].body)
  assert.equal(editor.error.current.version, 3)
  editor.edit(input('B'))
  await assert.rejects(editor.flush(), DraftCollision)
  assert.equal(fetch.mock.callCount(), 2)
})


test('首份 AI 结果不会覆盖还未触发保存的手动输入', async t => {
  const fetch = t.mock.method(globalThis, 'fetch', async () => success(1))
  const editor = new DraftAutosave(null)
  const startedAt = editor.revision
  editor.edit(input('手动编辑'))
  await assert.rejects(editor.applyGenerated(input('AI 结果'), startedAt), DraftCollision)
  assert.equal(fetch.mock.callCount(), 0)
  await editor.flush()
  assert.equal(JSON.parse(fetch.mock.calls[0].arguments[1].body).content.body, '手动编辑')
})

test('没有本地修改时，完整生成的草稿立即提交', async t => {
  const fetch = t.mock.method(globalThis, 'fetch', async () => success(1))
  const editor = new DraftAutosave(null)
  const result = await editor.applyGenerated(input('完整稿'), editor.revision)
  assert.equal(fetch.mock.callCount(), 1)
  assert.equal(result.version, 1)
  assert.equal(editor.state, 'saved')
})

test('仅 AI 改稿标记快照，撤销传入当前版本，冲突时保留手改', async t => {
  const { undoDraft } = await import('../src/api/drafts.ts')
  const fetch = t.mock.method(globalThis, 'fetch', async () => success(2))
  const editor = new DraftAutosave(null, { id: 'abc', version: 1 })
  await editor.applyGenerated(input('改稿'), editor.revision)
  editor.edit(input('手改'))
  await editor.flush()
  assert.equal(JSON.parse(fetch.mock.calls[0].arguments[1].body).ai_edit, true)
  assert.equal(JSON.parse(fetch.mock.calls[1].arguments[1].body).ai_edit, undefined)
  fetch.mock.mockImplementation(async () => new Response(null, { status: 409 }))
  await assert.rejects(undoDraft({ id: 'abc', version: 2 }), DraftCollision)
  assert.equal(fetch.mock.calls[2].arguments[0], '/api/drafts/abc/undo?expected_version=2')
})
