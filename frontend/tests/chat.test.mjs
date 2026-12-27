import test from 'node:test'
import assert from 'node:assert/strict'
import { ask } from '../src/api/chat.ts'

test('自然语言完整提交，点选只携带参考信息，逐份接收草稿', async t => {
  const requests = []
  t.mock.method(globalThis, 'fetch', async (_, init) => {
    requests.push(JSON.parse(init.body))
    return new Response('event: draft_saved\ndata: {"ordinal":1,"draft_id":"a"}\n\nevent: draft_saved\ndata: {"ordinal":2,"draft_id":"b"}\n\nevent: done\ndata: {"text":"完成"}\n\n',
      { headers: { 'Content-Type': 'text/event-stream' } })
  })
  const frames = []
  for (const question of ['查最近三封面试邮件，并分别起草回复', '帮我改上面三封邮件']) {
    await ask(question, [1], new AbortController().signal, frame => frames.push(frame), undefined, { selected_mail: 5 })
    assert.deepEqual(requests.at(-1), { question, account_ids: [1], selected_mail: 5 })
  }
  assert.deepEqual(frames.slice(0, 3).map(f => f.event), ['draft_saved', 'draft_saved', 'done'])
})
