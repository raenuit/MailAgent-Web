<script setup lang="ts">
import { computed } from 'vue'
import { FileText, FolderOpen, Download, LoaderCircle, CheckCircle2 } from '@lucide/vue'
import { jobs, operate, size, type Attachment } from '../api/files'

const props = defineProps<{ file: Attachment }>()
const job = computed(() => jobs[props.file.id])
const label = computed(() => !props.file.auto ? (props.file.local ? '打开位置' : '下载')
  : props.file.local ? '打开' : '下载并打开')
</script>

<template>
  <div class="file-card">
    <div class="flex items-center gap-2">
      <button class="flex flex-1 min-w-0 items-center gap-3 text-left" :disabled="job?.busy"
        @click="operate(file, file.auto ? 'open' : file.local ? 'folder' : 'download')">
        <FileText class="file-type"/>
        <span class="min-w-0">
          <strong class="block break-all">{{ file.filename }}</strong>
          <small class="muted flex items-center gap-1">
            <LoaderCircle v-if="job?.busy" class="animate-spin"/>
            <CheckCircle2 v-else-if="file.local"/>
            {{ size(file.size_bytes) }} · {{ label }}
          </small>
        </span>
      </button>
      <button v-if="file.local || file.auto" class="icon" :disabled="job?.busy"
        :title="file.local ? '打开所在文件夹' : '仅下载'" :aria-label="file.local ? '打开所在文件夹' : '仅下载'"
        @click="operate(file, file.local ? 'folder' : 'download')">
        <FolderOpen v-if="file.local"/><Download v-else/>
      </button>
    </div>
    <p v-if="job?.note" role="status" class="mt-2 text-xs break-all" :class="{ error: job.error }">{{ job.note }}</p>
  </div>
</template>

<style scoped>
.file-card { border: 1px solid var(--line); border-radius: 12px; padding: 12px; background: #fff; }
.file-card:hover { border-color: #99c6b7; }
.file-type { background: #e7f4ef; color: var(--accent); width: 36px; height: 40px; padding: 8px; border-radius: 8px; }
small { margin-top: 3px; color: var(--accent); }
small .lucide { width: 13px; height: 13px; }
.error { color: #a33621; }
</style>
