<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { RouterLink } from 'vue-router'

import { api, ApiError } from '../api/client'
import type {
  AddonRecord,
  GameAddonConfig,
  ManagedAddonCatalogItem,
  MapRecord,
  ServerCore,
  ServerSettings,
} from '../api/types'
import { useTaskStore } from '../stores/tasks'
import { mcVersionAtLeast } from '../utils/mcVersion'
import ServerSettingsFields from './ServerSettingsFields.vue'

const props = defineProps<{ open: boolean; maps: MapRecord[]; initialMapId?: number }>()
const emit = defineEmits<{ close: []; created: [gameId: number] }>()

const tasks = useTaskStore()
const mapId = ref<number | null>(null)
const name = ref('')
const serverCore = ref<ServerCore>('paper')
const busy = ref(false)
const error = ref('')
const settingsOpen = ref(false)
const serverSettings = ref<ServerSettings>({ custom: {} })
const connectionThrottle = ref<number | string>(0)
const maxConnectionThrottle = 2_147_483_647

const catalog = ref<ManagedAddonCatalogItem[]>([])
const customAddons = ref<AddonRecord[]>([])
const selectedManaged = ref<string[]>([])
const selectedCustomIds = ref<number[]>([])
const voiceEnabled = ref(false)
const recordingEnabled = ref(false)
const memoryOverride = ref('')
const loadingAddons = ref(false)
let addonsLoadSeq = 0

const selectedMap = computed(() => props.maps.find((map) => map.map_id === mapId.value))
const fabricSupported = computed(() => mcVersionAtLeast(selectedMap.value?.mc_version, [1, 14, 0]))
const recordingSupported = computed(
  () => serverCore.value === 'fabric' && mcVersionAtLeast(selectedMap.value?.mc_version, [1, 17, 1]),
)
const voiceSupported = computed(() => mcVersionAtLeast(selectedMap.value?.mc_version, [1, 16, 5]))
const optimizationItems = computed(() =>
  catalog.value.filter((item) => item.category === 'optimization' || item.category === 'utility'),
)

function copyMapSettings() {
  const defaults = selectedMap.value?.server_settings
  serverSettings.value = { ...defaults, custom: { ...defaults?.custom } }
}

async function loadAddonOptions() {
  const map = selectedMap.value
  if (!map || !props.open) return
  const core = serverCore.value
  const seq = ++addonsLoadSeq
  loadingAddons.value = true
  try {
    const [cat, custom] = await Promise.all([
      api.addonsCatalog(core, map.mc_version, map.source_type),
      api.addons(core),
    ])
    if (seq !== addonsLoadSeq) return
    catalog.value = cat
    customAddons.value = custom
    selectedManaged.value = cat
      .filter((item) => item.available && item.default_enabled)
      .map((item) => item.key)
    selectedCustomIds.value = custom
      .filter((item) => item.default_enabled)
      .map((item) => item.addon_id)
  } catch {
    if (seq !== addonsLoadSeq) return
    catalog.value = []
    customAddons.value = []
    selectedManaged.value = []
    selectedCustomIds.value = []
  } finally {
    if (seq === addonsLoadSeq) loadingAddons.value = false
  }
  if (!recordingSupported.value) recordingEnabled.value = false
  if (!voiceSupported.value) voiceEnabled.value = false
}

watch(() => props.open, (open) => {
  if (!open) {
    addonsLoadSeq += 1
    return
  }
  mapId.value = props.initialMapId ?? props.maps[0]?.map_id ?? null
  name.value = ''
  const initialMap = props.maps.find((m) => m.map_id === mapId.value)
  serverCore.value = initialMap?.paper_build === 'auto' && mcVersionAtLeast(initialMap.mc_version, [1, 14, 0])
    ? 'fabric'
    : 'paper'
  error.value = ''
  settingsOpen.value = false
  connectionThrottle.value = 0
  voiceEnabled.value = false
  recordingEnabled.value = false
  memoryOverride.value = ''
  copyMapSettings()
  void loadAddonOptions()
})

watch(mapId, () => {
  if (!props.open) return
  copyMapSettings()
  if (serverCore.value === 'fabric' && !fabricSupported.value) {
    serverCore.value = 'paper'
    return
  }
  void loadAddonOptions()
})

watch(serverCore, () => {
  if (!props.open) return
  if (serverCore.value !== 'fabric') recordingEnabled.value = false
  void loadAddonOptions()
})

function toggleManaged(key: string) {
  selectedManaged.value = selectedManaged.value.includes(key)
    ? selectedManaged.value.filter((item) => item !== key)
    : [...selectedManaged.value, key]
}

function toggleCustom(addonId: number) {
  selectedCustomIds.value = selectedCustomIds.value.includes(addonId)
    ? selectedCustomIds.value.filter((item) => item !== addonId)
    : [...selectedCustomIds.value, addonId]
}

function hasAddonSelection(): boolean {
  return (
    serverCore.value !== 'paper'
    || selectedManaged.value.length > 0
    || selectedCustomIds.value.length > 0
    || voiceEnabled.value
    || recordingEnabled.value
    || Boolean(memoryOverride.value.trim())
  )
}

async function submit(autoStart: boolean) {
  if (!mapId.value || busy.value) return
  const throttle = Number(connectionThrottle.value)
  if (serverCore.value === 'paper' && (!Number.isInteger(throttle) || throttle < 0 || throttle > maxConnectionThrottle)) {
    settingsOpen.value = true
    error.value = `连接限流必须是 0 到 ${maxConnectionThrottle} 之间的整数毫秒数`
    return
  }
  busy.value = true
  error.value = ''
  try {
    const settingsPayload = serverCore.value === 'paper'
      ? { ...serverSettings.value, connection_throttle: throttle }
      : { ...serverSettings.value }

    const addonConfig: GameAddonConfig = {
      managed_addons: selectedManaged.value,
      custom_addon_ids: selectedCustomIds.value,
      voice_enabled: voiceEnabled.value,
      voice_broadcast_range: 128,
      recording_enabled: recordingEnabled.value,
      recording_chunks: [],
      memory_override: memoryOverride.value.trim() || null,
    }

    const accepted = hasAddonSelection() || autoStart
      ? await api.createGame(
        mapId.value,
        name.value.trim() || undefined,
        settingsPayload,
        {
          serverCore: serverCore.value,
          addonConfig,
          autoStart,
        },
      )
      : await api.createGame(
        mapId.value,
        name.value.trim() || undefined,
        settingsPayload,
      )
    tasks.track(accepted)
    if (accepted.game_id != null) emit('created', accepted.game_id)
  } catch (reason) {
    error.value = reason instanceof ApiError ? reason.message : '创建游戏失败'
  } finally {
    busy.value = false
  }
}
function close() { if (!busy.value) emit('close') }
</script>

<template>
  <Teleport to="body">
    <div v-if="open" class="dialog-backdrop" @click.self="close">
      <section class="dialog-card create-dialog" role="dialog" aria-modal="true">
        <header class="create-head">
          <div>
            <div class="eyebrow">Create game</div>
            <h2>从地图创建游戏</h2>
          </div>
          <button type="button" class="close-btn" aria-label="关闭弹窗" :disabled="busy" @click="close">×</button>
        </header>

        <div class="create-body">
          <div class="two-col">
            <label class="field compact-field">
              <span>来源地图</span>
              <select v-model="mapId">
                <option v-for="map in maps" :key="map.map_id" :value="map.map_id">
                  {{ map.name }} · #{{ map.map_id }} · MC {{ map.mc_version }}
                </option>
              </select>
            </label>
            <label class="field compact-field">
              <span>游戏名称 <small>可选</small></span>
              <input v-model="name" maxlength="255" :placeholder="selectedMap?.name ?? '本局名称'" />
            </label>
          </div>

          <section class="core-section">
            <div class="section-label"><span>服务端核心</span><small>创建后锁定，防止世界目录结构冲突</small></div>
            <div class="core-cards" role="radiogroup" aria-label="服务端核心">
              <button
                type="button"
                class="core-card"
                data-core="paper"
                :class="{ active: serverCore === 'paper' }"
                @click="serverCore = 'paper'"
              >
                <div class="core-card-head"><strong>Paper</strong><span class="core-tag">插件生态</span></div>
                <small>适合依赖 Bukkit / Paper 插件的地图，支持跨版本与局内语音。</small>
              </button>
              <button
                type="button"
                class="core-card"
                data-core="fabric"
                :class="{ active: serverCore === 'fabric' }"
                :disabled="!fabricSupported"
                @click="serverCore = 'fabric'"
              >
                <div class="core-card-head"><strong>Fabric</strong><span class="core-tag fabric">录像 + 原版机制</span></div>
                <small v-if="fabricSupported">100% 忠实原版红石与命令方块，内置性能优化、服务端录像与语音。</small>
                <small v-else>当前地图版本 ({{ selectedMap?.mc_version }}) 低于 1.14，不支持官方 Fabric。</small>
              </button>
            </div>
          </section>

          <section class="features-section">
            <div class="section-label"><span>录像与局内语音</span><small>停服后可随时调整</small></div>
            <div class="feature-grid">
              <label class="feature-card" :class="{ active: voiceEnabled, disabled: !voiceSupported }">
                <input v-model="voiceEnabled" type="checkbox" :disabled="!voiceSupported" />
                <div>
                  <div class="feature-title">
                    <strong>🎙 局内语音 (Simple Voice Chat)</strong>
                    <span class="chip warn">需客户端</span>
                  </div>
                  <small>{{ voiceSupported ? '自动复用同端口 UDP，支持 3D 空间音频与群组语音。' : '需要 MC 1.16.5+' }}</small>
                </div>
              </label>

              <label class="feature-card" :class="{ active: recordingEnabled, disabled: !recordingSupported }">
                <input v-model="recordingEnabled" type="checkbox" :disabled="!recordingSupported" />
                <div>
                  <div class="feature-title">
                    <strong>⏺ 服务端全程录像 (ServerReplay)</strong>
                    <span class="chip server">纯服务端</span>
                  </div>
                  <small v-if="recordingSupported">
                    自动录制全员第一人称与热键栏，导出 Flashback 回放{{ voiceEnabled ? '（✓ 含语音音轨）' : '（含游戏音效）' }}。
                  </small>
                  <small v-else>{{ serverCore === 'fabric' ? '需要 MC 1.17.1+' : '仅 Fabric 核心支持服务端全程录像' }}</small>
                </div>
              </label>
            </div>
          </section>

          <section v-if="optimizationItems.length" class="addons-section">
            <div class="section-label">
              <span>{{ serverCore === 'fabric' ? 'Fabric 内置优化与工具' : 'Paper 内置工具插件' }}</span>
              <small>按 MC {{ selectedMap?.mc_version }} 自动拉取兼容版本</small>
            </div>
            <div class="addon-chips">
              <button
                v-for="item in optimizationItems"
                :key="item.key"
                type="button"
                class="addon-chip"
                :class="{ active: selectedManaged.includes(item.key), bundled: item.bundled_by_core }"
                :disabled="!item.available"
                :title="item.reason || item.description"
                @click="toggleManaged(item.key)"
              >
                <span class="chip-check">{{ item.bundled_by_core ? '✓' : selectedManaged.includes(item.key) ? '✓' : '+' }}</span>
                <span class="chip-name">{{ item.name }}</span>
                <span v-if="item.bundled_by_core" class="mini-tag">核心内置</span>
                <span v-else-if="item.recommended" class="mini-tag rec">推荐</span>
              </button>
            </div>
          </section>

          <section class="addons-section">
            <div class="section-label">
              <span>自定义{{ serverCore === 'fabric' ? ' Mod ' : '插件' }}库</span>
              <RouterLink class="manage-link" to="/runtime" @click="close">管理扩展库 / 联网搜索 ↗</RouterLink>
            </div>
            <div v-if="customAddons.length" class="addon-chips">
              <button
                v-for="addon in customAddons"
                :key="addon.addon_id"
                type="button"
                class="addon-chip"
                :class="{ active: selectedCustomIds.includes(addon.addon_id) }"
                @click="toggleCustom(addon.addon_id)"
              >
                <span class="chip-check">{{ selectedCustomIds.includes(addon.addon_id) ? '✓' : '+' }}</span>
                <span class="chip-name">{{ addon.name }}</span>
                <span v-if="addon.requires_client_mod" class="mini-tag warn">需客户端</span>
              </button>
            </div>
            <p v-else class="muted-note">暂无适配 {{ serverCore }} 的自定义扩展，可在「核心与扩展」页上传 JAR 或联网搜索 Modrinth 导入。</p>
          </section>

          <button type="button" class="advanced-toggle" @click="settingsOpen = !settingsOpen">
            {{ settingsOpen ? '−' : '＋' }} 游戏规则与容器设置
          </button>
          <div v-if="settingsOpen" class="advanced-panel game-settings">
            <fieldset v-if="serverCore === 'paper'" class="settings-group bukkit-settings">
              <legend>Bukkit 设置 · <code>bukkit.yml</code></legend>
              <label class="field">
                <span>连接限流（毫秒） <small>0 = 不限流；同一 IP 两次连接尝试之间的最短间隔</small></span>
                <input v-model.number="connectionThrottle" type="number" min="0" :max="maxConnectionThrottle" step="1" />
              </label>
            </fieldset>
            <fieldset class="settings-group">
              <legend>容器资源覆盖</legend>
              <label class="field">
                <span>容器内存限额 <small>留空自动分配（开启录像/C2ME 时默认升配至 4g，JVM 堆自动留白 20%）</small></span>
                <input v-model="memoryOverride" placeholder="例如 4g / 6g（留空自动）" />
              </label>
            </fieldset>
            <fieldset class="settings-group server-properties-settings">
              <legend>Minecraft 服务端设置 · <code>server.properties</code></legend>
              <ServerSettingsFields v-model="serverSettings" :world-generation="selectedMap?.source_type === 'generated'" />
            </fieldset>
          </div>
          <p v-if="error" class="inline-error">{{ error }}</p>
        </div>

        <footer class="create-foot dialog-actions">
          <button class="button ghost" :disabled="busy" @click="close">取消</button>
          <button class="button create-only" :disabled="!mapId || busy || loadingAddons" @click="submit(false)">{{ busy ? '创建中…' : '仅创建游戏' }}</button>
          <button class="button primary" :disabled="!mapId || busy || loadingAddons" @click="submit(true)">{{ busy ? '提交中…' : '▶ 创建并启动' }}</button>
        </footer>
      </section>
    </div>
  </Teleport>
</template>

<style scoped>
.create-dialog { width: min(680px, 100%); max-height: calc(100vh - 36px); padding: 0; display: flex; flex-direction: column; overflow: hidden; }
.create-head { flex-shrink: 0; padding: 20px 26px 14px; border-bottom: 1px solid var(--line); background: #fff; display: flex; align-items: flex-start; justify-content: space-between; }
.create-head h2 { margin: 4px 0 0; font-size: 1.25rem; }
.create-body { flex: 1 1 auto; min-height: 0; padding: 18px 26px; overflow-y: auto; display: block; }
.create-body > * + * { margin-top: 16px; }
.create-foot { flex-shrink: 0; margin-top: 0; padding: 14px 26px 18px; border-top: 1px solid var(--line); background: #fff; }
.two-col { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; }
.compact-field { margin: 0; }

.section-label { display: flex; align-items: baseline; justify-content: space-between; gap: 10px; margin-bottom: 8px; }
.section-label > span { font-size: .74rem; font-weight: 800; color: var(--ink); }
.section-label small { font-size: .66rem; color: var(--muted); }
.manage-link { font-size: .7rem; font-weight: 700; color: var(--green); }

.core-cards { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; }
.core-card { text-align: left; padding: 12px 14px; border: 1.5px solid var(--line); border-radius: 10px; background: #fff; cursor: pointer; display: grid; gap: 5px; }
.core-card:hover:not(:disabled) { border-color: #9ab59e; }
.core-card.active { border-color: var(--green); background: #eef5ec; box-shadow: 0 0 0 3px rgba(38, 94, 61, .08); }
.core-card:disabled { opacity: .5; cursor: not-allowed; }
.core-card-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.core-card strong { font-size: .88rem; }
.core-card small { font-size: .68rem; color: var(--muted); line-height: 1.45; }
.core-tag { font-size: .62rem; font-weight: 700; padding: 2px 7px; border-radius: 10px; background: #e6ebe3; color: #405344; }
.core-tag.fabric { background: #dff1cf; color: var(--green-dark); }

.feature-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; }
.feature-card { display: flex; align-items: flex-start; gap: 10px; padding: 11px 12px; border: 1px solid var(--line); border-radius: 10px; background: #fff; cursor: pointer; }
.feature-card.active { border-color: var(--green); background: #f2f7f0; }
.feature-card.disabled { opacity: .55; cursor: not-allowed; }
.feature-card input { margin-top: 3px; accent-color: var(--green); }
.feature-title { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; margin-bottom: 3px; }
.feature-title strong { font-size: .76rem; }
.feature-card small { display: block; font-size: .66rem; color: var(--muted); line-height: 1.45; }
.chip { font-size: .6rem; font-weight: 700; padding: 1px 6px; border-radius: 9px; }
.chip.server { background: #dff1df; color: var(--green-dark); }
.chip.warn { background: #faebd7; color: #9c5b14; }
.addon-chips { display: flex; flex-wrap: wrap; gap: 7px; }
.addon-chip { display: inline-flex; align-items: center; gap: 6px; padding: 6px 10px; border: 1px solid var(--line); border-radius: 8px; background: #fff; color: var(--ink); font-size: .73rem; font-weight: 600; cursor: pointer; }
.addon-chip.active { border-color: var(--green); background: #eaf3e8; color: var(--green-dark); }
.addon-chip.bundled { border-style: dashed; background: #f4f7f2; color: var(--muted); }
.addon-chip:disabled { opacity: .6; cursor: not-allowed; }
.chip-check { font-weight: 800; color: var(--green); }
.mini-tag { font-size: .58rem; padding: 1px 5px; border-radius: 6px; background: #e4ebe1; color: #475b4b; }
.mini-tag.rec { background: var(--lime); color: #173722; }
.mini-tag.warn { background: #faebd7; color: #9c5b14; }
.muted-note { margin: 0; font-size: .7rem; color: var(--muted); }

.advanced-toggle { padding: 4px 0; text-align: left; }
.game-settings { display: grid; gap: 12px; padding: 12px; }
.settings-group { min-width: 0; margin: 0; padding: 10px 12px 12px; border: 1px solid var(--line); border-radius: 8px; background: #fff; }
.settings-group legend { padding: 0 4px; font-size: .74rem; font-weight: 700; }
.settings-group .field { margin: 0; }
@media (max-width: 640px) { .two-col, .core-cards, .feature-grid { grid-template-columns: 1fr; } }
</style>
