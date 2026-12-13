<script setup lang="ts">
import { useQuery, useQueryClient } from '@tanstack/vue-query'
import { computed, ref, watch } from 'vue'

import { api, ApiError } from '../api/client'
import type { Game, GameAddonConfig } from '../api/types'
import { useToastStore } from '../stores/toasts'

const props = defineProps<{ game: Game; canEdit: boolean }>()

const queryClient = useQueryClient()
const toasts = useToastStore()
const saving = ref(false)
const dirty = ref(false)
const draft = ref<GameAddonConfig | null>(null)

const catalogQuery = useQuery({
  queryKey: computed(() => ['addons-catalog', props.game.server_core, props.game.mc_version]),
  queryFn: () => api.addonsCatalog(props.game.server_core, props.game.mc_version),
})
const customAddonsQuery = useQuery({
  queryKey: computed(() => ['addons', props.game.server_core]),
  queryFn: () => api.addons(props.game.server_core),
})
const optimizationItems = computed(() =>
  (catalogQuery.data.value ?? []).filter((i) => i.category === 'optimization' || i.category === 'utility'),
)

function reset() {
  const cfg = props.game.addon_config
  dirty.value = false
  draft.value = {
    managed_addons: [...(cfg?.managed_addons ?? [])],
    custom_addon_ids: [...(cfg?.custom_addon_ids ?? [])],
    voice_enabled: Boolean(cfg?.voice_enabled),
    voice_broadcast_range: cfg?.voice_broadcast_range ?? 128,
    recording_enabled: Boolean(cfg?.recording_enabled),
    recording_chunks: [...(cfg?.recording_chunks ?? [])],
    memory_override: cfg?.memory_override ?? null,
  }
}

watch(() => props.game, () => { if (!dirty.value) reset() }, { immediate: true })
watch(() => props.canEdit, (editable) => { if (!editable && dirty.value) reset() })

function toggleManaged(key: string) {
  if (!draft.value || !props.canEdit) return
  dirty.value = true
  const list = draft.value.managed_addons
  draft.value = {
    ...draft.value,
    managed_addons: list.includes(key) ? list.filter((i) => i !== key) : [...list, key],
  }
}

function toggleCustom(addonId: number) {
  if (!draft.value || !props.canEdit) return
  dirty.value = true
  const list = draft.value.custom_addon_ids
  draft.value = {
    ...draft.value,
    custom_addon_ids: list.includes(addonId) ? list.filter((i) => i !== addonId) : [...list, addonId],
  }
}

async function save() {
  if (!draft.value || !props.canEdit || saving.value) return
  saving.value = true
  try {
    await api.updateGame(props.game.game_id, {
      addon_config: {
        ...draft.value,
        memory_override: draft.value.memory_override?.trim() || null,
      },
    })
    dirty.value = false
    toasts.push('扩展与录制配置已保存', '将在下次启动时自动同步生效', 'success')
    await queryClient.invalidateQueries({ queryKey: ['game', props.game.game_id] })
  } catch (reason) {
    toasts.push('保存失败', reason instanceof ApiError ? reason.message : '', 'danger')
  } finally {
    saving.value = false
  }
}

defineExpose({ reset })
</script>

<template>
  <section v-if="draft" class="panel addon-editor-panel">
    <div class="panel-heading">
      <div><span class="section-index">04</span><h2>核心扩展、语音与录像配置</h2></div>
      <div class="editor-head-right">
        <small>{{ canEdit ? '修改后下次启动自动同步生效' : '停止游戏后可修改' }}</small>
        <button v-if="dirty && canEdit" class="button ghost small" :disabled="saving" @click="reset">放弃修改</button>
        <button v-if="dirty && canEdit" class="button primary small" :disabled="saving" @click="save">
          {{ saving ? '保存中…' : '保存配置' }}
        </button>
      </div>
    </div>

    <div class="editor-grid">
      <label class="toggle-box" :class="{ active: draft.voice_enabled, disabled: !canEdit }">
        <input v-model="draft.voice_enabled" type="checkbox" :disabled="!canEdit" @change="dirty = true" />
        <div>
          <strong>🎙 局内语音 (Simple Voice Chat)</strong>
          <small>自动复用同端口 UDP，支持空间 3D 音频（客户端需装同名模组）</small>
        </div>
      </label>
      <label v-if="game.server_core === 'fabric'" class="toggle-box" :class="{ active: draft.recording_enabled, disabled: !canEdit }">
        <input v-model="draft.recording_enabled" type="checkbox" :disabled="!canEdit" @change="dirty = true" />
        <div>
          <strong>⏺ 服务端全程录像 (ServerReplay)</strong>
          <small>隔离卷录制全员视角与热键栏，停服自动归档至「录像回放」</small>
        </div>
      </label>
    </div>

    <div v-if="optimizationItems.length" class="editor-subblock">
      <span class="subblock-title">内置托管优化与工具</span>
      <div class="chip-row">
        <button
          v-for="item in optimizationItems"
          :key="item.key"
          type="button"
          class="ed-chip"
          :class="{ active: draft.managed_addons.includes(item.key) }"
          :disabled="!canEdit || !item.available"
          @click="toggleManaged(item.key)"
        >
          {{ item.bundled_by_core ? `✓ ${item.name} (内置)` : `${draft.managed_addons.includes(item.key) ? '✓' : '+'} ${item.name}` }}
        </button>
      </div>
    </div>

    <div v-if="(customAddonsQuery.data.value ?? []).length" class="editor-subblock">
      <span class="subblock-title">自定义扩展库</span>
      <div class="chip-row">
        <button
          v-for="addon in customAddonsQuery.data.value"
          :key="addon.addon_id"
          type="button"
          class="ed-chip"
          :class="{ active: draft.custom_addon_ids.includes(addon.addon_id) }"
          :disabled="!canEdit"
          @click="toggleCustom(addon.addon_id)"
        >
          {{ draft.custom_addon_ids.includes(addon.addon_id) ? '✓' : '+' }} {{ addon.name }}
        </button>
      </div>
    </div>

    <div class="editor-mem-row">
      <label class="field compact-field">
        <span>容器内存覆盖 <small>留空自动（录像默认 4g，常规 2g）</small></span>
        <input v-model="draft.memory_override" :disabled="!canEdit" placeholder="例如 4g / 6g" @input="dirty = true" />
      </label>
    </div>
  </section>
</template>

<style scoped>
.addon-editor-panel { margin-top: 18px; display: grid; gap: 14px; }
.editor-head-right { display: flex; align-items: center; gap: 12px; }
.editor-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; }
.toggle-box { display: flex; align-items: flex-start; gap: 10px; padding: 12px 14px; border: 1px solid var(--line); border-radius: 10px; background: #fff; cursor: pointer; }
.toggle-box.active { border-color: var(--green); background: #f2f7f0; }
.toggle-box.disabled { opacity: .65; cursor: not-allowed; }
.toggle-box strong { display: block; font-size: .8rem; margin-bottom: 3px; }
.toggle-box small { display: block; font-size: .68rem; color: var(--muted); }
.editor-subblock { display: grid; gap: 8px; }
.subblock-title { font-size: .72rem; font-weight: 700; color: var(--muted); }
.chip-row { display: flex; flex-wrap: wrap; gap: 7px; }
.ed-chip { border: 1px solid var(--line); border-radius: 8px; padding: 6px 10px; background: #fff; font-size: .74rem; font-weight: 600; cursor: pointer; }
.ed-chip.active { border-color: var(--green); background: #eaf3e8; color: var(--green-dark); }
.ed-chip:disabled { opacity: .55; cursor: not-allowed; }
.editor-mem-row { max-width: 340px; }
.compact-field { margin: 0; }
@media (max-width: 720px) { .editor-grid { grid-template-columns: 1fr; } }
</style>
