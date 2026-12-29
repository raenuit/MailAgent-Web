<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { Mail, Monitor, NotebookText, Plus, Sparkles, X } from '@lucide/vue'
import { getMcpStatus, type ConversationPage, type McpStatus } from './api/chat'
import ChatPanel from './components/ChatPanel.vue'
import ConversationList from './components/ConversationList.vue'
import McpAccounts from './components/McpAccounts.vue'
import MemoryManager from './components/MemoryManager.vue'
import ModelSettings from './components/ModelSettings.vue'

const menu = ref(false)
const showAccounts = ref(false)
const showSettings = ref(false)
const showMemory = ref(false)
const healthy = ref<boolean | null>(null)
const mcpStatus = ref<McpStatus | null>(null)
const activeConversation = ref<string>()
const chat = ref<InstanceType<typeof ChatPanel>>()
const listKey = ref(0)

async function refreshStatus() {
  try {
    const res = await fetch('/api/status')
    healthy.value = res.ok
    if (res.ok) mcpStatus.value = await getMcpStatus()
  } catch {
    healthy.value = false
  }
}

function newConversation() {
  menu.value = false
  chat.value?.reset()
}

function openConversation(page: ConversationPage) {
  menu.value = false
  void chat.value?.restore(page)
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

    <ChatPanel ref="chat" :mcp-status="mcpStatus"
      @menu="menu = true" @settings="showSettings = true"
      @conversation-changed="onConversationChanged"/>
  </main>

  <McpAccounts v-if="showAccounts" @close="showAccounts = false; void refreshStatus()"/>
  <MemoryManager v-if="showMemory" @close="showMemory = false"/>
  <ModelSettings v-if="showSettings" @close="showSettings = false; void refreshStatus()"/>
</template>

<style scoped>
main { display: grid; grid-template-columns: 280px 1fr; height: 100dvh; }
.history-wrap { overflow: hidden; }
.settings-nav { border-top: 1px solid var(--line); padding: 8px 14px; flex: none; }
@media (max-width: 960px) {
  main { grid-template-columns: 1fr; }
}
</style>
