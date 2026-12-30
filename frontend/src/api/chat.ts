export type Coverage = {
  mode?: string
  server?: string
  tools?: number
  errors?: number
  succeeded_tools?: number
}

export type Activity =
  | { kind: 'skill', name: string }
  | { kind: 'history', tool: string, detail?: string }
  | { kind: 'calculate', detail?: string }
  | { kind: 'mcp_search', query: string }
  | { kind: 'mcp_describe', tool: string }
  | { kind: 'mcp', tool: string }

export type Conversation = { conversation_id: string }
type Tokens = { input: number, output: number, hit?: number | null, miss?: number | null }
export type Phase = 'main' | 'compression'
export type ModelRound = {
  turn: number, requested: string[], executed: string[], batches: string[], answer: boolean, finished: boolean
}
export type UsageReport = {
  rounds?: ModelRound[], phases?: Phase[], groups?: Partial<Record<Phase, {
    count: number, unknown: number, totals: Tokens | null
  }>>, compression_calls?: number, totals: Tokens | null, calls: (Tokens | null)[]
}
export type EmailSource = {
  account_name: string
  mailbox?: string | null
  mailbox_role?: string | null
  email_id: string
  subject: string
  sender: string
  date: string
}

export type EmailDetail = {
  account_name: string
  mailbox: string
  email_id: string
  subject: string
  sender: string
  to: string[]
  cc: string[]
  date: string
  body: string
  attachments: { id?: string | null, name: string, size?: number | null }[]
}

export type DraftRef = {
  account_name: string
  mailbox?: string | null
  email_id: string
  revision: string
  subject: string
  to: string[]
  cc: string[]
}

export type DraftDetail = {
  account_name: string
  mailbox: string
  email_id: string
  revision: string
  subject: string
  to: string[]
  cc: string[]
  bcc: string[]
  body: string
  attachments: { id?: string | null, name: string, size?: number | null }[]
}

export type Turn = {
  usage?: UsageReport, id: number, history_bytes: number, question: string, answer: string,
  sources?: EmailSource[], drafts?: DraftRef[]
}
export type ConversationRow = { conversation_id: string, title: string, updated_at: string }
export type ConversationPage = Conversation & {
  turns: Turn[], has_summary: boolean, has_more: boolean, history_budget: number
}
export type Follow = {
  conversation_id: string, expected_last_turn_id: number | null, request_id: string,
  compact?: boolean, ignore_memory?: boolean
}
export type McpStatus = {
  enabled: boolean
  server_name?: string
  command?: string
  progressive?: boolean
  allow_send?: boolean
  allow_delete?: boolean
  connected: boolean
  tools: string[]
}

type Frame =
  | { event: 'long_memory', count: number }
  | { event: 'memory', message: string, has_summary: boolean }
  | ({ event: 'usage' } & UsageReport)
  | ({ event: 'activity' } & Activity)
  | { event: 'start', run_id: string }
  | { event: 'progress', step: string, turn: number }
  | { event: 'delta', text: string }
  | ({ event: 'coverage' } & Coverage)
  | { event: 'done', text: string, requests: number, tools: number, draft_saved?: boolean, sources?: EmailSource[], drafts?: DraftRef[], turn_id?: number, history_budget?: number, history_bytes?: number }
  | { event: 'error', message: string, code: string }

const endpoint = '/api/assistant/chat'
export class ChatServiceError extends Error {}
const headers = { 'Content-Type': 'application/json', 'X-MailAgent': 'desktop' }

export function cancelChat(run_id: string) {
  void fetch(endpoint + '/cancel', { method: 'POST', headers, body: JSON.stringify({ run_id }),
    keepalive: true }).catch(() => {})
}

async function postJson<T>(url: string, body: unknown, fallbackError: string, signal?: AbortSignal): Promise<T> {
  const response = await fetch(url, {
    method: 'POST',
    signal,
    headers: { 'Content-Type': 'application/json', 'X-MailAgent': 'desktop' },
    body: JSON.stringify(body),
  })
  if (!response.ok) {
    let detail = fallbackError
    try {
      const data = await response.json()
      if (typeof data?.detail === 'string') detail = data.detail
    } catch {
      // ignore non-JSON
    }
    throw new ChatServiceError(detail)
  }
  return response.json()
}

export async function fetchEmailDetail(source: EmailSource, signal?: AbortSignal): Promise<EmailDetail> {
  return postJson<EmailDetail>('/api/assistant/mcp-email', {
    account_name: source.account_name,
    email_id: source.email_id,
    mailbox: source.mailbox ?? null,
    mailbox_role: source.mailbox_role ?? null,
  }, '读取邮件正文失败，请稍后重试', signal)
}

export async function previewDraft(draft: Pick<DraftRef, 'account_name' | 'email_id'>, signal?: AbortSignal): Promise<DraftDetail> {
  return postJson<DraftDetail>('/api/assistant/mcp-draft/preview', {
    account_name: draft.account_name,
    email_id: draft.email_id,
  }, '读取最新草稿失败，请稍后重试', signal)
}

export async function sendDraft(account_name: string, email_id: string, expected_revision: string): Promise<{ sent: boolean }> {
  return postJson<{ sent: boolean }>('/api/assistant/mcp-draft/send', {
    account_name,
    email_id,
    expected_revision,
  }, '发送草稿失败，请稍后重试')
}

export async function deleteEmail(account_name: string, email_id: string, mailbox: string): Promise<{ deleted: boolean }> {
  return postJson<{ deleted: boolean }>('/api/assistant/mcp-email/delete', {
    account_name,
    email_id,
    mailbox,
  }, '删除邮件失败，请稍后重试')
}

export async function uploadDraftAttachment(
  account_name: string,
  email_id: string,
  expected_revision: string,
  file: File,
  signal?: AbortSignal,
): Promise<DraftDetail> {
  const form = new FormData()
  form.append('account_name', account_name)
  form.append('email_id', email_id)
  form.append('expected_revision', expected_revision)
  form.append('file', file, file.name)
  const response = await fetch('/api/assistant/mcp-draft/attachments', {
    method: 'POST',
    headers: { 'X-MailAgent': 'desktop' },
    signal,
    body: form,
  })
  if (!response.ok) {
    let message = `上传附件失败（HTTP ${response.status}）`
    try {
      const payload = await response.json()
      if (typeof payload?.detail === 'string' && payload.detail) message = payload.detail
    } catch {}
    throw new ChatServiceError(message)
  }
  return response.json()
}

export async function removeDraftAttachment(
  account_name: string,
  email_id: string,
  expected_revision: string,
  attachment_id: string,
  signal?: AbortSignal,
): Promise<DraftDetail> {
  return postJson<DraftDetail>('/api/assistant/mcp-draft/attachments/remove', {
    account_name,
    email_id,
    expected_revision,
    attachment_id,
  }, '移除附件失败，请稍后重试', signal)
}

export async function getMcpStatus(signal?: AbortSignal): Promise<McpStatus> {
  const response = await fetch('/api/assistant/mcp-status', { headers, signal })
  if (!response.ok) throw new ChatServiceError('无法读取 MCP 状态')
  return response.json()
}

const conversations = '/api/assistant/conversations'

async function historyRequest<T>(path: string, signal: AbortSignal, method = 'GET'): Promise<T> {
  const response = await fetch(conversations + path, { headers, signal, method })
  if (response.status === 403) throw new ChatServiceError('模型配置或服务地址已变化，请检查 AI 模型设置。')
  if (response.status === 404) throw new ChatServiceError('会话不存在，请重新打开历史记录。')
  if (!response.ok) throw new ChatServiceError('操作未完成，请稍后重试。')
  return response.json()
}

export function listConversations(signal: AbortSignal) {
  return historyRequest<ConversationRow[]>('', signal)
}

export function loadConversation(id: string, signal: AbortSignal, before?: number) {
  return historyRequest<ConversationPage>('/' + id + (before ? '?before=' + before : ''), signal)
}

export function clearSummary(id: string, signal: AbortSignal) {
  return historyRequest('/' + id + '/summary', signal, 'DELETE')
}

export function deleteConversation(id: string, signal: AbortSignal) {
  return historyRequest('/' + id, signal, 'DELETE')
}

export async function createConversation(signal: AbortSignal): Promise<Conversation> {
  const response = await fetch(conversations, { method: 'POST', headers, signal })
  if (response.status === 403) throw new ChatServiceError('请先在 AI 模型设置中完成配置。')
  if (!response.ok) throw new ChatServiceError('未能新建会话，请确认已重启本机服务。')
  return response.json()
}

export async function ask(question: string, signal: AbortSignal,
                          receive: (f: Frame) => void, follow?: Follow) {
  const response = await fetch(endpoint, { method: 'POST', headers, signal,
    body: JSON.stringify({ question, follow }) })
  if (response.status === 409) throw new ChatServiceError('当前会话正在生成回答，请稍后再试。')
  if (response.status === 404 || response.status === 405)
    throw new ChatServiceError('本机服务未提供问答接口。请重启 start.py，再刷新页面。')
  if (response.status === 422)
    throw new ChatServiceError('请输入 1～4000 字的问题。')
  if (!response.ok)
    throw new ChatServiceError(`问答请求失败（HTTP ${response.status}），未自动重发。`)
  if (!response.body || !response.headers.get('content-type')?.includes('text/event-stream'))
    throw new ChatServiceError('问答服务响应格式异常。请重启 start.py，再刷新页面。')
  const reader = response.body.pipeThrough(new TextDecoderStream()).getReader()
  let rest = ''
  try {
    while (true) {
      const { value, done } = await reader.read()
      if (done) throw new Error('缺少结束事件')
      rest += value
      let boundary
      while ((boundary = rest.indexOf('\n\n')) !== -1) {
        const block = rest.slice(0, boundary)
        rest = rest.slice(boundary + 2)
        if (block.startsWith(':')) continue
        const [kind, payload] = block.split('\n')
        if (!kind.startsWith('event: ') || !payload?.startsWith('data: ')) throw new Error('无效事件')
        const frame: Frame = { ...JSON.parse(payload.slice(6)), event: kind.slice(7) }
        receive(frame)
        if (frame.event === 'done' || frame.event === 'error') return
      }
    }
  } finally {
    await reader.cancel().catch(() => {})
  }
}
