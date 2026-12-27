import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { setImmediate } from 'node:timers/promises'
import { compileScript, parse } from 'vue/compiler-sfc'
import { createRenderer } from 'vue'
import ts from 'typescript'

// 在 Node 中编译真实卡片，使用 Vue 自定义渲染器记录按钮和事件，无需额外浏览器依赖。
async function loadCard() {
  const filename = new URL('../src/components/ChatDraftCard.vue', import.meta.url)
  const { descriptor } = parse(readFileSync(filename, 'utf8'), { filename: filename.pathname })
  const script = compileScript(descriptor, { id: 'card', inlineTemplate: true })
  const { outputText } = ts.transpileModule(script.content, {
    compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ESNext },
  })
  const source = outputText.replace(/from ["']vue["']/g, 'from "' + import.meta.resolve('vue') + '"')
    .replace(/from ["']\.\.\/api\/drafts["']/g, 'from "' + new URL('../src/api/drafts.ts', import.meta.url) + '"')
    .replace(/import SendConfirmDialog from [^\n]+/, 'const SendConfirmDialog = {}')
  return (await import('data:text/javascript;base64,' + Buffer.from(source).toString('base64'))).default
}

test('草稿卡片打开、改稿、撤销一次并按新版本删除', async t => {
  const card = await loadCard()
  const elements = new Set()
  const renderer = createRenderer({
    createElement(type) { const el = { type }; elements.add(el); return el },
    createText: text => ({ text }), createComment: () => ({}),
    setElementText(el, text) { el.text = text },
    patchProp(el, key, _, value) { el[key] = value },
    insert(el, parent) { el.parent = parent }, parentNode: el => el.parent,
    nextSibling: () => null, remove(el) { elements.delete(el) },
  })
  const item = { id: 'abc', version: 2, can_undo: true, content: { subject: '面试', body: '短稿' } }
  const paths = []
  t.mock.method(globalThis, 'fetch', async (url, init) => {
    paths.push([init.method ?? 'GET', url])
    if (init.method === 'POST') return Response.json({ ...item, version: 3, can_undo: false })
    return Response.json(item)
  })
  globalThis.confirm = () => true
  t.after(() => { delete globalThis.confirm })
  const events = []
  const app = renderer.createApp(card, {
    link: { ordinal: 2, draft_id: 'abc' }, revision: 0, disabled: false,
    onOpen: id => events.push(['open', id]), onModify: id => events.push(['modify', id]),
    onChanged: (...args) => events.push(args),
  })
  app.mount({})
  t.after(() => app.unmount())
  await setImmediate()
  const button = label => [...elements].find(el => el.type === 'button' && el.text === label)
  button('打开编辑').onClick()
  button('继续改稿').onClick()
  await button('撤销上次 AI 修改').onClick()
  await setImmediate()
  assert.equal(button('撤销上次 AI 修改'), undefined)
  await button('删除').onClick()
  assert.deepEqual(events, [['open', 'abc'], ['modify', 'abc'], ['abc', false], ['abc', true]])
  assert.deepEqual(paths, [['GET', '/api/drafts/abc'], ['POST', '/api/drafts/abc/undo?expected_version=2'],
    ['DELETE', '/api/drafts/abc?expected_version=3']])
})
