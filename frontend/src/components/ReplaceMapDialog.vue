<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { onBeforeRouteLeave } from 'vue-router'

import { api, ApiError } from '../api/client'
import type { MapRecord, MapUploadResult } from '../api/types'
import { formatBytes } from '../utils/format'
import MapRequirements from './MapRequirements.vue'

const props = defineProps<{ open: boolean; map: MapRecord | null }>()
const emit = defineEmits<{ close: []; replaced: [result: MapUploadResult] }>()

type UploadTarget = 'map' | 'resourcePack'
const dragTarget = ref<UploadTarget | null>(null)
const mapFile = ref<File | null>(null)
const resourcePack = ref<File | null>(null)
const keepResourcePack = ref(true)
const resourcePackRequired = ref(false)
const resourcePackPrompt = ref('')
const paperBuild = ref('')
const paperUrl = ref('')
const paperSha256 = ref('')
const artifactAdvanced = ref(false)
const progress = ref(0)
const phase = ref<'idle' | 'uploading' | 'validating'>('idle')
const error = ref('')
const abortController = ref<AbortController | null>(null)
const busy = computed(() => phase.value !== 'idle')
const maxUploadBytes = 2 * 1024 * 1024 * 1024
const maxResourcePackBytes = 250 * 1024 * 1024

watch(() => props.open, (open) => {
  if (!open) return
  dragTarget.value = null
  mapFile.value = null
  resourcePack.value = null
  keepResourcePack.value = true
  resourcePackRequired.value = props.map?.resource_pack?.required ?? false
  resourcePackPrompt.value = props.map?.resource_pack?.prompt ?? ''
  paperBuild.value = ''
  paperUrl.value = ''
  paperSha256.value = ''
  artifactAdvanced.value = false
  progress.value = 0
  phase.value = 'idle'
  error.value = ''
  abortController.value = null
}, { immediate: true })

function confirmUploadNavigation(event: BeforeUnloadEvent) {
  if (!busy.value) return
  event.preventDefault()
  event.returnValue = ''
}

watch(busy, (active) => {
  if (active) window.addEventListener('beforeunload', confirmUploadNavigation)
  else window.removeEventListener('beforeunload', confirmUploadNavigation)
})

onBeforeRouteLeave(() => {
  if (!busy.value) return true
  if (phase.value !== 'uploading') {
    window.alert('服务器正在校验并覆盖地图文件，请等待操作完成后再离开。')
    return false
  }
  if (!window.confirm('地图仍在上传，离开将取消本次更新。确定继续吗？')) return false
  abortController.value?.abort()
  return true
})

onBeforeUnmount(() => {
  window.removeEventListener('beforeunload', confirmUploadNavigation)
  if (phase.value === 'uploading') abortController.value?.abort()
})

function selectZip(target: UploadTarget, files: FileList | null) {
  const file = files?.[0]
  if (busy.value || !file) return
  const label = target === 'map' ? '地图' : '玩家资源包'
  if (files.length !== 1 || !/\.zip$/i.test(file.name)) {
    error.value = `请为${label}选择一个 ZIP 文件`
    return
  }
  if (target === 'map') mapFile.value = file
  else resourcePack.value = file
  error.value = ''
}

function pickZip(event: Event, target: UploadTarget) {
  const input = event.currentTarget as HTMLInputElement
  selectZip(target, input.files)
  input.value = ''
}

function dragOver(event: DragEvent, target: UploadTarget | null = null) {
  const transfer = event.dataTransfer
  if (!transfer?.types.includes('Files')) return
  event.preventDefault()
  dragTarget.value = busy.value ? null : target
  transfer.dropEffect = dragTarget.value ? 'copy' : 'none'
}

function dragLeave(event: DragEvent) {
  const zone = event.currentTarget as HTMLElement
  if (!(event.relatedTarget instanceof Node) || !zone.contains(event.relatedTarget)) dragTarget.value = null
}

function dropZip(event: DragEvent, target?: UploadTarget) {
  dragTarget.value = null
  const transfer = event.dataTransfer
  if (!transfer?.files.length && !transfer?.types.includes('Files')) return
  event.preventDefault()
  if (target && transfer) selectZip(target, transfer.files)
}

function validatePaperArtifact(): boolean {
  if (Boolean(paperUrl.value.trim()) !== Boolean(paperSha256.value.trim())) {
    error.value = 'Paper URL 和 SHA-256 必须同时填写'
    return false
  }
  if (paperSha256.value && !/^[a-fA-F0-9]{64}$/.test(paperSha256.value.trim())) {
    error.value = 'Paper SHA-256 必须是 64 位十六进制'
    return false
  }
  return true
}

async function submit() {
  if (busy.value || !props.map || !mapFile.value) return
  if (resourcePack.value && resourcePack.value.size > maxResourcePackBytes) {
    error.value = '玩家资源包不能超过 250 MiB'
    return
  }
  if (mapFile.value.size + (resourcePack.value?.size ?? 0) > maxUploadBytes) {
    error.value = '地图和资源文件总大小不能超过 2 GiB'
    return
  }
  if (!validatePaperArtifact()) return
  error.value = ''
  phase.value = 'uploading'
  abortController.value = new AbortController()
  try {
    const result = await api.replaceMap(props.map.map_id, {
      mapFile: mapFile.value,
      keepResourcePack: keepResourcePack.value,
      paperBuild: paperBuild.value.trim() || undefined,
      resourcePack: resourcePack.value ?? undefined,
      resourcePackRequired: resourcePackRequired.value,
      resourcePackPrompt: resourcePackPrompt.value.trim() || undefined,
      paperUrl: paperUrl.value.trim() || undefined,
      paperSha256: paperSha256.value.trim() || undefined,
      signal: abortController.value.signal,
    }, (value) => {
      progress.value = value
      if (value >= 1) phase.value = 'validating'
    })
    phase.value = 'idle'
    emit('replaced', result)
  } catch (reason) {
    error.value = reason instanceof ApiError && reason.code === 'upload_canceled'
      ? ''
      : reason instanceof ApiError ? reason.message : '地图更新失败'
    phase.value = 'idle'
  } finally {
    abortController.value = null
  }
}

function cancel() {
  if (phase.value === 'uploading') abortController.value?.abort()
  else if (!busy.value) emit('close')
}
</script>

<template>
  <Teleport to="body">
    <div v-if="open && map" class="dialog-backdrop upload-backdrop" @dragover="dragOver($event)" @drop="dropZip($event)">
      <section class="dialog-card upload-dialog" role="dialog" aria-modal="true" aria-labelledby="replace-map-title">
        <div class="eyebrow">Replace map files · Map #{{ map.map_id }}</div>
        <h2 id="replace-map-title">更新地图文件</h2>
        <p class="replace-notice">将覆盖 <strong>{{ map.name }}</strong> 的模板文件，保留名称、默认服务端设置与已有游戏，仅影响后续新创建的游戏。</p>

        <div class="mode-panel">
          <MapRequirements compact />
          <div class="upload-grid">
            <label class="drop-zone" :class="{ 'drag-active': dragTarget === 'map' }"
              @dragover.stop="dragOver($event, 'map')" @dragleave="dragLeave" @drop.stop="dropZip($event, 'map')">
              <input type="file" accept=".zip,application/zip" aria-label="选择新地图 ZIP" :disabled="busy" @change="pickZip($event, 'map')" />
              <span class="drop-icon" aria-hidden="true">⇧</span>
              <strong>{{ mapFile?.name ?? '拖入新的地图 ZIP，或点击选择' }}</strong>
              <small>{{ mapFile ? formatBytes(mapFile.size) : '必须包含 level.dat，最大 2 GiB' }}</small>
            </label>
            <div class="form-stack">
              <div class="selection-summary"><strong>{{ map.name }}</strong><span>覆盖后保留原地图名称与设置</span></div>
              <div class="selection-summary"><strong>当前版本 MC {{ map.mc_version }}</strong><span>自动从新 level.dat 识别版本</span></div>
            </div>
          </div>

          <section class="resource-pack-picker" :class="{ 'drag-active': dragTarget === 'resourcePack' }"
            @dragover.stop="dragOver($event, 'resourcePack')" @dragleave="dragLeave" @drop.stop="dropZip($event, 'resourcePack')">
            <div class="resource-pack-heading">
              <div>
                <strong>玩家资源包 <small>可选，仅一个 ZIP</small></strong>
                <p v-if="map.resource_pack">当前已配置：{{ map.resource_pack.filename }}。可保留现有资源包、上传新文件覆盖，或取消勾选以移除。</p>
                <p v-else>可将资源包 ZIP 拖入此处。单独上传的资源包优先于地图根目录的 resources.zip。</p>
              </div>
              <label class="button ghost small resource-pack-file">
                <input type="file" accept=".zip,application/zip" :disabled="busy" @change="pickZip($event, 'resourcePack')" />
                {{ resourcePack ? '更换文件' : '选择资源包' }}
              </label>
            </div>
            <label v-if="map.resource_pack && !resourcePack" class="check-field">
              <input v-model="keepResourcePack" type="checkbox" :disabled="busy" />
              <span><strong>保留现有资源包（{{ map.resource_pack.filename }}）</strong><small>取消勾选将在本次更新后移除现有资源包（除非新地图 ZIP 内置了 resources.zip）。</small></span>
            </label>
            <div v-if="resourcePack" class="resource-pack-options">
              <div class="selected-pack">
                <span>▣</span>
                <div><strong>{{ resourcePack.name }}</strong><small>{{ formatBytes(resourcePack.size) }} · 上限 250 MiB</small></div>
                <button type="button" aria-label="移除资源包" :disabled="busy" @click="resourcePack = null">×</button>
              </div>
              <label class="check-field"><input v-model="resourcePackRequired" type="checkbox" :disabled="busy" /><span><strong>要求玩家接受资源包</strong><small>拒绝后无法进入游戏。</small></span></label>
              <label class="field"><span>下载提示 <small>可选，最多 256 字</small></span><input v-model="resourcePackPrompt" maxlength="256" :disabled="busy" /></label>
            </div>
          </section>
        </div>

        <button type="button" class="advanced-toggle" @click="artifactAdvanced = !artifactAdvanced">{{ artifactAdvanced ? '−' : '＋' }} 高级 Paper 制品设置</button>
        <div v-if="artifactAdvanced" class="advanced-panel">
          <label class="field"><span>固定 Paper build <small>留空时同版本沿用当前构建，跨版本自动选稳定版</small></span><input v-model="paperBuild" :placeholder="`当前 ${map.paper_build}`" :disabled="busy" /></label>
          <label class="field"><span>Paper HTTPS URL</span><input v-model="paperUrl" placeholder="https://…/paper.jar" :disabled="busy" /></label>
          <label class="field"><span>SHA-256</span><input v-model="paperSha256" maxlength="64" placeholder="64 位校验值" :disabled="busy" /></label>
        </div>

        <div v-if="busy" class="upload-progress">
          <div>
            <span>{{ phase === 'uploading' ? '正在上传新地图' : '服务器正在解压并覆盖' }}</span>
            <strong>{{ phase === 'uploading' ? `${Math.round(progress * 100)}%` : '请稍候' }}</strong>
          </div>
          <div class="progress-track" :class="{ indeterminate: phase !== 'uploading' }"><span :style="{ width: `${progress * 100}%` }" /></div>
        </div>
        <p v-if="error" role="alert" class="inline-error">{{ error }}</p>
        <div class="dialog-actions">
          <button class="button ghost" :disabled="phase === 'validating'" @click="cancel">{{ phase === 'uploading' ? '取消上传' : '取消' }}</button>
          <button class="button primary" :disabled="busy || !mapFile" @click="submit">{{ busy ? '处理中…' : '上传并覆盖' }}</button>
        </div>
      </section>
    </div>
  </Teleport>
</template>

<style scoped>
.replace-notice { margin: 0 0 14px; color: var(--muted); font-size: .92rem; line-height: 1.5; }
.mode-panel { display: grid; gap: 16px; }
.drop-zone.drag-active, .resource-pack-picker.drag-active { border-color: var(--green); background: #eef4e9; outline: 2px solid var(--green); }
.drop-zone input { display: block; position: absolute; width: 1px; height: 1px; clip-path: inset(50%); }
.drop-zone:focus-within, .resource-pack-file:focus-within { outline: 2px solid var(--green); }
</style>
