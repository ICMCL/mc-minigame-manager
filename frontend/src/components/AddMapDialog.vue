<script setup lang="ts">
import { computed, ref, watch } from 'vue'

import { api, ApiError } from '../api/client'
import type { CoreVersion, ServerSettings } from '../api/types'
import { useMapUploadDialog } from '../composables/useMapUploadDialog'
import { formatBytes } from '../utils/format'
import { mcVersionAtLeast } from '../utils/mcVersion'
import ServerSettingsFields from './ServerSettingsFields.vue'

const props = defineProps<{ open: boolean }>()
const emit = defineEmits<{ close: []; added: [mapId: number] }>()

const mode = ref<'upload' | 'generated'>('upload')
const mapName = ref('')
const mapDescription = ref('')
const guideOpen = ref(false)
const {
  dragTarget, mapFile, resourcePack, resourcePackRequired, resourcePackPrompt,
  progress, phase, busy,
  detectedMap, detectedPack, mapPrecheckError, packPrecheckError, hasPrecheckError,
  actionErrorTitle, actionError, errorTitle, error, bindErrorBanner,
  reset, clearResourcePack, pickZip, dragOver, dragLeave, dropZip,
  submitUpload, cancel, setActionError, notifyFailure,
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
const generatedDescription = ref('')
const mcVersion = ref('')
const versions = ref<CoreVersion[]>([])
const versionsUnavailable = ref(false)
let versionLoadSeq = 0
const settingsOpen = ref(false)
const uploadSettings = ref<ServerSettings>(emptySettings())
const generatedSettings = ref<ServerSettings>(emptySettings())

const worldTypePresets = [
  { value: '', label: '标准世界 (默认)' },
  { value: 'minecraft:flat', label: '超平坦 (Flat)' },
  { value: 'minecraft:large_biomes', label: '巨型生物群系' },
  { value: 'minecraft:amplified', label: '放大化世界' },
]

const visibleError = computed(() => (mode.value === 'upload' ? error.value : actionError.value))
const visibleErrorTitle = computed(() => (mode.value === 'upload' ? errorTitle.value : actionErrorTitle.value))

function emptySettings(): ServerSettings {
  return { custom: {} }
}

function countCustomSettings(settings: ServerSettings, excludeWorldGen = false): number {
  let count = Object.keys(settings.custom ?? {}).length
  for (const [key, value] of Object.entries(settings)) {
    if (key === 'custom' || value == null || value === '') continue
    if (excludeWorldGen && ['level_seed', 'level_type', 'generate_structures'].includes(key)) continue
    count += 1
  }
  return count
}

const activeOverrideCount = computed(() =>
  mode.value === 'upload'
    ? countCustomSettings(uploadSettings.value)
    : countCustomSettings(generatedSettings.value, true),
)

function generateRandomSeed() {
  let hi: number
  let lo: number
  if (typeof globalThis.crypto?.getRandomValues === 'function') {
    const bytes = new Uint32Array(2)
    globalThis.crypto.getRandomValues(bytes)
    hi = bytes[0]!
    lo = bytes[1]!
  } else {
    hi = Math.floor(Math.random() * 1e9)
    lo = Math.floor(Math.random() * 1e6)
  }
  const seed = String(hi * 1_000_000 + (lo % 1_000_000))
  generatedSettings.value = { ...generatedSettings.value, level_seed: seed }
}

function setGeneratedField<K extends 'level_seed' | 'level_type' | 'generate_structures'>(
  key: K,
  value: ServerSettings[K] | '',
) {
  generatedSettings.value = {
    ...generatedSettings.value,
    [key]: value === '' ? null : value,
  }
}

function switchMode(next: 'upload' | 'generated') {
  if (busy.value || mode.value === next) return
  setActionError('')
  mode.value = next
}

watch(() => props.open, async (open) => {
  const seq = ++versionLoadSeq
  if (!open) return
  mode.value = 'upload'
  guideOpen.value = false
  reset()
  mapName.value = ''
  mapDescription.value = ''
  generatedName.value = ''
  generatedDescription.value = ''
  mcVersion.value = ''
  settingsOpen.value = false
  uploadSettings.value = emptySettings()
  generatedSettings.value = emptySettings()
  versionsUnavailable.value = false
  try {
    const loaded = await api.coreVersions()
    if (seq !== versionLoadSeq || !props.open) return
    versions.value = loaded
    if (!mcVersion.value.trim()) mcVersion.value = loaded[0]?.version ?? ''
  } catch {
    try {
      const paper = await api.paperVersions()
      if (seq !== versionLoadSeq || !props.open) return
      versions.value = paper.map((item) => ({
        version: item.version,
        java_major: item.java_major,
        paper_supported: true,
        fabric_supported: mcVersionAtLeast(item.version, [1, 14, 0]),
      }))
      if (!mcVersion.value.trim()) mcVersion.value = versions.value[0]?.version ?? ''
    } catch {
      if (seq !== versionLoadSeq || !props.open) return
      versions.value = []
      versionsUnavailable.value = true
    }
  }
})

async function submitGenerated() {
  if (!generatedName.value.trim() || !mcVersion.value.trim()) return
  setActionError('')
  phase.value = 'creating'
  try {
    const result = await api.generateMap({
      name: generatedName.value.trim(),
      description: generatedDescription.value.trim() || undefined,
      mc_version: mcVersion.value.trim(),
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
      ...files,
      name,
      description: mapDescription.value.trim() || undefined,
      serverSettings: uploadSettings.value,
    }, onProgress))
  } else {
    await submitGenerated()
  }
}
</script>

<template>
  <Teleport to="body">
    <div v-if="open" class="dialog-backdrop upload-backdrop" @click.self="cancel" @dragover="dragOver($event)" @drop="dropZip($event)">
      <section class="dialog-card map-dialog" role="dialog" aria-modal="true" aria-labelledby="add-map-title">
        <header class="modal-head">
          <div class="modal-title-row">
            <h2 id="add-map-title">添加地图模板</h2>
            <div class="modal-head-actions">
              <button
                v-if="mode === 'upload'"
                type="button"
                class="pill-link"
                :class="{ active: guideOpen }"
                @click="guideOpen = !guideOpen"
              >
                ⓘ 格式说明
              </button>
              <button type="button" class="close-btn" aria-label="关闭弹窗" :disabled="phase === 'validating' || phase === 'creating'" @click="cancel">×</button>
            </div>
          </div>
          <div class="segmented mode-segmented" role="tablist" aria-label="地图来源">
            <button type="button" role="tab" :aria-selected="mode === 'upload'" :class="{ active: mode === 'upload' }" :disabled="busy" @click="switchMode('upload')">上传世界存档</button>
            <button type="button" role="tab" :aria-selected="mode === 'generated'" :class="{ active: mode === 'generated' }" :disabled="busy" @click="switchMode('generated')">自然生成模板</button>
          </div>
        </header>

        <div class="modal-body">
          <div v-if="mode === 'upload'" role="tabpanel" class="mode-panel">
            <div v-if="guideOpen" class="compact-guide">
              <span>• 仅支持 Java 版世界 ZIP（含 <code>level.dat</code>），总大小上限 2 GiB</span>
              <span>• 自动从 <code>level.dat</code> 识别 MC 版本与所需 Java；支持同时开 Paper 或 Fabric 局</span>
              <span>• 可附带单个客户端资源包 ZIP（≤ 250 MiB），自动托管下发</span>
            </div>

            <div class="upload-hero upload-grid">
              <label
                class="drop-zone map-drop"
                :class="{
                  'has-file': Boolean(mapFile),
                  'drag-active': dragTarget === 'map',
                  'drop-invalid': Boolean(mapPrecheckError),
                }"
                @dragover.stop="dragOver($event, 'map')"
                @dragleave="dragLeave"
                @drop.stop="dropZip($event, 'map')"
              >
                <input type="file" accept=".zip,application/zip" aria-label="选择地图 ZIP" :disabled="busy" @change="pickZip($event, 'map')" />
                <template v-if="!mapFile">
                  <span class="drop-icon" aria-hidden="true">⇧</span>
                  <strong>拖入 Java 版地图 ZIP</strong>
                  <small>或点击选择 · 自动识别版本 · ≤ 2 GiB</small>
                </template>
                <template v-else>
                  <div class="file-badge">▣</div>
                  <strong class="picked-name" :title="mapFile.name">{{ mapFile.name }}</strong>
                  <small>{{ formatBytes(mapFile.size) }} · 点击或拖入更换</small>
                  <div class="selection-summary inline-chip" :class="{ 'summary-invalid': Boolean(mapPrecheckError) }">
                    <strong>{{ mapPrecheckError ? '预检未通过' : detectedMap?.mcVersion ? `Minecraft ${detectedMap.mcVersion} · Java ${detectedMap.javaMajor}` : '版本自动识别' }}</strong>
                  </div>
                </template>
              </label>

              <div class="upload-meta-col">
                <label class="field compact-field">
                  <span>地图名称</span>
                  <input v-model="mapName" maxlength="255" required placeholder="例如：起床战争 · 空中堡垒" :disabled="busy" />
                </label>

                <label class="field compact-field desc-field">
                  <span>地图简介 / 备注 <small>可选</small></span>
                  <textarea v-model="mapDescription" maxlength="2000" placeholder="例如：4~8 人团队对抗，开局请先分配队伍" :disabled="busy" />
                </label>
              </div>
            </div>

            <section
              class="resource-pack-picker compact-pack"
              :class="{ 'drag-active': dragTarget === 'resourcePack', 'drop-invalid': Boolean(packPrecheckError), expanded: Boolean(resourcePack) }"
              @dragover.stop="dragOver($event, 'resourcePack')"
              @dragleave="dragLeave"
              @drop.stop="dropZip($event, 'resourcePack')"
            >
              <div class="pack-bar">
                <div class="pack-bar-label">
                  <span class="pack-glyph">▣</span>
                  <div>
                    <strong>玩家资源包 <small>可选 · 上限 250 MiB</small></strong>
                    <span v-if="!resourcePack" class="pack-hint">拖入资源包 ZIP 或点击右侧选择（优先于存档内 resources.zip）</span>
                  </div>
                </div>
                <label class="button ghost small resource-pack-file">
                  <input type="file" accept=".zip,application/zip" :disabled="busy" @change="pickZip($event, 'resourcePack')" />
                  {{ resourcePack ? '更换' : '选择文件' }}
                </label>
              </div>
              <div v-if="resourcePack" class="resource-pack-options">
                <div class="selected-pack">
                  <div>
                    <strong>{{ resourcePack.name }}</strong>
                    <small>{{ formatBytes(resourcePack.size) }}{{ detectedPack?.packFormat ? ` · pack_format ${detectedPack.packFormat}` : '' }}</small>
                  </div>
                  <button type="button" class="remove-pack-btn" aria-label="移除资源包" :disabled="busy" @click="clearResourcePack">×</button>
                </div>
                <div class="pack-controls">
                  <label class="check-inline">
                    <input v-model="resourcePackRequired" type="checkbox" />
                    <span>强制玩家接受资源包</span>
                  </label>
                  <input v-model="resourcePackPrompt" class="pack-prompt-input" maxlength="256" placeholder="可选：玩家进服时的下载提示语" />
                </div>
              </div>
            </section>
          </div>

          <div v-else role="tabpanel" class="mode-panel generated-fields">
            <div class="two-col">
              <label class="field compact-field">
                <span>模板名称</span>
                <input v-model="generatedName" maxlength="255" placeholder="例如：随机速通世界" />
              </label>
              <label class="field compact-field">
                <span>Minecraft 版本</span>
                <select v-if="versions.length" v-model="mcVersion">
                  <option v-for="item in versions" :key="item.version" :value="item.version">
                    MC {{ item.version }} · Java {{ item.java_major }}{{ item.fabric_supported ? ' (Paper / Fabric)' : ' (Paper)' }}
                  </option>
                </select>
                <input v-else v-model="mcVersion" placeholder="例如 1.21.11" />
              </label>
            </div>
            <p v-if="versionsUnavailable" class="field-note">版本目录暂时不可用，请手工填写版本号。</p>

            <label class="field compact-field">
              <span>地图简介 / 备注 <small>可选</small></span>
              <textarea v-model="generatedDescription" rows="2" maxlength="2000" placeholder="例如：原版生存开荒或速通练习模板" :disabled="busy" />
            </label>

            <div class="world-gen-card">
              <div class="card-kicker">世界生成参数 · 创建游戏首次启动时生成</div>
              <div class="seed-row">
                <label class="field compact-field seed-input">
                  <span>世界种子 <small>留空则每局随机</small></span>
                  <input :value="generatedSettings.level_seed ?? ''" maxlength="128" placeholder="留空随机生成" @input="setGeneratedField('level_seed', ($event.target as HTMLInputElement).value)" />
                </label>
                <button type="button" class="button ghost small seed-btn" @click="generateRandomSeed">🎲 随机种子</button>
              </div>
              <div class="two-col">
                <label class="field compact-field">
                  <span>世界类型</span>
                  <select :value="generatedSettings.level_type ?? ''" @change="setGeneratedField('level_type', ($event.target as HTMLSelectElement).value)">
                    <option v-for="preset in worldTypePresets" :key="preset.value" :value="preset.value">{{ preset.label }}</option>
                  </select>
                </label>
                <div class="struct-toggle">
                  <span>生成建筑结构</span>
                  <div class="tri-pills-inline" role="group" aria-label="生成建筑结构">
                    <button type="button" :class="{ active: generatedSettings.generate_structures == null }" @click="setGeneratedField('generate_structures', null)">默认</button>
                    <button type="button" :class="{ active: generatedSettings.generate_structures === true }" @click="setGeneratedField('generate_structures', true)">生成</button>
                    <button type="button" :class="{ active: generatedSettings.generate_structures === false }" @click="setGeneratedField('generate_structures', false)">关闭</button>
                  </div>
                </div>
              </div>
            </div>
          </div>

          <section class="accordion-card">
            <button type="button" class="accordion-head" @click="settingsOpen = !settingsOpen">
              <span><strong>默认游戏规则</strong><small>作为创建游戏时的初始 server.properties</small></span>
              <span class="accordion-badge" :class="{ filled: activeOverrideCount > 0 }">
                {{ activeOverrideCount > 0 ? `已自定义 ${activeOverrideCount} 项` : '默认' }} {{ settingsOpen ? '▴' : '▾' }}
              </span>
            </button>
            <div v-if="settingsOpen" class="accordion-body">
              <ServerSettingsFields v-if="mode === 'upload'" v-model="uploadSettings" />
              <ServerSettingsFields v-else v-model="generatedSettings" />
            </div>
          </section>

          <div v-if="busy" class="upload-progress">
            <div>
              <span>{{ phase === 'uploading' ? '正在分片上传' : phase === 'validating' ? '服务器正在解压并校验' : '正在创建模板' }}</span>
              <strong>{{ phase === 'uploading' ? `${Math.round(progress * 100)}%` : '请稍候' }}</strong>
            </div>
            <div class="progress-track" :class="{ indeterminate: phase !== 'uploading' }">
              <span :style="{ width: `${progress * 100}%` }" />
            </div>
          </div>

          <div v-if="visibleError" :ref="bindErrorBanner" role="alert" class="inline-error">
            <strong v-if="visibleErrorTitle" class="inline-error-title">{{ visibleErrorTitle }}</strong>
            <span>{{ visibleError }}</span>
          </div>
        </div>

        <footer class="modal-foot dialog-actions">
          <button class="button ghost" :disabled="phase === 'validating' || phase === 'creating'" @click="cancel">{{ phase === 'uploading' ? '取消上传' : '取消' }}</button>
          <button
            class="button primary"
            :disabled="busy || (mode === 'upload' ? !mapFile || !mapName.trim() || hasPrecheckError : !generatedName.trim() || !mcVersion.trim())"
            @click="submit"
          >
            {{ busy ? '处理中…' : mode === 'upload' ? '上传并导入' : '创建模板' }}
          </button>
        </footer>
      </section>
    </div>
  </Teleport>
</template>

<style scoped>
.map-dialog { width: min(680px, 100%); max-height: calc(100vh - 36px); padding: 0; display: flex; flex-direction: column; overflow: hidden; }
.modal-head { flex-shrink: 0; padding: 16px 24px 14px; border-bottom: 1px solid var(--line); background: #fff; }
.modal-title-row { display: flex; align-items: center; justify-content: space-between; gap: 12px; margin-bottom: 12px; }
.modal-title-row h2 { margin: 0; font-size: 1.2rem; }
.modal-head-actions { display: flex; align-items: center; gap: 8px; }
.pill-link { border: 1px solid var(--line); background: #f6f8f4; color: var(--muted); border-radius: 16px; padding: 5px 11px; font-size: .7rem; font-weight: 700; cursor: pointer; }
.pill-link.active, .pill-link:hover { border-color: var(--green); color: var(--green); background: #edf4ec; }
.mode-segmented { display: grid; grid-template-columns: 1fr 1fr; }
.mode-segmented button { padding: 9px 14px; font-size: .78rem; }

.modal-body { flex: 1 1 auto; min-height: 0; padding: 18px 24px 20px; overflow-y: auto; display: block; }
.modal-body > * + * { margin-top: 14px; }
.mode-panel { display: grid; grid-template-columns: minmax(0, 1fr); gap: 14px; }
.map-dialog .upload-hero { display: grid; grid-template-columns: minmax(0, 0.9fr) minmax(0, 1.1fr); gap: 14px; align-items: stretch; }
.upload-meta-col { display: flex; flex-direction: column; gap: 10px; min-width: 0; min-height: 0; }
.compact-guide { display: grid; gap: 5px; padding: 11px 14px; border-radius: 9px; background: #eef4eb; border: 1px solid #d5e2d0; font-size: .72rem; color: #304735; }
.compact-field { margin: 0; }
.desc-field { flex: 1 1 auto; display: flex; flex-direction: column; gap: 7px; min-height: 0; }
.compact-field textarea { width: 100%; border: 1px solid #d5ddd2; background: #fff; border-radius: 7px; padding: 10px 12px; color: var(--ink); outline: none; resize: vertical; min-height: 84px; line-height: 1.5; }
.desc-field textarea { flex: 1 1 auto; height: 100%; resize: none; }
.compact-field textarea:focus { border-color: #5f876a; box-shadow: 0 0 0 3px rgba(49, 112, 69, .08); }

.map-dialog .map-drop { width: 100%; min-height: 184px; height: 100%; padding: 18px 16px; border: 1.5px dashed #b7c8b6; border-radius: 11px; background: #f6f9f4; position: relative; transition: border-color .18s, background .18s; display: flex; flex-direction: column; align-items: center; justify-content: center; text-align: center; gap: 4px; }
.map-dialog .map-drop.has-file { background: #fff; border-style: solid; border-color: #c5d5c1; }
.map-drop input { display: block; position: absolute; width: 1px; height: 1px; clip-path: inset(50%); }
.map-drop .drop-icon { font-size: 1.55rem; margin-bottom: 4px; line-height: 1; }
.map-drop strong { font-size: .84rem; }
.file-badge { width: 38px; height: 38px; border-radius: 8px; background: #e3eee0; color: var(--green); display: grid; place-items: center; font-size: 1.05rem; margin-bottom: 2px; }
.picked-name { max-width: 100%; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.inline-chip { margin-top: 6px; padding: 5px 10px; border-radius: 6px; max-width: 100%; }
.inline-chip strong { font-size: .7rem; color: var(--green-dark); }

.map-dialog .compact-pack { margin: 0; border: 1px dashed #c4d0c1; border-radius: 10px; padding: 11px 14px; background: #f8faf6; display: grid; gap: 10px; }
.map-dialog .compact-pack.expanded { border-style: solid; background: #fff; }
.pack-bar { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
.pack-bar-label { display: flex; align-items: center; gap: 10px; min-width: 0; }
.pack-glyph { color: var(--green); font-size: 1rem; flex-shrink: 0; }
.pack-bar-label strong { display: block; font-size: .76rem; }
.pack-bar-label small { font-weight: 400; color: var(--muted); margin-left: 4px; }
.pack-hint { display: block; font-size: .67rem; color: var(--muted); margin-top: 2px; }
.resource-pack-file { position: relative; overflow: hidden; flex-shrink: 0; }
.resource-pack-file input { position: absolute; inset: 0; opacity: 0; cursor: pointer; }
.resource-pack-options { display: grid; gap: 10px; margin-top: 0; padding-top: 10px; border-top: 1px solid #edf0ea; }
.selected-pack { display: flex; align-items: center; justify-content: space-between; gap: 10px; padding: 8px 10px; border-radius: 7px; background: #f3f6f0; border: 0; }
.selected-pack strong { display: block; font-size: .76rem; }
.selected-pack small { color: var(--muted); font-size: .67rem; }
.remove-pack-btn { width: 28px; height: 28px; border: 0; border-radius: 6px; background: transparent; color: var(--danger); font-size: 1.1rem; cursor: pointer; margin-left: auto; }
.pack-controls { display: grid; grid-template-columns: auto 1fr; align-items: center; gap: 12px; }
.check-inline { display: inline-flex; align-items: center; gap: 7px; font-size: .74rem; font-weight: 600; cursor: pointer; white-space: nowrap; }
.pack-prompt-input { height: 34px; border: 1px solid #d5ddd2; border-radius: 7px; padding: 0 10px; font-size: .74rem; }

.two-col { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; }
.world-gen-card { background: #f4f7f1; border: 1px solid #dce5d8; border-radius: 10px; padding: 14px; display: grid; gap: 12px; }
.card-kicker { font: 600 .66rem "DM Mono"; letter-spacing: .06em; color: var(--green); text-transform: uppercase; }
.seed-row { display: grid; grid-template-columns: 1fr auto; gap: 8px; align-items: end; }
.seed-btn { height: 43px; white-space: nowrap; }
.struct-toggle { display: grid; gap: 7px; }
.struct-toggle > span { font-size: .7rem; font-weight: 700; }
.tri-pills-inline { display: grid; grid-template-columns: repeat(3, 1fr); gap: 3px; padding: 3px; height: 43px; background: #e5eae2; border-radius: 7px; }
.tri-pills-inline button { border: 0; background: transparent; border-radius: 5px; color: var(--muted); font-size: .72rem; font-weight: 600; cursor: pointer; }
.tri-pills-inline button.active { background: #fff; color: var(--green-dark); font-weight: 700; box-shadow: 0 1px 4px rgba(23, 39, 29, .1); }

.accordion-card { border: 1px solid var(--line); border-radius: 10px; background: #fff; }
.accordion-head { width: 100%; border: 0; border-radius: 9px; background: #f8faf6; padding: 12px 14px; display: flex; align-items: center; justify-content: space-between; gap: 12px; cursor: pointer; text-align: left; }
.accordion-head strong { display: block; font-size: .78rem; color: var(--ink); }
.accordion-head small { display: block; font-size: .67rem; color: var(--muted); margin-top: 2px; }
.accordion-badge { font-size: .68rem; font-weight: 700; color: var(--muted); background: #eaece7; padding: 4px 9px; border-radius: 12px; white-space: nowrap; }
.accordion-badge.filled { background: #e1efe0; color: var(--green-dark); }
.accordion-body { padding: 14px; border-top: 1px solid var(--line); }

.field-note { margin: -4px 0 0; color: var(--muted); font-size: .74rem; }
.modal-foot { flex-shrink: 0; margin-top: 0; padding: 14px 24px 16px; border-top: 1px solid var(--line); background: #fff; }
@media (max-width: 640px) { .map-dialog .upload-hero, .two-col, .pack-controls { grid-template-columns: 1fr; } .map-dialog .map-drop { min-height: 120px; } }
</style>
