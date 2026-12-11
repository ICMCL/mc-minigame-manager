<script setup lang="ts">
import { computed, ref, watch } from 'vue'

import { api, ApiError } from '../api/client'
import type { PaperVersion, ServerSettings } from '../api/types'
import { useMapUploadDialog } from '../composables/useMapUploadDialog'
import { formatBytes } from '../utils/format'
import MapRequirements from './MapRequirements.vue'
import ServerSettingsFields from './ServerSettingsFields.vue'

const props = defineProps<{ open: boolean }>()
const emit = defineEmits<{ close: []; added: [mapId: number] }>()
const mode = ref<'upload' | 'generated'>('upload')
const mapName = ref('')
const {
  dragTarget, mapFile, resourcePack, resourcePackRequired, resourcePackPrompt,
  paperBuild, paperUrl, paperSha256, artifactAdvanced, progress, phase, busy,
  detectedMap, detectedPack, mapPrecheckError, packPrecheckError, hasPrecheckError,
  actionErrorTitle, actionError, errorTitle, error, bindErrorBanner,
  reset, clearResourcePack, pickZip, dragOver, dragLeave, dropZip,
  validatePaperArtifact, submitUpload, cancel, setActionError, notifyFailure,
} = useMapUploadDialog({
  confirmLeave: '地图仍在上传，离开将取消本次上传。确定继续吗？',
  waitMessage: '服务器正在创建地图模板，请等待操作完成后再离开。',
  failureMessage: '地图上传失败',
  importFailureMessage: '地图无法导入',
  onMapSelected: (file) => {
    mapName.value = file.name.replace(/\.zip$/i, '').trim().slice(0, 255)
  },
  onClose: () => emit('close'),
  onUploaded: (result) => emit('added', result.map_id),
})
const generatedName = ref('')
const mcVersion = ref('')
const versions = ref<PaperVersion[]>([])
const versionsUnavailable = ref(false)
const settingsOpen = ref(false)
const uploadSettings = ref<ServerSettings>(emptySettings())
const generatedSettings = ref<ServerSettings>(emptySettings())
const visibleError = computed(() => (mode.value === 'upload' ? error.value : actionError.value))
const visibleErrorTitle = computed(() => (mode.value === 'upload' ? errorTitle.value : actionErrorTitle.value))

function emptySettings(): ServerSettings {
  return { custom: {} }
}

function switchMode(next: 'upload' | 'generated') {
  if (busy.value || mode.value === next) return
  setActionError('')
  mode.value = next
}

watch(() => props.open, async (open) => {
  if (!open) return
  mode.value = 'upload'
  reset()
  mapName.value = ''
  generatedName.value = ''
  mcVersion.value = ''
  settingsOpen.value = false
  uploadSettings.value = emptySettings()
  generatedSettings.value = emptySettings()
  versionsUnavailable.value = false
  try {
    versions.value = await api.paperVersions()
    mcVersion.value = versions.value[0]?.version ?? ''
  } catch {
    versions.value = []
    versionsUnavailable.value = true
  }
})

async function submitGenerated() {
  if (!generatedName.value.trim() || !mcVersion.value.trim() || !validatePaperArtifact()) return
  setActionError('')
  phase.value = 'creating'
  try {
    const result = await api.generateMap({
      name: generatedName.value.trim(),
      mc_version: mcVersion.value.trim(),
      paper_build: paperBuild.value.trim() || undefined,
      paper_url: paperUrl.value.trim() || undefined,
      paper_sha256: paperSha256.value.trim() || undefined,
      server_settings: generatedSettings.value,
    })
    phase.value = 'idle'
    emit('added', result.map_id)
  } catch (reason) {
    const title = '地图模板创建失败'
    const detail = reason instanceof ApiError ? reason.message : title
    setActionError(detail, title)
    phase.value = 'idle'
    notifyFailure(title, detail)
  }
}

async function submit() {
  if (busy.value) return
  if (mode.value === 'upload') {
    const name = mapName.value.trim()
    if (!name) return
    await submitUpload((files, onProgress) => api.uploadMap({
      ...files, name, serverSettings: uploadSettings.value,
    }, onProgress))
  } else {
    await submitGenerated()
  }
}
</script>

<template>
  <Teleport to="body">
    <div v-if="open" class="dialog-backdrop upload-backdrop" @click.self="cancel" @dragover="dragOver($event)" @drop="dropZip($event)">
      <section class="dialog-card upload-dialog" role="dialog" aria-modal="true" aria-labelledby="add-map-title">
        <div class="eyebrow">Map template</div>
        <h2 id="add-map-title">添加地图</h2>
        <div class="mode-tabs" role="tablist" aria-label="地图来源">
          <button type="button" role="tab" :aria-selected="mode === 'upload'" :class="{ active: mode === 'upload' }" :disabled="busy" @click="switchMode('upload')">上传地图</button>
          <button type="button" role="tab" :aria-selected="mode === 'generated'" :class="{ active: mode === 'generated' }" :disabled="busy" @click="switchMode('generated')">自然生成</button>
        </div>

        <div v-if="mode === 'upload'" role="tabpanel" class="mode-panel">
          <MapRequirements compact />
          <div class="upload-grid">
            <label class="drop-zone" :class="{ 'drag-active': dragTarget === 'map', 'drop-invalid': Boolean(mapPrecheckError) }"
              @dragover.stop="dragOver($event, 'map')" @dragleave="dragLeave" @drop.stop="dropZip($event, 'map')">
              <input type="file" accept=".zip,application/zip" aria-label="选择地图 ZIP" :disabled="busy" @change="pickZip($event, 'map')" />
              <span class="drop-icon" aria-hidden="true">⇧</span>
              <strong>{{ mapFile?.name ?? '拖入地图 ZIP，或点击选择' }}</strong>
              <small>{{ mapFile ? formatBytes(mapFile.size) : '必须包含 level.dat，最大 2 GiB' }}</small>
            </label>
            <div class="form-stack">
              <label class="field"><span>地图名称</span><input v-model="mapName" maxlength="255" required :disabled="busy" /></label>
              <div class="selection-summary" :class="{ 'summary-invalid': Boolean(mapPrecheckError) }">
                <strong>{{ mapPrecheckError ? '地图预检未通过' : detectedMap?.mcVersion ? `Minecraft ${detectedMap.mcVersion} · Java ${detectedMap.javaMajor}` : 'Minecraft 版本自动识别' }}</strong>
                <span>{{ mapPrecheckError ? '请查看下方诊断原因并更换有效的地图 ZIP' : detectedMap?.mcVersion ? '已通过 ZIP 头与 level.dat 预检' : '前端预检 ZIP 结构与 level.dat，后端二次校验' }}</span>
              </div>
            </div>
          </div>
          <section class="resource-pack-picker" :class="{ 'drag-active': dragTarget === 'resourcePack', 'drop-invalid': Boolean(packPrecheckError) }"
            @dragover.stop="dragOver($event, 'resourcePack')" @dragleave="dragLeave" @drop.stop="dropZip($event, 'resourcePack')">
            <div class="resource-pack-heading"><div><strong>玩家资源包 <small>可选，仅一个 ZIP</small></strong><p>可将资源包 ZIP 拖入此处。单独上传的资源包优先于地图根目录的 resources.zip。</p></div><label class="button ghost small resource-pack-file"><input type="file" accept=".zip,application/zip" :disabled="busy" @change="pickZip($event, 'resourcePack')" />{{ resourcePack ? '更换文件' : '选择资源包' }}</label></div>
            <div v-if="resourcePack" class="resource-pack-options"><div class="selected-pack"><span>▣</span><div><strong>{{ resourcePack.name }}</strong><small>{{ formatBytes(resourcePack.size) }}{{ detectedPack?.packFormat ? ` · pack_format ${detectedPack.packFormat}` : '' }} · 上限 250 MiB</small></div><button type="button" aria-label="移除资源包" :disabled="busy" @click="clearResourcePack">×</button></div><label class="check-field"><input v-model="resourcePackRequired" type="checkbox" /><span><strong>要求玩家接受资源包</strong><small>拒绝后无法进入游戏。</small></span></label><label class="field"><span>下载提示 <small>可选，最多 256 字</small></span><input v-model="resourcePackPrompt" maxlength="256" /></label></div>
          </section>
        </div>

        <div v-else role="tabpanel" class="mode-panel generated-fields">
          <label class="field"><span>模板名称</span><input v-model="generatedName" maxlength="255" placeholder="例如：随机速通世界" /></label>
          <label class="field"><span>Minecraft 版本</span><select v-if="versions.length" v-model="mcVersion"><option v-for="item in versions" :key="item.version" :value="item.version">Minecraft {{ item.version }} · Java {{ item.java_major }}</option></select><input v-else v-model="mcVersion" placeholder="例如 1.21.11" /></label>
          <p v-if="versionsUnavailable" class="field-note">版本目录暂时不可用，请手工填写版本号。</p>
          <div class="selection-summary"><strong>首次启动生成世界</strong><span>每个游戏副本独立生成；种子留空时每局随机。</span></div>
        </div>

        <button type="button" class="advanced-toggle" @click="settingsOpen = !settingsOpen">{{ settingsOpen ? '−' : '＋' }} 服务端设置</button>
        <div v-if="settingsOpen" class="advanced-panel settings-panel"><ServerSettingsFields v-if="mode === 'upload'" v-model="uploadSettings" /><ServerSettingsFields v-else v-model="generatedSettings" world-generation /></div>
        <button type="button" class="advanced-toggle" @click="artifactAdvanced = !artifactAdvanced">{{ artifactAdvanced ? '−' : '＋' }} 高级 Paper 制品设置</button>
        <div v-if="artifactAdvanced" class="advanced-panel"><label class="field"><span>固定 Paper build <small>留空自动选择稳定版</small></span><input v-model="paperBuild" placeholder="例如 497" /></label><label class="field"><span>Paper HTTPS URL</span><input v-model="paperUrl" placeholder="https://…/paper.jar" /></label><label class="field"><span>SHA-256</span><input v-model="paperSha256" maxlength="64" placeholder="64 位校验值" /></label></div>

        <div v-if="busy" class="upload-progress"><div><span>{{ phase === 'uploading' ? '正在上传' : phase === 'validating' ? '服务器正在解压并校验' : '正在创建模板' }}</span><strong>{{ phase === 'uploading' ? `${Math.round(progress * 100)}%` : '请稍候' }}</strong></div><div class="progress-track" :class="{ indeterminate: phase !== 'uploading' }"><span :style="{ width: `${progress * 100}%` }" /></div></div>
        <div v-if="visibleError" :ref="bindErrorBanner" role="alert" class="inline-error">
          <strong v-if="visibleErrorTitle" class="inline-error-title">{{ visibleErrorTitle }}</strong>
          <span>{{ visibleError }}</span>
        </div>
        <div class="dialog-actions"><button class="button ghost" :disabled="phase === 'validating' || phase === 'creating'" @click="cancel">{{ phase === 'uploading' ? '取消上传' : '取消' }}</button><button class="button primary" :disabled="busy || (mode === 'upload' ? !mapFile || !mapName.trim() || hasPrecheckError : !generatedName.trim() || !mcVersion.trim())" @click="submit">{{ busy ? '处理中…' : mode === 'upload' ? '上传并导入' : '创建模板' }}</button></div>
      </section>
    </div>
  </Teleport>
</template>

<style scoped>
.mode-tabs { display: grid; grid-template-columns: 1fr 1fr; border-bottom: 1px solid var(--line); margin: 6px 0 18px; }
.mode-tabs button { min-height: 42px; border: 0; border-bottom: 2px solid transparent; background: transparent; color: var(--muted); font: inherit; font-weight: 700; cursor: pointer; }
.mode-tabs button.active { border-color: var(--accent); color: var(--text); }
.mode-tabs button:disabled { cursor: not-allowed; opacity: .6; }
.mode-panel, .generated-fields { display: grid; gap: 16px; }
.generated-fields { grid-template-columns: repeat(2, minmax(0, 1fr)); }
.generated-fields .selection-summary, .generated-fields .field-note { grid-column: 1 / -1; }
.settings-panel { max-height: 46vh; overflow: auto; }
.field-note { margin: -8px 0 0; color: var(--muted); font-size: .85rem; }
@media (max-width: 640px) { .generated-fields { grid-template-columns: 1fr; } }
</style>
