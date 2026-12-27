export type Source = { id: number, email_account_id: number, subject: string, sender: string, read?: boolean }
export type Coverage = {
  excluded: number, listed: number, read: number, errors: number, unavailable: number,
  analysis_calls?: {
    turn: number, call: number, kind?: 'page' | 'analysis', status: string, requests: number,
    group?: number, candidates?: number, remaining?: number,
    arguments: { search_refs?: string[], criteria?: string, cursor?: string }
  }[]
  batch_peak?: number
  skipped_tools?: number
  analyses?: { route?: 'direct' | 'batch', candidates: number, unfinished: number, requests: number, matches: number, uncertain: number,
    body: { success: number, excluded: number } }[]
  searches: { total: number, shown: number, missing: number, inactive: number, unsynced: number }[]
}

type Filters = { q?: string, sender?: string, days?: number, start?: string, end?: string }
export type Activity =
  | { kind: 'direct', count: number, planned: number }
  | { kind: 'skill', name: string }
  | { kind: 'batch', phase: 'body', batch: number, count: number, planned: number, success: number, error: string | null }
  | ({ kind: 'search', filters: Filters, page: number, returned: number } & Coverage['searches'][number])
  | { kind: 'read', subject: string, has_text: boolean }

export type Conversation = { conversation_id: string, account_ids: number[] }
type Tokens = { input: number, output: number, hit?: number | null, miss?: number | null }
export type Phase = 'main' | 'body' | 'compression'
export type ModelRound = {
  turn: number, requested: string[], executed: string[], batches: string[], answer: boolean, finished: boolean
}
export type UsageReport = { rounds?: ModelRound[], phases?: Phase[], groups?: Partial<Record<Phase, {
  count: number, unknown: number, totals: Tokens | null
}>>, compression_calls?: number, totals: Tokens | null, calls: (Tokens | null)[] }
export type DraftLink = { ordinal: number, draft_id: string }
export type Turn = { drafts?: DraftLink[], draft_id?: string, parts?: (string | number)[], usage?: UsageReport, id: number, history_bytes: number, question: string, answer: string, cards: (Source | null)[] }
export type ConversationRow = { conversation_id: string, title: string, updated_at: string }
export type ConversationPage = Conversation & { turns: Turn[], has_summary: boolean, has_more: boolean, history_budget: number }
export type Follow = {
  conversation_id: string, expected_last_turn_id: number | null, request_id: string,
  compact?: boolean, ignore_memory?: boolean, card?: { turn_id: number, ordinal: number }
}

export type Writing = {
  mode: 'new' | 'reply' | 'edit', request_id: string, account_id: number,
  editor_preview?: boolean, prior_requests?: string[],
  original_email_id?: number, draft_id?: string, expected_version?: number
}

type Frame =
  | { event: 'draft_saved', ordinal?: number, total?: number, draft_id: string, version: number }
  | { event: 'long_memory', count: number }
  | { event: 'memory', message: string, has_summary: boolean }
  | ({ event: 'usage' } & UsageReport)
  | ({ event: 'activity' } & Activity)
  | { event: 'start', run_id: string }
  | { event: 'progress', step: string, turn: number, batch?: number, count?: number, planned?: number, sent?: number }
  | { event: 'delta', text: string }
  | { event: 'citation' }
  | ({ event: 'coverage' } & Coverage)
  | { event: 'sources', items: Source[] }
  | { event: 'done', drafts?: DraftLink[], draft_id?: string, draft_proposal?: { version: number, subject: string, body: string }, parts?: (string | number)[], text: string, requests: number, tools: number, turn_id?: number, history_budget?: number, history_bytes?: number, cards?: (Source | null)[] }
  | { event: 'error', message: string, code: string }

const endpoint = '/api/assistant/chat'
export class ChatServiceError extends Error {}
const headers = { 'Content-Type': 'application/json', 'X-MailAgent': 'desktop' }

export function cancelChat(run_id: string) {
  void fetch(endpoint + '/cancel', { method: 'POST', headers, body: JSON.stringify({ run_id }),
    keepalive: true }).catch(() => {}) // 断开原始流也会触发服务端清理
}

const conversations = '/api/assistant/conversations'

async function historyRequest<T>(path: string, signal: AbortSignal, method = 'GET'): Promise<T> {
  const response = await fetch(conversations + path, { headers, signal, method })
  if (response.status === 403) throw new ChatServiceError('邮箱授权或模型服务地址已变化，请检查 AI 模型设置。')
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

export async function createConversation(account_ids: number[], signal: AbortSignal): Promise<Conversation> {
  const response = await fetch(conversations, { method: 'POST', headers, signal,
    body: JSON.stringify({ account_ids }) })
  if (response.status === 403) throw new ChatServiceError('请先在 AI 模型设置中授权邮箱。')
  if (!response.ok) throw new ChatServiceError('未能新建会话，请确认已重启本机服务。')
  return response.json()
}

export async function ask(question: string, account_ids: number[], signal: AbortSignal,
                          receive: (f: Frame) => void, follow?: Follow,
                          context: { selected_mail?: number, selected_draft?: string, writing?: Writing } = {}) {
  const response = await fetch(endpoint, { method: 'POST', headers, signal,
    body: JSON.stringify({ question, account_ids, follow, ...context }) })
  if (response.status === 409) throw new ChatServiceError('当前会话正在生成回答，请稍后再试。')
  if (response.status === 404 || response.status === 405)
    throw new ChatServiceError('本机服务未提供问答接口。请重启 start.py，再刷新页面。')
  if (response.status === 422)
    throw new ChatServiceError('请选择邮箱并输入 1～4000 字的问题。')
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
