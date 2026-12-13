<script setup lang="ts">
import { useQuery, useQueryClient } from '@tanstack/vue-query'
import { computed, ref } from 'vue'

import { api, ApiError } from '../api/client'
import type { RecordingItem, ServerCore } from '../api/types'
import { useToastStore } from '../stores/toasts'
import { formatBytes, formatDate, formatDuration } from '../utils/format'
import ConfirmDialog from './ConfirmDialog.vue'
import EmptyState from './EmptyState.vue'
import StatusBadge from './StatusBadge.vue'

const props = defineProps<{ gameId: number; serverCore: ServerCore }>()

const queryClient = useQueryClient()
const toasts = useToastStore()
const deleteTarget = ref<RecordingItem | null>(null)
const deleteBusy = ref(false)
const downloadingKey = ref<string | null>(null)

const recordingsQuery = useQuery({
  queryKey: computed(() => ['recordings', props.gameId]),
  queryFn: () => api.gameRecordings(props.gameId),
  refetchInterval: 8000,
})
const groups = computed(() => recordingsQuery.data.value ?? [])

async function triggerDownload(payload: {
  resource_type: 'recording' | 'recording_bundle'
  recording_id?: number
  run_id?: string
}) {
  const key = `${payload.resource_type}:${payload.recording_id ?? payload.run_id ?? ''}`
  if (downloadingKey.value === key) return
  downloadingKey.value = key
  try {
    const ticket = await api.downloadTicket({ ...payload, game_id: props.gameId })
    const anchor = document.createElement('a')
    anchor.href = ticket.url
    anchor.rel = 'noopener'
    anchor.download = ''
    document.body.appendChild(anchor)
    anchor.click()
    anchor.remove()
  } catch (reason) {
    toasts.push('下载失败', reason instanceof ApiError ? reason.message : '', 'danger')
  } finally {
    downloadingKey.value = null
  }
}

async function confirmDelete() {
  if (deleteBusy.value || !deleteTarget.value) return
  deleteBusy.value = true
  try {
    await api.deleteRecording(props.gameId, deleteTarget.value.recording_id)
    toasts.push('录像已删除', deleteTarget.value.filename, 'success')
    deleteTarget.value = null
    await Promise.all([
      queryClient.invalidateQueries({ queryKey: ['recordings', props.gameId] }),
      queryClient.invalidateQueries({ queryKey: ['game', props.gameId] }),
    ])
  } catch (reason) {
    toasts.push('删除失败', reason instanceof ApiError ? reason.message : '', 'danger')
  } finally {
    deleteBusy.value = false
  }
}
</script>

<template>
  <section class="panel recordings-panel">
    <div class="panel-heading">
      <div><span class="section-index">REPLAYS</span><h2>服务端录像回放</h2></div>
      <small>独立存储，不受备份覆盖或回档影响</small>
    </div>
    <div class="replay-hint">
      回放文件可使用客户端 <strong>Flashback</strong> 模组直接打开（放入 <code>.minecraft/flashback/replays/</code>），支持自由运镜、切换任意玩家第一人称，并原生导出游戏音效与局内语音。
    </div>

    <div v-if="groups.length" class="run-groups">
      <article v-for="group in groups" :key="group.run_id" class="run-group-card">
        <header class="run-group-head">
          <div>
            <strong>场次 {{ formatDate(group.created_at) }}</strong>
            <div class="run-group-meta">
              <StatusBadge :label="group.clean_shutdown ? '干净落盘' : '异常恢复'" :tone="group.clean_shutdown ? 'success' : 'warning'" />
              <span v-if="group.voice_recorded" class="feat-badge">🎙 含语音音轨</span>
              <span>{{ group.recordings.length }} 个文件 · 共 {{ formatBytes(group.total_size_bytes) }}</span>
            </div>
          </div>
          <button
            v-if="group.bundle_available"
            class="button primary small"
            :disabled="downloadingKey === `recording_bundle:${group.run_id}`"
            @click="triggerDownload({ resource_type: 'recording_bundle', run_id: group.run_id })"
          >
            {{ downloadingKey === `recording_bundle:${group.run_id}` ? '准备中…' : '⬇ 打包下载本场全部 (.zip)' }}
          </button>
        </header>
        <div class="rec-list">
          <div v-for="rec in group.recordings" :key="rec.recording_id" class="rec-row">
            <span class="rec-kind">{{ rec.kind === 'player' ? '👤 玩家视角' : '▦ 区块全景' }}</span>
            <div class="rec-info">
              <strong>{{ rec.target_name }}</strong>
              <small>{{ rec.filename }} · {{ rec.format }} · 时长 {{ formatDuration(rec.duration_ms) }} · {{ formatBytes(rec.size_bytes) }}</small>
            </div>
            <div class="row-actions">
              <button
                class="button ghost small"
                :disabled="downloadingKey === `recording:${rec.recording_id}`"
                @click="triggerDownload({ resource_type: 'recording', recording_id: rec.recording_id })"
              >
                {{ downloadingKey === `recording:${rec.recording_id}` ? '准备中…' : '下载' }}
              </button>
              <button class="icon-button danger-text" title="删除录像" @click="deleteTarget = rec">×</button>
            </div>
          </div>
        </div>
      </article>
    </div>
    <EmptyState
      v-else
      title="还没有服务端录像"
      :description="serverCore === 'fabric' ? '在「概况」中开启服务端全程录像并完成一次开服与停服后，录像会自动出现在这里。' : '当前游戏使用 Paper 核心；如需服务端全程录像，请用 Fabric 核心创建新游戏。'"
      icon="⏺"
    />
    <ConfirmDialog
      :open="Boolean(deleteTarget)"
      title="删除录像"
      :description="`将删除录像「${deleteTarget?.filename}」，释放磁盘空间。`"
      confirm-label="删除录像"
      danger
      :busy="deleteBusy"
      @close="deleteTarget = null"
      @confirm="confirmDelete"
    />
  </section>
</template>

<style scoped>
.replay-hint { padding: 12px 14px; border-radius: 9px; background: #eef4eb; border: 1px solid #d5e2d0; font-size: .75rem; color: #2b4431; margin-bottom: 16px; }
.run-groups { display: grid; gap: 14px; }
.run-group-card { border: 1px solid var(--line); border-radius: 10px; background: #fff; overflow: hidden; }
.run-group-head { display: flex; align-items: center; justify-content: space-between; gap: 14px; padding: 14px 16px; background: #f7f9f5; border-bottom: 1px solid #e9ede6; }
.run-group-head strong { font-size: .88rem; }
.run-group-meta { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; margin-top: 4px; font-size: .7rem; color: var(--muted); }
.rec-list { display: grid; }
.rec-row { display: grid; grid-template-columns: 110px 1fr auto; align-items: center; gap: 14px; padding: 12px 16px; border-top: 1px solid #edf0ea; }
.rec-row:first-child { border-top: 0; }
.rec-kind { font-size: .72rem; font-weight: 700; color: var(--green-dark); }
.rec-info strong { display: block; font-size: .82rem; }
.rec-info small { display: block; color: var(--muted); font-size: .68rem; margin-top: 2px; }
@media (max-width: 720px) { .rec-row { grid-template-columns: 1fr; } }
</style>
