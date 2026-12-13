<script setup lang="ts">
import type { ServerSettings } from '../api/types'

const props = defineProps<{ worldGeneration?: boolean }>()
const model = defineModel<ServerSettings>({ required: true })

type SettingKey = Exclude<keyof ServerSettings, 'custom'>
type BoolKey = 'pvp' | 'allow_flight' | 'hardcore' | 'white_list' | 'generate_structures'

const boolOptions: Array<{ key: Exclude<BoolKey, 'generate_structures'>; label: string }> = [
  { key: 'pvp', label: 'PVP 伤害' },
  { key: 'allow_flight', label: '允许飞行' },
  { key: 'hardcore', label: '硬核模式' },
  { key: 'white_list', label: '白名单' },
]

function update(key: SettingKey, value: unknown) {
  model.value = { ...model.value, [key]: value === '' ? null : value }
}

function updateNumber(key: SettingKey, event: Event) {
  const value = (event.target as HTMLInputElement).value
  update(key, value === '' ? null : Number(value))
}

function setTriState(key: BoolKey, value: boolean | null) {
  model.value = { ...model.value, [key]: value }
}

function addCustom() {
  let index = 1
  let key = 'custom-property'
  while (key in model.value.custom) key = `custom-property-${++index}`
  model.value = { ...model.value, custom: { ...model.value.custom, [key]: '' } }
}

function renameCustom(oldKey: string, event: Event) {
  const input = event.target as HTMLInputElement
  const newKey = input.value.trim()
  if (oldKey === newKey) return
  const custom = { ...model.value.custom }
  if (!newKey || newKey in custom) {
    input.value = oldKey
    return
  }
  const value = custom[oldKey] ?? ''
  delete custom[oldKey]
  custom[newKey] = value
  model.value = { ...model.value, custom }
}

function updateCustom(key: string, value: string) {
  model.value = { ...model.value, custom: { ...model.value.custom, [key]: value } }
}

function removeCustom(key: string) {
  const custom = { ...model.value.custom }
  delete custom[key]
  model.value = { ...model.value, custom }
}
</script>

<template>
  <div class="settings-fields">
    <div class="settings-grid">
      <label class="field"><span>出生点保护半径</span><input :value="model.spawn_protection ?? ''" type="number" min="0" max="10000" placeholder="服务端默认" @input="updateNumber('spawn_protection', $event)" /></label>
      <label class="field"><span>游戏模式</span><select :value="model.gamemode ?? ''" @change="update('gamemode', ($event.target as HTMLSelectElement).value)"><option value="">服务端默认</option><option value="survival">生存</option><option value="creative">创造</option><option value="adventure">冒险</option><option value="spectator">旁观</option></select></label>
      <label class="field"><span>难度</span><select :value="model.difficulty ?? ''" @change="update('difficulty', ($event.target as HTMLSelectElement).value)"><option value="">服务端默认</option><option value="peaceful">和平</option><option value="easy">简单</option><option value="normal">普通</option><option value="hard">困难</option></select></label>
      <label class="field"><span>最大玩家数</span><input :value="model.max_players ?? ''" type="number" min="1" max="10000" placeholder="服务端默认" @input="updateNumber('max_players', $event)" /></label>
      <label class="field"><span>视距</span><input :value="model.view_distance ?? ''" type="number" min="3" max="32" placeholder="服务端默认" @input="updateNumber('view_distance', $event)" /></label>
      <label class="field"><span>模拟距离</span><input :value="model.simulation_distance ?? ''" type="number" min="3" max="32" placeholder="服务端默认" @input="updateNumber('simulation_distance', $event)" /></label>
    </div>

    <div class="tri-grid">
      <div v-for="item in boolOptions" :key="item.key" class="tri-field" :data-setting="item.key">
        <span>{{ item.label }}</span>
        <div class="tri-pills" role="group" :aria-label="item.label">
          <button type="button" :class="{ active: model[item.key] == null }" @click="setTriState(item.key, null)">默认</button>
          <button type="button" :class="{ active: model[item.key] === true }" @click="setTriState(item.key, true)">开启</button>
          <button type="button" :class="{ active: model[item.key] === false }" @click="setTriState(item.key, false)">关闭</button>
        </div>
      </div>
    </div>

    <div v-if="props.worldGeneration" class="world-settings">
      <label class="field"><span>世界种子 <small>留空时每个游戏随机生成</small></span><input :value="model.level_seed ?? ''" maxlength="128" placeholder="随机" @input="update('level_seed', ($event.target as HTMLInputElement).value)" /></label>
      <label class="field"><span>世界类型</span><input :value="model.level_type ?? ''" maxlength="128" placeholder="minecraft:normal" @input="update('level_type', ($event.target as HTMLInputElement).value)" /></label>
      <div class="tri-field" data-setting="generate_structures">
        <span>生成结构</span>
        <div class="tri-pills" role="group" aria-label="生成结构">
          <button type="button" :class="{ active: model.generate_structures == null }" @click="setTriState('generate_structures', null)">默认</button>
          <button type="button" :class="{ active: model.generate_structures === true }" @click="setTriState('generate_structures', true)">生成</button>
          <button type="button" :class="{ active: model.generate_structures === false }" @click="setTriState('generate_structures', false)">不生成</button>
        </div>
      </div>
    </div>

    <div class="custom-settings">
      <div class="custom-heading"><div><strong>高级自定义属性</strong><small>仅限 server.properties；系统托管键不可覆盖。</small></div><button type="button" class="button ghost small" @click="addCustom">＋ 添加属性</button></div>
      <div v-for="(value, key) in model.custom" :key="key" class="custom-row">
        <input :value="key" aria-label="属性名" placeholder="属性名" @change="renameCustom(key, $event)" />
        <input :value="value" aria-label="属性值" placeholder="属性值" @input="updateCustom(key, ($event.target as HTMLInputElement).value)" />
        <button type="button" class="icon-button" title="移除属性" aria-label="移除属性" @click="removeCustom(key)">×</button>
      </div>
    </div>
  </div>
</template>

<style scoped>
.settings-fields { display: grid; gap: 14px; }
.settings-fields .field { margin: 0; }
.settings-grid, .world-settings { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px 12px; }
.tri-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px 12px; }
.tri-field { display: flex; align-items: center; justify-content: space-between; gap: 10px; padding: 8px 10px; border: 1px solid var(--line); border-radius: 8px; background: #fff; }
.tri-field > span { font-size: .72rem; font-weight: 700; color: var(--ink); }
.tri-pills { display: inline-flex; gap: 2px; padding: 2px; background: #edf1e9; border-radius: 6px; }
.tri-pills button { border: 0; background: transparent; color: var(--muted); padding: 4px 8px; border-radius: 5px; font-size: .68rem; font-weight: 600; cursor: pointer; }
.tri-pills button.active { background: #fff; color: var(--green-dark); box-shadow: 0 1px 4px rgba(23, 39, 29, .1); font-weight: 700; }
.world-settings { padding-top: 12px; border-top: 1px solid var(--line); }
.custom-settings { display: grid; gap: 10px; padding-top: 12px; border-top: 1px solid var(--line); }
.custom-heading { display: flex; align-items: center; justify-content: space-between; gap: 16px; }
.custom-heading div { display: grid; gap: 2px; }
.custom-heading strong { font-size: .76rem; }
.custom-heading small { color: var(--muted); font-size: .68rem; }
.custom-row { display: grid; grid-template-columns: minmax(0, 0.8fr) minmax(0, 1.2fr) 36px; gap: 8px; }
.custom-row input { height: 36px; border: 1px solid #d5ddd2; border-radius: 7px; padding: 0 10px; background: #fff; }
.icon-button { width: 36px; height: 36px; border: 1px solid var(--line); border-radius: 7px; background: #fff; color: var(--muted); cursor: pointer; }
@media (max-width: 640px) { .settings-grid, .tri-grid, .world-settings { grid-template-columns: 1fr; } .custom-row { grid-template-columns: 1fr 1fr 36px; } }
</style>
