<script setup lang="ts">
import { ref, watch } from 'vue'

import { api } from '../api/client'
import type { MapRecord, MapUploadResult } from '../api/types'
import { useMapUploadDialog } from '../composables/useMapUploadDialog'
import { formatBytes } from '../utils/format'
import MapRequirements from './MapRequirements.vue'

const props = defineProps<{ open: boolean; map: MapRecord | null }>()
const emit = defineEmits<{ close: []; replaced: [result: MapUploadResult] }>()

const keepResourcePack = ref(true)
const {
  dragTarget, mapFile, resourcePack, resourcePackRequired, resourcePackPrompt,
  paperBuild, paperUrl, paperSha256, artifactAdvanced, progress, phase, busy,
  detectedMap, detectedPack, mapPrecheckError, packPrecheckError, hasPrecheckError,
  errorTitle, error, bindErrorBanner,
  reset, clearResourcePack, pickZip, dragOver, dragLeave, dropZip, submitUpload, cancel,
} = useMapUploadDialog({
  confirmLeave: '地图仍在上传，离开将取消本次更新。确定继续吗？',
  waitMessage: '服务器正在校验并覆盖地图文件，请等待操作完成后再离开。',
  failureMessage: '地图更新失败',
  importFailureMessage: '新地图文件无法导入',
  onClose: () => emit('close'),
  onUploaded: (result) => emit('replaced', result),
})

watch(() => props.open, (open) => {
  if (!open) return
  reset(props.map?.resource_pack)
  keepResourcePack.value = true
}, { immediate: true })

async function submit() {
  const map = props.map
  if (!map) return
  await submitUpload((files, onProgress) => api.replaceMap(map.map_id, {
    ...files, keepResourcePack: keepResourcePack.value,
  }, onProgress))
}
</script>

<template>
  <Teleport to="body">
    <div v-if="open && map" class="dialog-backdrop upload-backdrop" @click.self="cancel" @dragover="dragOver($event)" @drop="dropZip($event)">
      <section class="dialog-card upload-dialog" role="dialog" aria-modal="true" aria-labelledby="replace-map-title">
        <div class="eyebrow">Replace map files · Map #{{ map.map_id }}</div>
        <h2 id="replace-map-title">更新地图文件</h2>
        <p class="replace-notice">将覆盖 <strong>{{ map.name }}</strong> 的模板文件，保留名称、默认服务端设置与已有游戏，仅影响后续新创建的游戏。</p>

        <div class="mode-panel">
          <MapRequirements compact />
          <div class="upload-grid">
            <label class="drop-zone" :class="{ 'drag-active': dragTarget === 'map', 'drop-invalid': Boolean(mapPrecheckError) }"
              @dragover.stop="dragOver($event, 'map')" @dragleave="dragLeave" @drop.stop="dropZip($event, 'map')">
              <input type="file" accept=".zip,application/zip" aria-label="选择新地图 ZIP" :disabled="busy" @change="pickZip($event, 'map')" />
              <span class="drop-icon" aria-hidden="true">⇧</span>
              <strong>{{ mapFile?.name ?? '拖入新的地图 ZIP，或点击选择' }}</strong>
              <small>{{ mapFile ? formatBytes(mapFile.size) : '必须包含 level.dat，最大 2 GiB' }}</small>
            </label>
            <div class="form-stack">
              <div class="selection-summary"><strong>{{ map.name }}</strong><span>覆盖后保留原地图名称与设置</span></div>
              <div class="selection-summary" :class="{ 'summary-invalid': Boolean(mapPrecheckError) }">
                <strong>{{ mapPrecheckError ? '新地图预检未通过' : detectedMap?.mcVersion ? `新版本 MC ${detectedMap.mcVersion} · Java ${detectedMap.javaMajor}` : `当前版本 MC ${map.mc_version}` }}</strong>
                <span>{{ mapPrecheckError ? '请查看下方诊断原因并更换有效的地图 ZIP' : detectedMap?.mcVersion ? `原版本 MC ${map.mc_version} · 已通过预检` : '前端预检 ZIP 结构与新 level.dat 版本' }}</span>
              </div>
            </div>
          </div>

          <section class="resource-pack-picker" :class="{ 'drag-active': dragTarget === 'resourcePack', 'drop-invalid': Boolean(packPrecheckError) }"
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
                <div><strong>{{ resourcePack.name }}</strong><small>{{ formatBytes(resourcePack.size) }}{{ detectedPack?.packFormat ? ` · pack_format ${detectedPack.packFormat}` : '' }} · 上限 250 MiB</small></div>
                <button type="button" aria-label="移除资源包" :disabled="busy" @click="clearResourcePack">×</button>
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
        <div v-if="error" :ref="bindErrorBanner" role="alert" class="inline-error">
          <strong v-if="errorTitle" class="inline-error-title">{{ errorTitle }}</strong>
          <span>{{ error }}</span>
        </div>
        <div class="dialog-actions">
          <button class="button ghost" :disabled="phase === 'validating'" @click="cancel">{{ phase === 'uploading' ? '取消上传' : '取消' }}</button>
          <button class="button primary" :disabled="busy || !mapFile || hasPrecheckError" @click="submit">{{ busy ? '处理中…' : '上传并覆盖' }}</button>
        </div>
      </section>
    </div>
  </Teleport>
</template>

<style scoped>
.replace-notice { margin: 0 0 14px; color: var(--muted); font-size: .92rem; line-height: 1.5; }
.mode-panel { display: grid; gap: 16px; }
</style>
