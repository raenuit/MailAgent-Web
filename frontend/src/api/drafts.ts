export interface DraftInput {
  account_id: number | null
  content: { to_addresses: string[], cc: string[], subject: string, body: string }
}

export interface SavedDraft {
  can_undo: boolean
  id: string
  version: number
  email_account_id: number | null
  is_reply: boolean
  updated_at: string
  original_email_id: number | null
  content: DraftInput['content']
}

export type DraftState = 'idle' | 'pending' | 'saving' | 'saved' | 'failed' | 'conflict'

export class DraftCollision extends Error {
  current?: SavedDraft

  constructor(message: string, current?: SavedDraft) {
    super(message)
    this.current = current
  }
}

// 每个编辑器独享一个实例。切换目标、调用 AI 或确认发送前须 await flush()。
export class DraftAutosave {
  private requestId = crypto.randomUUID()
  private timer?: ReturnType<typeof setTimeout>
  private writing?: Promise<void>
  private generated?: DraftInput
  private pending?: DraftInput
  private originalId: number | null
  private notify: (state: DraftState) => void
  private saved?: SavedDraft
  private edits = 0
  error?: Error
  state: DraftState = 'idle'

  constructor(originalId: number | null, saved?: SavedDraft, notify = (_state: DraftState) => {}) {
    this.originalId = originalId
    this.saved = saved
    this.notify = notify
  }

  private status(state: DraftState) {
    this.state = state
    this.notify(state)
  }

  // AI 开始前记录本地编辑次数，生成期间即使修改还没写进数据库也能识别。
  get revision() { return this.edits }

  async applyGenerated(input: DraftInput, startedAt: number) {
    if (startedAt !== this.edits || this.pending) {
      throw new DraftCollision('生成期间有本地修改，请比较后决定是否采用')
    }
    this.edit(input)
    this.generated = this.pending
    return this.flush()
  }

  edit(input: DraftInput) {
    this.edits++
    const { to_addresses, cc, subject, body } = input.content
    this.pending = { account_id: input.account_id,
      content: { to_addresses: [...to_addresses], cc: [...cc], subject, body } }
    clearTimeout(this.timer)
    if (this.state === 'conflict') return
    this.status('pending')
    this.timer = setTimeout(() => { void this.flush().catch(() => {}) }, 600)
  }

  async flush(): Promise<SavedDraft | undefined> {
    clearTimeout(this.timer)
    if (this.state === 'conflict') throw this.error
    // 已发出的请求只允许一个。其间的编辑合并到下一版。
    while (this.pending) {
      this.writing ??= this.save(this.pending).finally(() => { this.writing = undefined })
      await this.writing
    }
    return this.saved
  }

  private async save(snapshot: DraftInput) {
    this.error = undefined
    this.status('saving')
    try {
      const previous = this.saved
      const response = await fetch('/api/drafts' + (previous ? '/' + previous.id : ''), {
        method: previous ? 'PUT' : 'POST',
        headers: { 'Content-Type': 'application/json', 'X-MailAgent': 'desktop' },
        body: JSON.stringify(previous
          ? { ...snapshot, expected_version: previous.version, ai_edit: snapshot === this.generated || undefined }
          : { ...snapshot, request_id: this.requestId, original_email_id: this.originalId }),
      })
      if (response.status === 409) {
        const { detail } = await response.json()
        throw new DraftCollision(detail.message, detail.current)
      }
      if (!response.ok) throw new Error('草稿未保存，请重试')
      this.saved = await response.json()
      if (this.pending === snapshot) {
        this.pending = undefined
        this.status('saved')
      }
    } catch (error) {
      clearTimeout(this.timer)
      this.error = error instanceof Error ? error : new Error('草稿未保存')
      this.status(error instanceof DraftCollision ? 'conflict' : 'failed')
      throw this.error
    }
  }
}


export async function loadDraft(id: string, signal?: AbortSignal): Promise<SavedDraft> {
  const response = await fetch('/api/drafts/' + id, { signal })
  if (!response.ok) throw new Error('无法打开草稿，请检查它是否已被删除。')
  return response.json()
}

export async function replyContext(email_id: number, account_id: number): Promise<{
  draft?: SavedDraft, recipient?: string, candidates?: string[], needs_review: boolean
}> {
  const response = await fetch('/api/drafts/reply-context', {
    method: 'POST', headers: { 'Content-Type': 'application/json', 'X-MailAgent': 'desktop' },
    body: JSON.stringify({ email_id, account_id }),
  })
  if (!response.ok) throw new Error((await response.json()).detail || '无法打开回复草稿。')
  return response.json()
}


export type DraftPreview = Omit<SavedDraft, 'content'> & {
  send_status?: string, send_message?: string,
  subject: string, recipient: string, unreadable: boolean, needs_review: boolean,
}
export type DraftPage = { total: number, page: number, page_size: number, items: DraftPreview[] }

export async function draftPage(page: number, account: number | null, signal: AbortSignal): Promise<DraftPage> {
  const query = new URLSearchParams({ page: String(page) })
  if (account !== null) query.set('account_id', String(account))
  const response = await fetch('/api/drafts?' + query, { signal })
  if (!response.ok) throw new Error('草稿列表读取失败')
  return response.json()
}

export async function undoDraft(draft: SavedDraft): Promise<SavedDraft> {
  const response = await fetch('/api/drafts/' + draft.id + '/undo?expected_version=' + draft.version, {
    method: 'POST', headers: { 'X-MailAgent': 'desktop' },
  })
  if (response.status === 409) throw new DraftCollision('草稿已变化，未撤销，请核对最新版。')
  if (!response.ok) throw new Error('撤销未完成，请重新打开核对。')
  return response.json()
}

export async function deleteDraft(draft: Pick<SavedDraft, 'id' | 'version'>) {
  const response = await fetch('/api/drafts/' + draft.id + '?expected_version=' + draft.version, {
    method: 'DELETE', headers: { 'X-MailAgent': 'desktop' },
  })
  if (response.status === 409) throw new DraftCollision('草稿已被修改或删除，请核对最新版。')
  if (!response.ok) throw new Error('删除未完成，请刷新核对。')
}
