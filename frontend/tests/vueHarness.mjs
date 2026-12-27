import { readFileSync } from 'node:fs'
import { compileScript, parse } from 'vue/compiler-sfc'
import { createRenderer } from 'vue'
import ts from 'typescript'

// 在 Node 中编译真实组件，使用 Vue 自定义渲染器记录按钮和事件，无需额外浏览器依赖。
export async function loadPanel(name) {
  const filename = new URL(`../src/components/${name}.vue`, import.meta.url)
  const { descriptor } = parse(readFileSync(filename, 'utf8'), { filename: filename.pathname })
  const script = compileScript(descriptor, { id: 'card', inlineTemplate: true })
  const { outputText } = ts.transpileModule(script.content, {
    compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ESNext },
  })
  const source = outputText.replace(/from ["']vue["']/g, 'from "' + import.meta.resolve('vue') + '"')
    .replace(/from ["']\.\.\/api\/memory["']/g, 'from "' + new URL('../src/api/memory.ts', import.meta.url) + '"')
  return (await import('data:text/javascript;base64,' + Buffer.from(source).toString('base64'))).default
}


export function harness() {
  const elements = []
  const renderer = createRenderer({
    createElement(type) {
      const el = { type, showModal() {}, options: [], getRootNode: () => ({}), addEventListener(name, fn) { this[name] = fn } }
      elements.push(el)
      return el
    },
    createText: text => ({ text }), createComment: () => ({}),
    setElementText(el, text) { el.text = text },
    patchProp(el, key, _, value) { el[key] = value },
    insert(el, parent, anchor) {
      el.parent = parent
      const siblings = parent.children ??= []
      siblings.splice(anchor ? siblings.indexOf(anchor) : siblings.length, 0, el)
    },
    parentNode: el => el.parent,
    nextSibling(el) { return el.parent.children[el.parent.children.indexOf(el) + 1] },
    remove(el) { el.parent.children.splice(el.parent.children.indexOf(el), 1) },
  })
  return { elements, renderer }
}
