<script setup lang="ts">
import { ref, watch } from 'vue'

import { api, ApiError } from '../api/client'
import type { ModrinthSearchHit, ServerCore } from '../api/types'
import { useToastStore } from '../stores/toasts'

const props = defineProps<{ open: boolean; initialCore?: ServerCore | '' }>()
const emit = defineEmits<{ close: []; imported: [] }>()

const toasts = useToastStore()
const query = ref('')
const core = ref<ServerCore | ''>('')
const mcVersion = ref('')
const defaultEnabled = ref(false)
const hits = ref<ModrinthSearchHit[]>([])
const loading = ref(false)
const importingId = ref<string | null>(null)
const error = ref('')
let searchSeq = 0

watch(() => props.open, (open) => {
  if (!open) {
    searchSeq += 1
    return
  }
  core.value = props.initialCore ?? ''
  error.value = ''
  void search()
})

async function search() {
  const seq = ++searchSeq
  loading.value = true
  error.value = ''
  try {
    const results = await api.searchModrinth(query.value.trim(), {
      core: core.value,
      mcVersion: mcVersion.value.trim() || undefined,
      limit: 20,
    })
    if (seq !== searchSeq) return
    hits.value = results
  } catch (reason) {
    if (seq !== searchSeq) return
    error.value = reason instanceof ApiError ? reason.message : '搜索 Modrinth 失败'
    hits.value = []
  } finally {
    if (seq === searchSeq) loading.value = false
  }
}

async function importHit(hit: ModrinthSearchHit) {
  if (importingId.value) return
  importingId.value = hit.project_id
  try {
    const imported = await api.importModrinthAddon(hit.project_id, defaultEnabled.value)
    hit.already_imported_id = imported.addon_id
    toasts.push('已加入扩展仓库', imported.name, 'success')
    emit('imported')
  } catch (reason) {
    toasts.push('导入失败', reason instanceof ApiError ? reason.message : '', 'danger')
  } finally {
    importingId.value = null
  }
}

function formatDownloads(n: number): string {
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(1)}M`
  if (n >= 1_000) return `${(n / 1_000).toFixed(1)}K`
  return String(n)
}
</script>

<template>
  <Teleport to="body">
    <div v-if="open" class="dialog-backdrop" @click.self="emit('close')">
      <section class="dialog-card search-dialog" role="dialog" aria-modal="true">
        <header class="search-head">
          <div>
            <div class="eyebrow">Modrinth Online Search</div>
            <h2>联网搜索 Mod / 插件</h2>
          </div>
          <button type="button" class="close-btn" aria-label="关闭弹窗" @click="emit('close')">×</button>
        </header>

        <form class="search-bar" @submit.prevent="search">
          <input v-model="query" placeholder="输入关键词，例如 WorldEdit / Carpet / LuckPerms" />
          <select v-model="core" aria-label="核心筛选">
            <option value="">全部核心</option>
            <option value="fabric">Fabric</option>
            <option value="paper">Paper</option>
          </select>
          <input v-model="mcVersion" class="ver-input" placeholder="MC 版本 (可选)" />
          <button type="submit" class="button primary small" :disabled="loading">{{ loading ? '搜索中…' : '搜索' }}</button>
        </form>

        <div class="search-subbar">
          <span>已自动过滤纯客户端模组；导入为动态项目引用，跨 MC 版本自动匹配构建。</span>
          <label class="default-check"><input v-model="defaultEnabled" type="checkbox" />导入后设为新游戏默认勾选</label>
        </div>

        <div class="search-results">
          <p v-if="error" class="inline-error">{{ error }}</p>
          <div v-else-if="loading && !hits.length" class="loading-box">正在查询 Modrinth…</div>
          <div v-else-if="!hits.length" class="loading-box">未找到匹配的服务端扩展，试试更换关键词。</div>
          <article v-for="hit in hits" :key="hit.project_id" class="hit-row">
            <img v-if="hit.icon_url" :src="hit.icon_url" :alt="hit.title" class="hit-icon" />
            <div v-else class="hit-icon placeholder">❖</div>
            <div class="hit-main">
              <div class="hit-title">
                <strong>{{ hit.title }}</strong>
                <span v-for="c in hit.supported_cores" :key="c" class="core-pill" :class="c">{{ c }}</span>
                <span v-if="hit.requires_client_mod" class="core-pill warn">需客户端</span>
              </div>
              <p>{{ hit.description || '暂无简介' }}</p>
              <small>by {{ hit.author || 'unknown' }} · ⬇ {{ formatDownloads(hit.downloads) }} · ID {{ hit.project_id }}</small>
            </div>
            <div class="hit-action">
              <span v-if="hit.already_managed" class="done-tag">系统内置</span>
              <span v-else-if="hit.already_imported_id" class="done-tag imported">已入库</span>
              <button
                v-else
                type="button"
                class="button primary small"
                :disabled="importingId === hit.project_id"
                @click="importHit(hit)"
              >
                {{ importingId === hit.project_id ? '导入中…' : '＋ 入库' }}
              </button>
            </div>
          </article>
        </div>
      </section>
    </div>
  </Teleport>
</template>

<style scoped>
.search-dialog { width: min(760px, 100%); max-height: calc(100vh - 40px); padding: 0; display: flex; flex-direction: column; overflow: hidden; }
.search-head { padding: 20px 24px 14px; border-bottom: 1px solid var(--line); background: #fff; display: flex; justify-content: space-between; align-items: flex-start; }
.search-head h2 { margin: 4px 0 0; font-size: 1.2rem; }
.search-bar { display: grid; grid-template-columns: 1fr 120px 130px auto; gap: 8px; padding: 14px 24px 10px; background: #f8faf6; }
.search-bar input, .search-bar select { height: 36px; border: 1px solid #d5ddd2; border-radius: 7px; padding: 0 10px; background: #fff; font-size: .78rem; }
.search-subbar { display: flex; align-items: center; justify-content: space-between; gap: 12px; padding: 0 24px 12px; background: #f8faf6; border-bottom: 1px solid var(--line); font-size: .68rem; color: var(--muted); }
.default-check { display: inline-flex; align-items: center; gap: 6px; color: var(--ink); font-weight: 600; cursor: pointer; white-space: nowrap; }
.search-results { flex: 1 1 auto; min-height: 0; padding: 12px 24px 20px; overflow-y: auto; display: block; }
.search-results > * + * { margin-top: 10px; }
.loading-box { text-align: center; padding: 36px 0; color: var(--muted); font-size: .8rem; }
.hit-row { display: grid; grid-template-columns: 44px 1fr auto; gap: 12px; align-items: center; padding: 12px; border: 1px solid var(--line); border-radius: 10px; background: #fff; }
.hit-icon { width: 44px; height: 44px; border-radius: 8px; object-fit: cover; }
.hit-icon.placeholder { background: #e8efe5; color: var(--green); display: grid; place-items: center; font-size: 1.2rem; }
.hit-main { min-width: 0; }
.hit-title { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; }
.hit-title strong { font-size: .84rem; }
.hit-main p { margin: 4px 0; font-size: .72rem; color: var(--muted); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.hit-main small { font-size: .66rem; color: #7c877d; }
.done-tag { font-size: .68rem; font-weight: 700; padding: 5px 10px; border-radius: 7px; background: #eef2ec; color: var(--muted); }
.done-tag.imported { background: #e1efe0; color: var(--green-dark); }
@media (max-width: 680px) { .search-bar { grid-template-columns: 1fr 1fr; } .search-subbar { flex-direction: column; align-items: flex-start; } }
</style>
