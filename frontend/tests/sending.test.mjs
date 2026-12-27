import test from 'node:test'
import assert from 'node:assert/strict'
import { setImmediate } from 'node:timers/promises'
import { loadPanel, harness } from './vueHarness.mjs'

async function openReview(t, lost = false) {
  const panel = await loadPanel('SendConfirmDialog')
  const { elements, renderer } = harness()
  const requests = []
  const review = { version: 2, sender: 'a@example.test',
    content: { to_addresses: ['b@example.test'], cc: [], subject: '模拟', body: '仅用于测试' } }
  t.mock.method(globalThis, 'fetch', async (url, init) => {
    requests.push([url, init ? JSON.parse(init.body) : null])
    if (url.endsWith('/send-preview')) return Response.json({ token: 'token', idempotency_key: 'key', review })
    if (lost && init) throw new TypeError('disconnected')
    return Response.json({ status: 'accepted' })
  })
  const app = renderer.createApp(panel, { draft: { id: 'd', email_account_id: 1, version: 2 } })
  app.mount({})
  t.after(() => app.unmount())
  await setImmediate()
  assert.deepEqual(requests, [['/api/drafts/d/send-preview', { account_id: 1, expected_version: 2 }]])
  return { requests, button: text => elements.find(el => el.type === 'button' && el.text === text) }
}

test('打开核对页只预览，连续点击仅发一次且不传内容', async t => {
  const { requests, button } = await openReview(t)
  const confirm = button('确认发送')
  await Promise.all([confirm.onClick(), confirm.onClick()])
  assert.deepEqual(requests.slice(1), [['/api/drafts/d/send', {
    token: 'token', idempotency_key: 'key', checked_unknown: false,
  }]])
  assert.ok(button('完成'))
})

test('响应中断只查询已知请求，禁止自动重发', async t => {
  const { requests, button } = await openReview(t, true)
  await button('确认发送').onClick()
  assert.deepEqual(requests.map(([url]) => url), [
    '/api/drafts/d/send-preview', '/api/drafts/d/send', '/api/send-attempts/key',
  ])
  assert.ok(button('完成'))
})
