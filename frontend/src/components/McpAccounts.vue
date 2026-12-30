<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { LockKeyhole, Mail, X } from '@lucide/vue'
import {
  addMcpAccount,
  listMcpAccounts,
  removeMcpAccount,
  testMcpAccount,
  type AccountsSnapshot,
  type EmailPreset,
  type ManagedAccount,
} from '../api/mcpAccounts'

const emit = defineEmits<{ close: [] }>()

const dialog = ref<HTMLDialogElement>()
const snapshot = ref<AccountsSnapshot | null>(null)
const busy = ref('')
const info = ref('')
const error = ref('')

const email = ref('')
const password = ref('')
const accountName = ref('')
const fullName = ref('')
const imapHost = ref('')
const imapPort = ref(993)
const imapSsl = ref(true)
const imapStarttls = ref(false)
const smtpHost = ref('')
const smtpPort = ref(465)
const smtpSsl = ref(true)
const smtpStarttls = ref(false)
const smtpPassword = ref('')
const draftsMailbox = ref('')

const matchedPreset = ref<EmailPreset | null>(null)
const showAdvanced = ref(false)

function clearNotice() {
  info.value = ''
  error.value = ''
}

function matchPreset(addr: string): EmailPreset | null {
  const parts = addr.trim().toLowerCase().split('@')
  if (parts.length !== 2 || !parts[1]) return null
  const domain = parts[1]
  return snapshot.value?.presets.find(p => p.domains.includes(domain)) ?? null
}

function onEmailInput() {
  clearNotice()
  const preset = matchPreset(email.value)
  if (preset) {
    matchedPreset.value = preset
    imapHost.value = preset.imap_host
    imapPort.value = preset.imap_port
    imapSsl.value = preset.imap_ssl
    imapStarttls.value = preset.imap_starttls
    smtpHost.value = preset.smtp_host
    smtpPort.value = preset.smtp_port
    smtpSsl.value = preset.smtp_ssl
    smtpStarttls.value = preset.smtp_starttls
    draftsMailbox.value = preset.drafts_mailbox ?? ''
  } else {
    matchedPreset.value = null
    if (email.value.includes('@') && !imapHost.value) {
      showAdvanced.value = true
    }
  }
}

async function refresh() {
  busy.value = '加载'
  try {
    snapshot.value = await listMcpAccounts()
  } catch (e) {
    error.value = e instanceof Error ? e.message : '读取邮箱账号失败'
  } finally {
    busy.value = ''
  }
}

function resetForm() {
  email.value = ''
  password.value = ''
  accountName.value = ''
  fullName.value = ''
  imapHost.value = ''
  imapPort.value = 993
  imapSsl.value = true
  imapStarttls.value = false
  smtpHost.value = ''
  smtpPort.value = 465
  smtpSsl.value = true
  smtpStarttls.value = false
  smtpPassword.value = ''
  draftsMailbox.value = ''
  matchedPreset.value = null
  showAdvanced.value = false
}

async function submitAdd() {
  clearNotice()
  if (!imapHost.value.trim()) {
    showAdvanced.value = true
    error.value = '未自动识别该邮箱服务器，请在下方「自定义服务器」填写 IMAP 地址。'
    return
  }
  busy.value = '添加'
  try {
    const res = await addMcpAccount({
      email: email.value.trim(),
      password: password.value,
      name: accountName.value.trim() || undefined,
      full_name: fullName.value.trim() || undefined,
      imap_host: imapHost.value.trim(),
      imap_port: Number(imapPort.value) || 993,
      imap_ssl: imapSsl.value,
      imap_starttls: imapStarttls.value,
      smtp_host: smtpHost.value.trim() || undefined,
      smtp_port: Number(smtpPort.value) || 465,
      smtp_ssl: smtpSsl.value,
      smtp_starttls: smtpStarttls.value,
      smtp_password: smtpPassword.value || undefined,
      drafts_mailbox: draftsMailbox.value.trim() || undefined,
    })
    password.value = ''
    smtpPassword.value = ''
    resetForm()
    snapshot.value = await listMcpAccounts()
    info.value = `已绑定「${res.name}」（${res.email_address}）。可点击对应行「测试收信」验证连通性。`
  } catch (e) {
    error.value = e instanceof Error ? e.message : '绑定失败，请检查填写内容'
  } finally {
    busy.value = ''
  }
}

async function onTest(acc: ManagedAccount, role: 'incoming' | 'outgoing') {
  clearNotice()
  busy.value = `test:${acc.name}:${role}`
  try {
    const res = await testMcpAccount(acc.name, role)
    info.value = `「${acc.name}」${role === 'incoming' ? '收信 IMAP' : '发信 SMTP'} ${res.message || '连接成功'}。`
  } catch (e) {
    error.value = e instanceof Error ? e.message : '连接测试失败'
  } finally {
    busy.value = ''
  }
}

async function onRemove(acc: ManagedAccount) {
  const ok = confirm(`确定解除绑定「${acc.name}」（${acc.email_address}）吗？\n\n这会从 mcp-email-server 移除该账号并清理系统凭据管理器中保存的授权码，不会影响邮箱里的邮件。`)
  if (!ok) return
  clearNotice()
  busy.value = `remove:${acc.name}`
  try {
    const res = await removeMcpAccount(acc.name, acc.revision)
    snapshot.value = await listMcpAccounts()
    if (res.cleanup_required > 0) {
      info.value = `已解除「${res.name}」，但有 ${res.cleanup_required} 项旧凭据待清理（可在终端运行 mcp-email-server config cleanup-credentials）。`
    } else {
      info.value = `已解除绑定「${res.name}」，并清理 ${res.credentials_cleaned} 项已保存凭据。`
    }
  } catch (e) {
    error.value = e instanceof Error ? e.message : '解除绑定失败'
  } finally {
    busy.value = ''
  }
}

onMounted(() => {
  dialog.value?.showModal()
  void refresh()
})
</script>

<template>
  <dialog ref="dialog" aria-labelledby="accounts-heading" @cancel.prevent="!busy && emit('close')">
    <div class="panel">
      <div class="flex items-center gap-3">
        <Mail class="symbol"/>
        <h2 id="accounts-heading">邮箱账号（MCP）</h2>
        <button class="icon ml-auto" type="button" aria-label="关闭邮箱账号" :disabled="!!busy"
          @click="emit('close')"><X/></button>
      </div>

      <section class="intro">
        <p class="flex items-center gap-2"><LockKeyhole :size="15"/><strong>凭据独立存储，不入 MailAgent 数据库</strong></p>
        <p class="muted">
          绑定信息保存在外部 <code>mcp-email-server</code> 受管目录，授权码写入 Windows 凭据管理器。
          解除绑定时会自动停用账号并清理对应授权码。
        </p>
      </section>

      <div class="list-block">
        <div class="flex items-center justify-between mb-2">
          <h3>已绑定账号</h3>
          <span v-if="snapshot" class="badge">
            {{ snapshot.catalog_status === 'available' ? `${snapshot.accounts.length} 个` : '未初始化' }}
          </span>
        </div>
        <p v-if="!snapshot && busy === '加载'" class="muted">正在读取外部邮箱目录…</p>
        <p v-else-if="snapshot && snapshot.accounts.length === 0" class="empty">
          还没有绑定邮箱。在下方填写邮箱和授权码即可添加。
        </p>
        <ul v-else-if="snapshot" class="accounts">
          <li v-for="acc in snapshot.accounts" :key="acc.name" class="account-row">
            <div class="meta">
              <div class="flex items-center gap-2">
                <strong>{{ acc.name }}</strong>
                <span class="pill" :class="{ off: !acc.enabled }">{{ acc.enabled ? '已启用' : '已停用' }}</span>
              </div>
              <span class="addr">{{ acc.email_address }}</span>
            </div>
            <div class="row-actions">
              <button type="button" class="mini" :disabled="!!busy" @click="onTest(acc, 'incoming')">
                {{ busy === `test:${acc.name}:incoming` ? '测试中…' : '测试收信' }}
              </button>
              <button v-if="acc.has_outgoing" type="button" class="mini" :disabled="!!busy"
                @click="onTest(acc, 'outgoing')">
                {{ busy === `test:${acc.name}:outgoing` ? '测试中…' : '测试发信' }}
              </button>
              <button type="button" class="mini danger" :disabled="!!busy" @click="onRemove(acc)">
                {{ busy === `remove:${acc.name}` ? '解除中…' : '解除绑定' }}
              </button>
            </div>
          </li>
        </ul>
      </div>

      <form class="add-form" @submit.prevent="submitAdd">
        <h3>添加邮箱</h3>
        <fieldset :disabled="!!busy">
          <label>
            邮箱地址
            <input v-model="email" type="email" required spellcheck="false"
              placeholder="例如：you@qq.com" @input="onEmailInput">
          </label>
          <p v-if="matchedPreset" class="preset-hint">
            已自动匹配 <strong>{{ matchedPreset.label }}</strong>（{{ matchedPreset.imap_host }}:{{ matchedPreset.imap_port }}）· {{ matchedPreset.hint }}
          </p>

          <label>
            授权码 / 密码
            <input v-model="password" type="password" required autocomplete="new-password"
              spellcheck="false" placeholder="填入 IMAP/SMTP 授权码（不是网页登录密码）">
          </label>

          <div class="pair">
            <label>
              账号代号（选填）
              <input v-model="accountName" placeholder="留空自动生成，如 qq" spellcheck="false"
                pattern="[a-zA-Z0-9][a-zA-Z0-9_-]{0,39}">
            </label>
            <label>
              显示名称（选填）
              <input v-model="fullName" placeholder="留空使用邮箱前缀">
            </label>
          </div>

          <details :open="showAdvanced" @toggle="showAdvanced = ($event.target as HTMLDetailsElement).open">
            <summary>自定义服务器（IMAP / SMTP）</summary>
            <div class="pair">
              <label>IMAP 主机<input v-model="imapHost" placeholder="imap.qq.com" spellcheck="false"></label>
              <label>IMAP 端口<input v-model.number="imapPort" type="number" min="1" max="65535"></label>
            </div>
            <div class="checks">
              <label class="chk"><input v-model="imapSsl" type="checkbox"> IMAP SSL</label>
              <label class="chk"><input v-model="imapStarttls" type="checkbox"> IMAP STARTTLS</label>
            </div>
            <div class="pair">
              <label>SMTP 主机（可选）<input v-model="smtpHost" placeholder="smtp.qq.com" spellcheck="false"></label>
              <label>SMTP 端口<input v-model.number="smtpPort" type="number" min="1" max="65535"></label>
            </div>
            <div class="checks">
              <label class="chk"><input v-model="smtpSsl" type="checkbox"> SMTP SSL</label>
              <label class="chk"><input v-model="smtpStarttls" type="checkbox"> SMTP STARTTLS</label>
            </div>
            <label>
              独立 SMTP 授权码（选填，留空则与收信相同）
              <input v-model="smtpPassword" type="password" autocomplete="new-password" spellcheck="false">
            </label>
            <label>
              草稿箱文件夹（选填，QQ 邮箱自动填入 Drafts）
              <input v-model="draftsMailbox" placeholder="留空自动识别；QQ 邮箱填 Drafts" spellcheck="false">
            </label>
          </details>
        </fieldset>

        <p v-if="error" role="alert" class="error">{{ error }}</p>
        <p v-else-if="info" role="status" class="success">{{ info }}</p>

        <div class="actions flex items-center gap-3">
          <span class="muted small">当前客户端默认仅开放只读与草稿工具</span>
          <button class="primary ml-auto" type="submit" :disabled="!!busy">
            {{ busy === '添加' ? '绑定中…' : '绑定邮箱' }}
          </button>
        </div>
      </form>
    </div>
  </dialog>
</template>

<style scoped>
dialog { margin: auto; width: min(560px, calc(100vw - 24px)); max-height: 92dvh; border-radius: 18px;
  color: inherit; box-shadow: 0 20px 80px #132e2933; overflow: auto; }
dialog::backdrop { background: #152f2b66; }
.panel { padding: clamp(16px, 4vw, 26px); }
.symbol, .success { color: var(--accent); }
h2 { font-weight: 650; font-size: 20px; }
h3 { font-size: 14px; font-weight: 650; }
.intro { padding: 12px 14px; background: #f2f7f4; border-radius: 10px; margin-top: 14px; font-size: 13px; }
.intro p + p { margin-top: 5px; }
.list-block { margin-top: 16px; }
.badge { font-size: 12px; color: var(--muted); }
.empty { padding: 12px; border: 1px dashed var(--line); border-radius: 10px; font-size: 13px; color: var(--muted); }
.accounts { display: flex; flex-direction: column; gap: 8px; }
.account-row { display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap;
  padding: 10px 12px; border: 1px solid var(--line); border-radius: 11px; background: #fbfdfc; }
.meta { min-width: 0; }
.addr { font-size: 13px; color: var(--muted); }
.pill { font-size: 11px; padding: 2px 7px; border-radius: 99px; background: #e3f4ed; color: var(--accent); }
.pill.off { background: #f0eceb; color: #7c564f; }
.row-actions { display: flex; gap: 6px; flex-wrap: wrap; }
.mini { font-size: 12px; padding: 5px 9px; border: 1px solid var(--line); border-radius: 8px; background: white; }
.mini.danger { color: #a23b2b; border-color: #e6c6c1; }
.add-form { margin-top: 18px; padding-top: 14px; border-top: 1px solid var(--line); }
.pair { display: grid; grid-template-columns: 1fr 1fr; gap: 12px; }
label { display: block; margin-top: 12px; font-size: 13px; font-weight: 550; min-width: 0; }
input:not([type=checkbox]) { display: block; width: 100%; margin-top: 5px; padding: 8px 10px;
  border: 1px solid #c6d6cf; border-radius: 9px; font-weight: 400; background: white; }
input:focus { outline: 3px solid #e3f4ed; border-color: var(--accent); }
.preset-hint { margin-top: 6px; font-size: 12px; color: var(--accent); background: #eef8f3;
  padding: 6px 10px; border-radius: 8px; }
details { margin-top: 12px; padding: 8px 12px; border: 1px solid var(--line); border-radius: 10px; background: #fafcfb; }
summary { cursor: pointer; font-size: 13px; font-weight: 550; color: var(--muted); }
.checks { display: flex; gap: 16px; margin-top: 6px; }
.chk { display: flex; align-items: center; gap: 6px; margin-top: 4px; font-weight: 400; }
.muted { color: var(--muted); font-size: 13px; }
.small { font-size: 12px; }
.error { color: #a23b2b; font-size: 13px; margin-top: 10px; }
.success { font-size: 13px; margin-top: 10px; }
.actions { margin-top: 16px; flex-wrap: wrap; }
code { font-size: 12px; background: #e6efea; padding: 1px 4px; border-radius: 4px; }
@media (max-width: 520px) { .pair { grid-template-columns: 1fr; } }
</style>
