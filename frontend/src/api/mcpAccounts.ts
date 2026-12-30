export type EmailPreset = {
  id: string
  label: string
  domains: string[]
  imap_host: string
  imap_port: number
  imap_ssl: boolean
  imap_starttls: boolean
  smtp_host: string
  smtp_port: number
  smtp_ssl: boolean
  smtp_starttls: boolean
  drafts_mailbox?: string
  hint: string
}

export type ManagedAccount = {
  name: string
  email_address: string
  enabled: boolean
  revision: number
  has_outgoing: boolean
  incoming_binding?: string
  outgoing_binding?: string | null
}

export type AccountsSnapshot = {
  mode: string
  catalog_status: string
  catalog_path: string
  accounts: ManagedAccount[]
  presets: EmailPreset[]
  storage_note: string
}

export type AccountCreatePayload = {
  email: string
  password: string
  name?: string
  full_name?: string
  imap_host: string
  imap_port: number
  imap_ssl: boolean
  imap_starttls: boolean
  smtp_host?: string
  smtp_port: number
  smtp_ssl: boolean
  smtp_starttls: boolean
  smtp_password?: string
  drafts_mailbox?: string
}

export type AccountRemoveResult = {
  name: string
  revision: number
  credentials_examined: number
  credentials_cleaned: number
  cleanup_required: number
}

const base = '/api/assistant/mcp-accounts'
const headers = { 'Content-Type': 'application/json', 'X-MailAgent': 'desktop' }

async function parseError(response: Response): Promise<string> {
  try {
    const data = await response.json()
    if (typeof data?.detail === 'string') return data.detail
  } catch {
    // ignore non-JSON errors
  }
  return '操作失败，请稍后重试'
}

export async function listMcpAccounts(): Promise<AccountsSnapshot> {
  const response = await fetch(base)
  if (!response.ok) throw new Error(await parseError(response))
  return response.json()
}

export async function addMcpAccount(payload: AccountCreatePayload): Promise<{ name: string; email_address: string }> {
  const response = await fetch(base, {
    method: 'POST',
    headers,
    body: JSON.stringify(payload),
  })
  if (!response.ok) throw new Error(await parseError(response))
  return response.json()
}

export async function testMcpAccount(name: string, role: 'incoming' | 'outgoing'): Promise<{ status: string; message: string }> {
  const response = await fetch(`${base}/${encodeURIComponent(name)}/test`, {
    method: 'POST',
    headers,
    body: JSON.stringify({ role }),
  })
  if (!response.ok) throw new Error(await parseError(response))
  return response.json()
}

export async function removeMcpAccount(name: string, revision: number): Promise<AccountRemoveResult> {
  const response = await fetch(`${base}/${encodeURIComponent(name)}?revision=${encodeURIComponent(String(revision))}`, {
    method: 'DELETE',
    headers: { 'X-MailAgent': 'desktop' },
  })
  if (!response.ok) throw new Error(await parseError(response))
  return response.json()
}
