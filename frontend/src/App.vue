<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref } from 'vue'
import { Bell, Clock, Mail, Monitor, NotebookText, Plus, Sparkles, X } from '@lucide/vue'
import { getMcpStatus, loadConversation, type ConversationPage, type McpStatus } from './api/chat'
import { getDigestSettings, markDigestSeen, type DigestState } from './api/digest'
import ChatPanel from './components/ChatPanel.vue'
import ConversationList from './components/ConversationList.vue'
import DigestSettings from './components/DigestSettings.vue'
import McpAccounts from './components/McpAccounts.vue'
import MemoryManager from './components/MemoryManager.vue'
import ModelSettings from './components/ModelSettings.vue'

const menu = ref(false)
const showAccounts = ref(false)
const showDigest = ref(false)
const showSettings = ref(false)
const showMemory = ref(false)
const healthy = ref<boolean | null>(null)
const mcpStatus = ref<McpStatus | null>(null)
const digest = ref<DigestState | null>(null)
const digestBanner = ref<string | null>(null)
const activeConversation = ref<string>()
const chat = ref<InstanceType<typeof ChatPanel>>()
const listKey = ref(0)
let lastNotifiedId: string | null = null
let digestTimer: number | undefined

async function refreshStatus() {
  try {
    const res = await fetch('/api/status')
    healthy.value = res.ok
    if (res.ok) mcpStatus.value = await getMcpStatus()
  } catch {
    healthy.value = false
  }
}

function handleDigestUpdate(next: DigestState, allowNotify = false) {
  const prevId = digest.value?.last_conversation_id ?? null
  digest.value = next
  const cid = next.last_conversation_id
  if (next.has_unread && cid && next.last_status === 'ok') {
    digestBanner.value = cid
    if (prevId !== cid) listKey.value++
    if (allowNotify && lastNotifiedId !== cid) {
      lastNotifiedId = cid
      if (typeof Notification !== 'undefined' && Notification.permission === 'granted') {
        try {
          const n = new Notification('今日邮件简报已生成', {
            body: '点击查看今日新邮件汇总与原信',
          })
          n.onclick = () => {
            window.focus()
            void openDigestConversation(cid)
          }
        } catch {}
      }
    }
  } else if (!next.has_unread) {
    digestBanner.value = null
  }
}

async function pollDigest(allowNotify = true) {
  try {
    handleDigestUpdate(await getDigestSettings(), allowNotify)
  } catch {}
}

async function openDigestConversation(id: string) {
  showDigest.value = false
  menu.value = false
  try {
    const page = await loadConversation(id, new AbortController().signal)
    await chat.value?.restore(page)
    activeConversation.value = id
    listKey.value++
    digestBanner.value = null
    handleDigestUpdate(await markDigestSeen(id), false)
  } catch {}
}

async function dismissDigestBanner() {
  const cid = digestBanner.value
  digestBanner.value = null
  if (cid) {
    try {
      handleDigestUpdate(await markDigestSeen(cid), false)
    } catch {}
  }
}

function newConversation() {
  menu.value = false
  chat.value?.reset()
}

function openConversation(page: ConversationPage) {
  menu.value = false
  void chat.value?.restore(page)
  if (digest.value?.last_conversation_id === page.conversation_id && digest.value.has_unread) {
    void markDigestSeen(page.conversation_id).then(next => handleDigestUpdate(next, false)).catch(() => {})
  }
}

function onRemoved(id: string) {
  chat.value?.removed(id)
}

function onConversationChanged(id?: string) {
  activeConversation.value = id
  listKey.value++
  void refreshStatus()
}

onMounted(() => {
  void refreshStatus()
  void pollDigest(false)
  digestTimer = window.setInterval(() => void pollDigest(true), 30000)
})

onBeforeUnmount(() => {
  if (digestTimer !== undefined) window.clearInterval(digestTimer)
})
</script>

<template>
  <main :class="{ open: menu }" @keydown.esc="menu = false">
    <button v-if="menu" class="shade" aria-label="收起侧栏" @click="menu = false"></button>
    <aside class="flex flex-col">
      <div class="brand flex items-center gap-3">
        <svg width="36" height="36" viewBox="0 0 36 36" aria-hidden="true">
          <rect width="36" height="36" rx="11" fill="#197565"/>
          <path d="M7 11 18 20 29 11v14H7Z" fill="#fff"/>
          <path d="m7 25 9-8 2 3 2-3 9 8" fill="#b3e6cd"/>
          <path d="m10 10 8 7 8-7" fill="#f6cf78"/>
        </svg>
        <span>MailAgent</span>
        <button class="mobile icon ml-auto" aria-label="关闭菜单" @click="menu = false"><X/></button>
      </div>
      <button class="primary mx-4 mb-2 flex items-center justify-center gap-2" @click="newConversation">
        <Plus/>新对话
      </button>
      <div class="history-wrap flex-1 min-h-0 flex flex-col">
        <ConversationList :key="listKey" :selected="activeConversation" :busy="!!chat?.busy"
          @create="newConversation" @open="openConversation" @removed="onRemoved"/>
      </div>
      <nav aria-label="设置" class="settings-nav">
        <button @click="menu = false; showDigest = true">
          <Clock/> 定时简报
          <i v-if="digest?.has_unread" class="unread-dot" aria-label="有未读简报"></i>
        </button>
        <button @click="menu = false; showAccounts = true"><Mail/> 邮箱账号</button>
        <button @click="menu = false; showSettings = true"><Sparkles/> AI 模型设置</button>
        <button class="muted" @click="menu = false; showMemory = true"><NotebookText/> 长期记忆</button>
      </nav>
      <footer class="flex items-center gap-2">
        <Monitor/> 本机服务
        <span class="ml-auto flex items-center gap-2" :class="{ offline: healthy === false }">
          <i></i>{{ healthy === null ? '检查中' : healthy ? '正常' : '异常' }}
        </span>
      </footer>
    </aside>

    <section class="content-pane">
      <div v-if="digestBanner" class="digest-banner" role="status">
        <Bell :size="14"/>
        <span>今日邮件简报已生成</span>
        <button type="button" class="banner-open" @click="openDigestConversation(digestBanner)">查看简报</button>
        <button type="button" class="banner-close" aria-label="忽略提醒" @click="dismissDigestBanner"><X :size="14"/></button>
      </div>
      <ChatPanel ref="chat" :mcp-status="mcpStatus"
        @menu="menu = true" @settings="showSettings = true"
        @conversation-changed="onConversationChanged"/>
    </section>
  </main>

  <DigestSettings v-if="showDigest"
    @close="showDigest = false"
    @updated="s => handleDigestUpdate(s, false)"
    @open-conversation="openDigestConversation"/>
  <McpAccounts v-if="showAccounts" @close="showAccounts = false; void refreshStatus()"/>
  <MemoryManager v-if="showMemory" @close="showMemory = false"/>
  <ModelSettings v-if="showSettings" @close="showSettings = false; void refreshStatus()"/>
</template>

<style scoped>
main { display: grid; grid-template-columns: 280px 1fr; height: 100dvh; }
.history-wrap { overflow: hidden; }
.settings-nav { border-top: 1px solid var(--line); padding: 8px 14px; flex: none; }
.settings-nav button { position: relative; }
.unread-dot { width: 7px; height: 7px; border-radius: 99px; background: var(--accent); margin-left: auto; }
.content-pane { display: flex; flex-direction: column; min-width: 0; min-height: 0; height: 100dvh; }
.content-pane > :last-child { flex: 1; min-height: 0; }
.digest-banner {
  display: flex; align-items: center; gap: 8px; padding: 7px 14px; font-size: 13px;
  background: #eaf6f1; border-bottom: 1px solid #b9ddd0; color: #126450; flex: none;
}
.banner-open { padding: 2px 10px; border-radius: 6px; background: var(--accent); color: white; font-size: 12px; margin-left: auto; cursor: pointer; }
.banner-close { display: inline-flex; padding: 2px; border-radius: 5px; color: #126450; cursor: pointer; }
@media (max-width: 960px) {
  main { grid-template-columns: 1fr; }
}
</style>
