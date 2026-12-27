export interface Account {
  id: number
  email: string
}

export interface Message {
  id: number
  email_account_id: number
  account_email: string
  attachment_count: number
  snippet?: string | null
  sender: string | null
  subject: string | null
  received_at: string
}

export interface EmailDetail extends Message {
  recipients: string[]
  body_text: string | null
  body_status: 'ready' | 'empty' | 'pending' | 'failed'
  body_error: 'too_large' | 'missing' | 'parse_error' | null
}

export interface EmailPage {
  total: number
  page: number
  page_size: number
  items: Message[]
  search_id?: string
  coverage?: { account_id: number, email: string, status: string, checked: number, missing: number }[]
}

async function get<T>(url: string, signal: AbortSignal): Promise<T> {
  const response = await fetch(url, { signal })
  if (!response.ok) throw new Error(String(response.status))
  return response.json()
}

export function getEmail(id: number, signal: AbortSignal) {
  return get<EmailDetail>('/api/emails/' + id, signal)
}

export async function accounts(signal: AbortSignal) {
  const response = await fetch('/api/email-accounts', { signal })
  if (!response.ok) throw new Error(String(response.status))
  return {
    list: await response.json() as Account[],
    canBind: response.headers.get('X-MailAgent-Mode') === 'local',
    cloudDemo: response.headers.get('X-MailAgent-Mode') === 'practice-deepseek',
    practice: response.headers.get('X-MailAgent-Mode') === 'practice',
  }
}

export async function bindQQ(email: string, authCode: string, signal: AbortSignal): Promise<Account> {
  const response = await fetch('/api/email-accounts/qq', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'X-MailAgent': 'desktop' },
    body: JSON.stringify({ email, auth_code: authCode }),
    signal,
  })
  if (!response.ok) throw new Error(String(response.status))
  return response.json()
}

interface SyncCounts {
  saved: number
  failed: number
}

export function syncProgress(id: number, signal: AbortSignal) {
  return get<(SyncCounts & { body_total: number | null }) | null>(
    '/api/email-accounts/' + id + '/sync-progress', signal,
  )
}

export class SyncBusy extends Error {}

export async function syncInbox(id: number, full = false): Promise<SyncCounts & {
  total: number, added: number, mode: 'full' | 'incremental', elapsed_ms: number
}> {
  const response = await fetch('/api/email-accounts/' + id + '/sync' + (full ? '?full=true' : ''), {
    method: 'POST', headers: { 'X-MailAgent': 'desktop' },
  })
  if (response.headers.get("X-Sync-Busy") === "1") throw new SyncBusy()
  if (!response.ok) {
    const failure = await response.json().catch(() => null)
    throw new Error(typeof failure?.detail === 'string' ? failure.detail : '同步请求失败')
  }
  return response.json()
}

export type MailQuery = { q: string, sender: string, start: string, end: string }
export const emptyQuery: MailQuery = { q: '', sender: '', start: '', end: '' }

function boundary(day: string, next = false) {
  const date = new Date(day + 'T00:00:00')
  // 直接构造下一天的本地午夜，不假设每天都恰好有 24 小时。
  if (next) date.setDate(date.getDate() + 1)
  return date.toISOString()
}

export async function emails(page: number, account: number | null, signal: AbortSignal,
                             filters = emptyQuery, searchId?: string) {
  const params = new URLSearchParams({ page: String(page), page_size: '20' })
  if (searchId && filters.q) {
    const response = await fetch('/api/emails?' + params + '&search_id=' + encodeURIComponent(searchId), { signal })
    if (response.ok) return await response.json() as EmailPage
    // 服务重启、超时或旧版本失效后，使用页面保留的条件重建结果。
    if (response.status !== 410) throw new Error(String(response.status))
  }
  if (filters.q) params.set('q', filters.q)
  if (filters.sender) params.set('sender', filters.sender)
  if (filters.start) params.set('start', boundary(filters.start))
  if (filters.end) params.set('end', boundary(filters.end, true))
  if (account !== null) params.set('account_id', String(account))
  return get<EmailPage>('/api/emails?' + params, signal)
}

export async function removeMailbox(id: number, deleteFiles: boolean): Promise<{ cleanup_failed: number }> {
  const response = await fetch('/api/email-accounts/' + id + (deleteFiles ? '?delete_files=true' : ''), {
    method: 'DELETE', headers: { 'X-MailAgent': 'desktop' },
  })
  if (!response.ok) {
    const failure = await response.json().catch(() => null)
    throw new Error(typeof failure?.detail === 'string' ? failure.detail : '请刷新账户列表确认移除结果')
  }
  return response.json()
}
