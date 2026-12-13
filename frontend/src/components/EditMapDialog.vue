<script setup lang="ts">
import { computed, ref, watch } from 'vue'

import { api, ApiError } from '../api/client'
import type { MapRecord, MapUploadResult, ServerSettings, UpdateMapInput } from '../api/types'
import ReplaceMapDialog from './ReplaceMapDialog.vue'
import ServerSettingsFields from './ServerSettingsFields.vue'

const props = defineProps<{ open: boolean; map: MapRecord }>()
const emit = defineEmits<{ close: []; saved: [map: MapRecord]; replaced: [result: MapUploadResult] }>()
const replacing = ref(false)
const name = ref('')
const description = ref('')
const settings = ref<ServerSettings>({ custom: {} })
const required = ref(false)
const prompt = ref('')
const busy = ref(false)
const error = ref('')
const hasDraft = computed(() => name.value !== props.map.name
  || description.value !== (props.map.description ?? '')
  || JSON.stringify(settings.value) !== JSON.stringify(props.map.server_settings)
  || required.value !== (props.map.resource_pack?.required ?? false)
  || prompt.value !== (props.map.resource_pack?.prompt ?? ''))

watch(() => props.open, (open) => {
  if (!open) return
  replacing.value = false
  name.value = props.map.name
  description.value = props.map.description ?? ''
  settings.value = { ...props.map.server_settings, custom: { ...props.map.server_settings.custom } }
  required.value = props.map.resource_pack?.required ?? false
  prompt.value = props.map.resource_pack?.prompt ?? ''
  error.value = ''
}, { immediate: true })

function close() { if (!busy.value) emit('close') }

async function save() {
  if (busy.value || !name.value.trim()) return
  busy.value = true
  error.value = ''
  const input: UpdateMapInput = { name: name.value.trim() }
  const nextDescription = description.value.trim() || null
  if (nextDescription !== (props.map.description ?? null)) {
    input.description = nextDescription
  }
  if (JSON.stringify(settings.value) !== JSON.stringify(props.map.server_settings)) {
    input.server_settings = settings.value
  }
  const pack = props.map.resource_pack
  if (pack) {
    if (required.value !== pack.required) input.resource_pack_required = required.value
    const text = prompt.value.trim() || null
    if (text !== pack.prompt) input.resource_pack_prompt = text
  }
  try {
    emit('saved', await api.updateMap(props.map.map_id, input))
  } catch (reason) {
    error.value = reason instanceof ApiError ? reason.message : '地图保存失败，请重试'
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <Teleport to="body">
    <div v-if="open && !replacing" class="dialog-backdrop upload-backdrop" @click.self="close">
      <form class="dialog-card upload-dialog" role="dialog" aria-modal="true" aria-labelledby="edit-map-title" @submit.prevent="save">
        <header class="edit-heading">
          <h2 id="edit-map-title">编辑地图</h2>
          <div v-if="map.source_type === 'uploaded' && map.state === 'ready'" class="update-action">
            <button type="button" class="button primary small" :disabled="busy || hasDraft" @click="replacing = true">更新地图</button>
            <small v-if="hasDraft">请先保存当前修改。</small>
          </div>
        </header>
        <fieldset :disabled="busy" class="edit-fields">
          <label class="field"><span>地图名称</span><input v-model="name" required maxlength="255" /></label>
          <label class="field"><span>简介 / 备注 <small>可选</small></span><textarea v-model="description" rows="3" maxlength="2000" placeholder="填写地图玩法介绍、推荐人数或管理员备注" /></label>
          <template v-if="map.resource_pack">
            <h3>玩家资源包</h3>
            <label class="check-field"><input v-model="required" type="checkbox" /><span>要求玩家接受资源包</span></label>
            <label class="field"><span>下载提示</span><input v-model="prompt" maxlength="256" /></label>
          </template>
          <h3>默认服务端设置</h3>
          <ServerSettingsFields v-model="settings" :world-generation="map.source_type === 'generated'" />
        </fieldset>
        <p v-if="error" class="inline-error" role="alert">{{ error }}</p>
        <div class="dialog-actions">
          <button type="button" class="button ghost" :disabled="busy" @click="close">取消</button>
          <button type="submit" class="button primary" :disabled="busy || !name.trim()">{{ busy ? '保存中…' : '保存' }}</button>
        </div>
      </form>
    </div>
  </Teleport>
  <ReplaceMapDialog v-if="open && replacing" :open="true" :map="map" @close="replacing = false" @replaced="emit('replaced', $event)" />
</template>

<style scoped>
.edit-heading { display: flex; align-items: baseline; justify-content: space-between; gap: 12px; margin-bottom: 16px; }
.edit-heading h2 { margin: 0; }
.update-action { display: grid; justify-items: end; gap: 4px; }
.edit-fields { border: 0; padding: 0; margin: 0; display: grid; gap: 16px; min-width: 0; }
.edit-fields h3 { margin: 8px 0 0; }
.edit-fields h3, .update-action .button { font-size: 1rem; }
</style>