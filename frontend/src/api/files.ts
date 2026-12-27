import { reactive } from 'vue'

export interface Attachment {
  id: number
  email_id: number
  filename: string
  content_type: string
  size_bytes: number
  sender: string | null
  subject: string | null
  account_email: string
  received_at: string
  local: boolean
  auto: boolean
}

export const jobs = reactive<Record<number, { busy: boolean, note: string, error: boolean }>>({})
const records = new Map<number, Attachment>()

export async function files(signal: AbortSignal, page = 1, q = '', emailId?: number) {
  const params = new URLSearchParams({ page: String(page), q })
  if (emailId) params.set('email_id', String(emailId))
  const response = await fetch('/api/attachments?' + params, { signal })
  if (!response.ok) throw new Error()
  const data: { total: number, items: Attachment[] } = await response.json()
  data.items = data.items.map(item => {
    let record = records.get(item.id)
    if (!record) {
      record = reactive(item)
      records.set(item.id, record)
    } else if (!jobs[item.id]?.busy) Object.assign(record, item)
    return record
  })
  return data
}

export function size(bytes: number) {
  if (bytes < 1024) return bytes + ' B'
  if (bytes < 1048576) return (bytes / 1024).toFixed(1) + ' KB'
  return (bytes / 1048576).toFixed(1) + ' MB'
}

export async function operate(file: Attachment, action: 'open' | 'download' | 'folder') {
  if (jobs[file.id]?.busy) return
  jobs[file.id] = { busy: true, note: file.local ? '处理中…' : '正在下载…', error: false }
  const job = jobs[file.id]!
  try {
    const response = await fetch('/api/attachments/' + file.id + '/' + action, {
      method: 'POST', headers: { 'X-MailAgent': 'desktop' },
    })
    const result = await response.json()
    if (!response.ok) {
      if (response.status === 404) file.local = false
      throw new Error(result.detail || '操作失败')
    }
    file.local = true
    job.note = result.opened ? '已请求系统打开' : action === 'folder' ? '' :
      (action === 'open' ? '未自动打开，已保存到 ' : '已保存到 ') + result.relative_path
  } catch (e) {
    job.error = true
    job.note = e instanceof Error && !(e instanceof TypeError) ? e.message : '连接失败，请重试'
  } finally {
    job.busy = false
  }
}
