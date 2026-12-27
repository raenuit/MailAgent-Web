export const categories = {
  profile: '个人背景', preference: '个人偏好', goal: '长期目标', instruction: '长期要求',
}
export type Draft = { title: string; category: keyof typeof categories; content: string }
export type MemoryItem = Draft & { id: number; revision: number; source: 'manual' | 'ai' }
export type Overview = {
  base_url: string | null
  settings: { enabled: boolean; revision: number }
  items: MemoryItem[]
  archived: MemoryItem[]
  used_bytes: number
  limit_bytes: number
}

export class StaleMemory extends Error {
  current: MemoryItem
  constructor(message: string, current: MemoryItem) {
    super(message)
    this.current = current
  }
}

export async function memories<T = Overview>(method = 'GET', path = '', body?: unknown): Promise<T> {
  const response = await fetch('/api/memories' + path, {
    method, headers: { 'Content-Type': 'application/json', 'X-MailAgent': 'desktop' },
    body: JSON.stringify(body),
  })
  const data = await response.json()
  if (response.status === 409 && data.current) throw new StaleMemory(data.detail, data.current)
  if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : '操作失败，请刷新后重试')
  return data
}
