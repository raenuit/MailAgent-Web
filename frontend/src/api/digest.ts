export type DigestState = {
  enabled: boolean
  time_hhmm: string
  catch_up: boolean
  prompt: string
  default_prompt: string
  last_run_date: string | null
  last_run_at: string | null
  last_status: 'running' | 'ok' | 'error' | null
  last_error: string | null
  last_conversation_id: string | null
  has_unread: boolean
  running: boolean
}

export type DigestUpdate = {
  enabled: boolean
  time_hhmm: string
  catch_up: boolean
  prompt: string
}

const endpoint = '/api/assistant/digest'
const headers = { 'Content-Type': 'application/json', 'X-MailAgent': 'desktop' }

async function parseError(response: Response, fallback: string): Promise<string> {
  try {
    const data = await response.json()
    if (typeof data?.detail === 'string' && data.detail) return data.detail
  } catch {}
  return fallback
}

export async function getDigestSettings(signal?: AbortSignal): Promise<DigestState> {
  const response = await fetch(endpoint, { headers, signal })
  if (!response.ok) throw new Error(await parseError(response, '无法读取定时简报设置'))
  return response.json()
}

export async function saveDigestSettings(data: DigestUpdate): Promise<DigestState> {
  const response = await fetch(endpoint, {
    method: 'PUT',
    headers,
    body: JSON.stringify(data),
  })
  if (!response.ok) throw new Error(await parseError(response, '保存定时简报设置失败'))
  return response.json()
}

export async function runDigestNow(): Promise<{ started: boolean }> {
  const response = await fetch(`${endpoint}/run`, { method: 'POST', headers })
  if (!response.ok) throw new Error(await parseError(response, '触发简报失败'))
  return response.json()
}

export async function markDigestSeen(conversation_id?: string): Promise<DigestState> {
  const response = await fetch(`${endpoint}/seen`, {
    method: 'POST',
    headers,
    body: JSON.stringify(conversation_id ? { conversation_id } : {}),
  })
  if (!response.ok) throw new Error(await parseError(response, '更新已读状态失败'))
  return response.json()
}
