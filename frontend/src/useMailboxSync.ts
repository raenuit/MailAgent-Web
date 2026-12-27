import { computed, onBeforeUnmount, reactive } from 'vue'
import { SyncBusy, syncInbox, syncProgress, type Account } from './api/emails'

interface Job {
  box: Account
  full: boolean
  opening: boolean
  phase: 'queued' | 'running' | 'done'
  message: string
  warning: boolean
  controller: AbortController
}

// 浏览器也限制请求数，给读信和进度查询留出连接。跨窗口上限由后端保证。
export function useMailboxSync(onChange: (id: number, finished: boolean, opening: boolean) => void) {
  const jobs = reactive(new Map<number, Job>())
  const active = computed(() => [...jobs.values()].filter(job => job.phase !== 'done'))
  const busy = (id: number) => active.value.some(job => job.box.id === id)
  let running = 0
  let disposed = false

  function start(boxes: Account[], full = false, opening = false) {
    for (const box of boxes) {
      if (busy(box.id)) continue
      jobs.set(box.id, { box, full, opening, phase: 'queued', message: '等待同步…',
        warning: false, controller: new AbortController() })
    }
    pump()
  }

  function pump() {
    if (disposed) return
    for (const job of jobs.values()) {
      if (running >= 3) break
      if (job.phase !== 'queued') continue
      running++
      job.phase = 'running'
      void run(job).finally(() => {
        running--
        job.phase = 'done'
        if (!job.controller.signal.aborted) onChange(job.box.id, true, job.opening)
        pump()
      })
    }
  }

  async function run(job: Job) {
    const { signal } = job.controller
    const id = job.box.id
    job.message = job.full ? '正在全量核对邮件头…' : '正在同步邮件头…'
    let timer: number | undefined
    let following = false
    async function preview() {
      try {
        const state = await syncProgress(id, signal)
        if (signal.aborted || job.phase === 'done' || following) return
        if (state?.body_total != null) {
          job.message = '正在检查正文和附件 ' + (state.saved + state.failed) + ' / ' + state.body_total
        }
        onChange(id, false, job.opening)
      } catch { /* 进度预览失败不影响同步。 */ }
      if (!signal.aborted && job.phase === 'running' && !following) timer = window.setTimeout(preview, 3000)
    }
    timer = window.setTimeout(preview, 1500)
    try {
      const result = await syncInbox(id, job.full)
      const mode = result.mode === 'full' ? '全量检查' : '增量同步'
      job.warning = result.failed > 0
      job.message = mode + '完成，耗时 ' + (result.elapsed_ms / 1000).toFixed(2)
        + ' 秒。新增邮件头 ' + result.added + ' 封，检查正文和附件 ' + result.saved + ' 封。'
        + (result.failed ? result.failed + ' 封未完成，可打开邮件查看原因。' : '')
    } catch (error) {
      if (signal.aborted) return
      if (error instanceof SyncBusy) {
        following = true
        window.clearTimeout(timer)
        job.message = '此邮箱正在同步…'
        try {
          while (!signal.aborted) {
            const state = await syncProgress(id, signal)
            if (!state) break
            if (state.body_total != null) job.message = '正在检查正文和附件 ' + (state.saved + state.failed) + ' / ' + state.body_total
            await new Promise(resolve => setTimeout(resolve, 1500))
          }
          job.message = '上一次同步已结束。'
        } catch {
          job.warning = true
          job.message = '无法读取同步进度，请稍后刷新。'
        }
      } else {
        job.warning = true
        job.message = (error instanceof Error && !(error instanceof TypeError)
          ? error.message : '连接中断') + '。进度已保留，可再次同步。'
      }
    } finally {
      window.clearTimeout(timer)
    }
  }

  function forget(id: number) {
    jobs.get(id)?.controller.abort()
    jobs.delete(id)
  }

  onBeforeUnmount(() => {
    disposed = true
    for (const job of jobs.values()) job.controller.abort()
  })
  return { jobs, active, busy, start, forget }
}
