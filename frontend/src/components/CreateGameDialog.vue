<script setup lang="ts">
import { computed, ref, watch } from 'vue'

import { api, ApiError } from '../api/client'
import type { MapRecord, ServerSettings } from '../api/types'
import { useTaskStore } from '../stores/tasks'
import ServerSettingsFields from './ServerSettingsFields.vue'

const props = defineProps<{ open: boolean; maps: MapRecord[]; initialMapId?: number }>()
const emit = defineEmits<{ close: []; created: [gameId: number] }>()
const tasks = useTaskStore()
const mapId = ref<number | null>(null)
const name = ref('')
const busy = ref(false)
const error = ref('')
const settingsOpen = ref(false)
const serverSettings = ref<ServerSettings>({ custom: {} })
const connectionThrottle = ref<number | string>(0)
const maxConnectionThrottle = 2_147_483_647
const selectedMap = computed(() => props.maps.find((map) => map.map_id === mapId.value))

function copyMapSettings() {
  const defaults = selectedMap.value?.server_settings
  serverSettings.value = { ...defaults, custom: { ...defaults?.custom } }
}

watch(() => props.open, (open) => {
  if (!open) return
  mapId.value = props.initialMapId ?? props.maps[0]?.map_id ?? null
  name.value = ''
  error.value = ''
  settingsOpen.value = false
  connectionThrottle.value = 0
  copyMapSettings()
})

watch(mapId, copyMapSettings)

async function submit() {
  if (!mapId.value || busy.value) return
  const throttle = Number(connectionThrottle.value)
  if (!Number.isInteger(throttle) || throttle < 0 || throttle > maxConnectionThrottle) {
    settingsOpen.value = true
    error.value = `连接限流必须是 0 到 ${maxConnectionThrottle} 之间的整数毫秒数`
    return
  }
  busy.value = true
  error.value = ''
  try {
    const accepted = await api.createGame(
      mapId.value,
      name.value.trim() || undefined,
      { ...serverSettings.value, connection_throttle: throttle },
    )
    tasks.track(accepted)
    emit('created', accepted.game_id)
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
        <div class="eyebrow">Create game</div><h2>从地图创建游戏</h2>
        <p>只创建持久游戏副本，不会启动 Paper 或占用端口。</p>
        <label class="field"><span>来源地图</span>
          <select v-model="mapId">
            <option v-for="map in maps" :key="map.map_id" :value="map.map_id">{{ map.name }} · #{{ map.map_id }} · MC {{ map.mc_version }}</option>
          </select>
        </label>
        <div v-if="selectedMap" class="selection-summary"><strong>{{ selectedMap.name }}</strong><span>Paper {{ selectedMap.paper_build }} · Java {{ selectedMap.java_major }}</span></div>
        <label class="field"><span>游戏名称 <small>可选</small></span><input v-model="name" maxlength="255" :placeholder="selectedMap?.name ?? '本局名称'" /></label>
        <button type="button" class="advanced-toggle" @click="settingsOpen = !settingsOpen">{{ settingsOpen ? '−' : '＋' }} 游戏规则与服务端设置</button>
        <div v-if="settingsOpen" class="advanced-panel game-settings">
          <fieldset class="settings-group bukkit-settings">
            <legend>Bukkit 设置 · <code>bukkit.yml</code></legend>
            <label class="field">
              <span>连接限流（毫秒） <small>0 = 不限流；同一 IP 两次连接尝试之间的最短间隔</small></span>
              <input v-model.number="connectionThrottle" type="number" min="0" :max="maxConnectionThrottle" step="1" />
            </label>
          </fieldset>
          <fieldset class="settings-group server-properties-settings">
            <legend>Minecraft 服务端设置 · <code>server.properties</code></legend>
            <ServerSettingsFields v-model="serverSettings" :world-generation="selectedMap?.source_type === 'generated'" />
          </fieldset>
        </div>
        <p v-if="error" class="inline-error">{{ error }}</p>
        <div class="dialog-actions"><button class="button ghost" :disabled="busy" @click="close">取消</button><button class="button primary" :disabled="!mapId || busy" @click="submit">{{ busy ? '创建中…' : '创建游戏' }}</button></div>
      </section>
    </div>
  </Teleport>
</template>

<style scoped>
.game-settings { display: grid; gap: 12px; max-height: 46vh; overflow: auto; padding-block: 12px; }
.settings-group { min-width: 0; margin: 0; padding: 8px 12px 12px; border: 1px solid var(--line); border-radius: 8px; }
.settings-group legend { padding: 0 4px; font-size: .75rem; font-weight: 700; }
.bukkit-settings .field { margin: 0; }
</style>
