import test from 'node:test'
import assert from 'node:assert/strict'
import { setImmediate } from 'node:timers/promises'
import { loadPanel, harness } from './vueHarness.mjs'

test('整理审核默认不选，编辑和确认只传所选项', async t => {
  const panel = await loadPanel('DreamPanel')
  const { elements, renderer } = harness()
  const item = { op: 'add', reason: '新增', originals: [], sources: [],
    draft: { title: '城市', category: 'preference', content: '南京' } }
  const requests = []
  globalThis.window = globalThis
  t.after(() => { delete globalThis.window })
  t.mock.method(globalThis, 'fetch', async (url, init) => {
    if (init.body) requests.push([url, JSON.parse(init.body)])
    return Response.json(url.endsWith('preview') ? { before: 0, after: 300, limit: 16384 }
      : url.endsWith('decision') ? { status: 'done' } : { status: 'review', id: 'r', items: [item, item] })
  })
  const app = renderer.createApp(panel, { disabled: false })
  app.mount({})
  await setImmediate()
  const check = elements.find(el => el.type === 'checkbox')
  const button = elements.find(el => el.text?.includes('确认选中项'))
  assert.ok(button.disabled)
  check.checked = true
  check.change()
  const textarea = elements.find(el => el.type === 'textarea')
  textarea.value = '苏州'
  textarea['onUpdate:modelValue']('苏州')
  await new Promise(resolve => setTimeout(resolve, 350))
  assert.equal(button.disabled, false)
  await button.onClick()
  assert.deepEqual(requests.at(-1), ['/api/memories/dreaming/r/decision', {
    action: 'confirm', selected: [{ index: 0, draft: { ...item.draft, content: '苏州' } }],
  }])
  app.unmount()
})
