<script setup lang="ts">
import { useQuery, useQueryClient } from '@tanstack/vue-query'
import { computed, ref } from 'vue'

import { api, ApiError } from '../api/client'
import ConfirmDialog from '../components/ConfirmDialog.vue'
import EmptyState from '../components/EmptyState.vue'
import ModrinthSearchDialog from '../components/ModrinthSearchDialog.vue'
import QueryError from '../components/QueryError.vue'
import StatusBadge from '../components/StatusBadge.vue'
import TaskProgress from '../components/TaskProgress.vue'
import type { AddonRecord, ServerCore } from '../api/types'
import { useTaskStore } from '../stores/tasks'
import { useToastStore } from '../stores/toasts'
import { formatBytes, formatDate } from '../utils/format'

const queryClient = useQueryClient()
const toasts = useToastStore()
const tasks = useTaskStore()

const tab = ref<'addons' | 'runtime'>('addons')
const coreFilter = ref<'all' | ServerCore>('all')
const searchOpen = ref(false)
const uploadBusy = ref(false)
const prepareBusy = ref(false)
const deleteTarget = ref<AddonRecord | null>(null)
const deleteBusy = ref(false)

const addonsQuery = useQuery({ queryKey: ['addons'], queryFn: () => api.addons() })
const fabricCatalogQuery = useQuery({
  queryKey: ['addons-catalog', 'fabric', 'all'],
  queryFn: () => api.addonsCatalog('fabric'),
})
const paperCatalogQuery = useQuery({
  queryKey: ['addons-catalog', 'paper', 'all'],
  queryFn: () => api.addonsCatalog('paper'),
})
const runtimeQuery = useQuery({
  queryKey: ['runtime'],
  queryFn: api.runtimeOverview,
  refetchInterval: 8000,
})
const statusQuery = useQuery({
  queryKey: ['status'],
  queryFn: api.status,
  refetchInterval: 4000,
})
const activePrepareTasks = computed(() =>
  (statusQuery.data.value?.tasks ?? []).filter(
    (task) => task.type === 'prepare_runtime' && ['pending', 'running'].includes(task.status),
  ),
)
const isPreparing = computed(() => prepareBusy.value || activePrepareTasks.value.length > 0)

const filteredAddons = computed(() => {
  const list = addonsQuery.data.value ?? []
  if (coreFilter.value === 'all') return list
  return list.filter((item) => item.supported_cores.includes(coreFilter.value as ServerCore))
})

const mergedManagedCatalog = computed(() => {
  const seen = new Set<string>()
  const combined = [...(fabricCatalogQuery.data.value ?? []), ...(paperCatalogQuery.data.value ?? [])]
  return combined.filter((item) => {
    if (seen.has(item.key)) return false
    seen.add(item.key)
    return true
  })
})

async function handleJarUpload(event: Event) {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  input.value = ''
  if (!file || uploadBusy.value) return
  uploadBusy.value = true
  try {
    const created = await api.uploadAddon(file)
    toasts.push('扩展已导入', `${created.name} (${created.supported_cores.join(' / ')})`, 'success')
    await queryClient.invalidateQueries({ queryKey: ['addons'] })
  } catch (reason) {
    toasts.push('上传失败', reason instanceof ApiError ? reason.message : '无法解析 JAR', 'danger')
  } finally {
    uploadBusy.value = false
  }
}

async function toggleDefault(addon: AddonRecord) {
  try {
    await api.updateAddon(addon.addon_id, { default_enabled: !addon.default_enabled })
    await queryClient.invalidateQueries({ queryKey: ['addons'] })
  } catch (reason) {
    toasts.push('更新失败', reason instanceof ApiError ? reason.message : '', 'danger')
  }
}

async function confirmDelete() {
  if (!deleteTarget.value || deleteBusy.value) return
  deleteBusy.value = true
  try {
    await api.deleteAddon(deleteTarget.value.addon_id)
    toasts.push('扩展已删除', deleteTarget.value.name, 'success')
    deleteTarget.value = null
    await queryClient.invalidateQueries({ queryKey: ['addons'] })
  } catch (reason) {
    toasts.push('删除失败', reason instanceof ApiError ? reason.message : '', 'danger')
  } finally {
    deleteBusy.value = false
  }
}

async function prepareImages(majors: number[] = []) {
  if (isPreparing.value) return
  prepareBusy.value = true
  try {
    const accepted = await api.prepareRuntime(majors)
    tasks.track({ task_id: accepted.task_id, game_id: null, status: 'pending' })
    toasts.push('镜像预拉取任务已提交', majors.length ? `Java ${majors.join(', ')}` : '全部配置镜像', 'success')
    await queryClient.invalidateQueries({ queryKey: ['status'] })
  } catch (reason) {
    toasts.push('提交失败', reason instanceof ApiError ? reason.message : '', 'danger')
  } finally {
    prepareBusy.value = false
  }
}
</script>

<template>
  <div class="page">
    <header class="page-header">
      <div>
        <div class="eyebrow">Runtime &amp; Extensions</div>
        <h1>核心与扩展</h1>
        <p>统一管理 Fabric Mod、Paper 插件仓库、联网搜索导入，以及容器运行时与缓存制品。</p>
      </div>
      <div class="header-actions">
        <label class="button ghost upload-btn" :class="{ disabled: uploadBusy }">
          <input type="file" accept=".jar" :disabled="uploadBusy" @change="handleJarUpload" />
          {{ uploadBusy ? '解析上传中…' : '⇧ 上传本地 JAR' }}
        </label>
        <button class="button primary" @click="searchOpen = true">🔍 搜索 Modrinth</button>
      </div>
    </header>

    <div class="toolbar">
      <div class="segmented" role="tablist">
        <button :class="{ active: tab === 'addons' }" @click="tab = 'addons'">扩展仓库 ({{ addonsQuery.data.value?.length ?? 0 }})</button>
        <button :class="{ active: tab === 'runtime' }" @click="tab = 'runtime'">核心与容器镜像</button>
      </div>
      <div v-if="tab === 'addons'" class="segmented">
        <button :class="{ active: coreFilter === 'all' }" @click="coreFilter = 'all'">全部</button>
        <button :class="{ active: coreFilter === 'fabric' }" @click="coreFilter = 'fabric'">Fabric</button>
        <button :class="{ active: coreFilter === 'paper' }" @click="coreFilter = 'paper'">Paper</button>
      </div>
    </div>

    <template v-if="tab === 'addons'">
      <QueryError v-if="addonsQuery.isError.value" :error="addonsQuery.error.value" @retry="addonsQuery.refetch()" />
      <section v-else class="panel table-panel">
        <div class="section-bar">
          <div><strong>自定义扩展库</strong><small>创建对应核心的新游戏时可直接勾选；开启「默认勾选」将自动选中。</small></div>
        </div>
        <div v-if="filteredAddons.length" class="data-table addon-table">
          <div class="table-row table-head">
            <span>扩展名称</span><span>适用核心</span><span>来源 / 版本</span><span>新游戏默认</span><span>操作</span>
          </div>
          <div v-for="addon in filteredAddons" :key="addon.addon_id" class="table-row">
            <div class="addon-name">
              <strong>{{ addon.name }}</strong>
              <small>{{ addon.slug }}<template v-if="addon.requires_client_mod"> · 需客户端安装</template></small>
            </div>
            <div class="core-badges">
              <span v-for="c in addon.supported_cores" :key="c" class="core-pill" :class="c">{{ c }}</span>
            </div>
            <div class="source-cell">
              <span v-if="addon.source_type === 'modrinth'">Modrinth · 动态匹配 MC 版本</span>
              <span v-else>本地 JAR · {{ addon.version ?? '未知版本' }} ({{ formatBytes(addon.size_bytes ?? 0) }})</span>
            </div>
            <label class="switch-inline">
              <input type="checkbox" :checked="addon.default_enabled" @change="toggleDefault(addon)" />
              <span>{{ addon.default_enabled ? '默认勾选' : '按需勾选' }}</span>
            </label>
            <div class="row-actions">
              <button class="button ghost small danger-text" @click="deleteTarget = addon">删除</button>
            </div>
          </div>
        </div>
        <EmptyState
          v-else
          title="扩展库为空"
          description="可以直接搜索 Modrinth 一键导入服务端 Mod/插件，或上传本地 .jar 文件。"
          icon="❖"
        >
          <button class="button primary small" @click="searchOpen = true">搜索 Modrinth</button>
        </EmptyState>
      </section>

      <section class="panel managed-panel">
        <div class="panel-heading">
          <div><span class="section-index">BUILT-IN</span><h2>系统内置托管目录</h2></div>
          <small>由控制平面自动按游戏 MC 版本从 Modrinth 解析与校验缓存</small>
        </div>
        <div class="managed-grid">
          <article v-for="item in mergedManagedCatalog" :key="item.key" class="managed-card">
            <div class="managed-head">
              <strong>{{ item.name }}</strong>
              <div class="core-badges">
                <span v-for="c in item.supported_cores" :key="c" class="core-pill" :class="c">{{ c }}</span>
                <span v-if="item.requires_client_mod" class="core-pill warn">需客户端</span>
              </div>
            </div>
            <p>{{ item.description }}</p>
            <small v-if="item.default_enabled">Fabric 新游戏默认开启</small>
            <small v-else-if="item.category === 'recording'">在创建/编辑 Fabric 游戏时勾选录像自动启用</small>
            <small v-else-if="item.category === 'voice'">勾选局内语音自动启用（联动同端口 UDP）</small>
            <small v-else>按需勾选</small>
          </article>
        </div>
      </section>
    </template>

    <template v-else>
      <QueryError v-if="runtimeQuery.isError.value" :error="runtimeQuery.error.value" @retry="runtimeQuery.refetch()" />
      <template v-else-if="runtimeQuery.data.value">
        <section class="runtime-summary-grid">
          <article class="panel">
            <span class="section-index">BACKEND</span>
            <h3>{{ runtimeQuery.data.value.backend }}</h3>
            <small>Worker 快照：{{ formatDate(runtimeQuery.data.value.worker_updated_at) }}</small>
          </article>
          <article class="panel">
            <span class="section-index">MEMORY POLICY</span>
            <h3>常规 {{ runtimeQuery.data.value.container_memory }} / 录像 {{ runtimeQuery.data.value.recording_container_memory }}</h3>
            <small>上限 {{ runtimeQuery.data.value.max_container_memory }} · JVM 堆自动留白 20%</small>
          </article>
          <article class="panel">
            <span class="section-index">ARTIFACT CACHE</span>
            <h3>{{ formatBytes(runtimeQuery.data.value.cached_total_bytes) }}</h3>
            <small>已缓存 {{ runtimeQuery.data.value.cached_artifacts.length }} 个核心/扩展 JAR</small>
          </article>
        </section>

        <section v-if="activePrepareTasks.length" class="panel prepare-progress-panel">
          <TaskProgress v-for="task in activePrepareTasks" :key="task.task_id" :task="task" compact />
        </section>

        <section class="panel table-panel">
          <div class="section-bar">
            <div><strong>Java 容器镜像矩阵</strong><small>由 Worker 探测本地容器引擎状态；首次开服前可在此预拉取。</small></div>
            <button class="button primary small" :disabled="isPreparing" @click="prepareImages([])">
              {{ isPreparing ? '拉取中…' : '预拉取全部缺失镜像' }}
            </button>
          </div>
          <div class="data-table image-table">
            <div class="table-row table-head"><span>Java 版本</span><span>容器镜像</span><span>状态</span><span>操作</span></div>
            <div v-for="img in runtimeQuery.data.value.images" :key="img.java_major" class="table-row">
              <strong>Java {{ img.java_major }}</strong>
              <code>{{ img.image }}</code>
              <StatusBadge :label="img.present ? '本地已就绪' : '未拉取'" :tone="img.present ? 'success' : 'muted'" />
              <div>
                <button v-if="!img.present" class="button ghost small" :disabled="isPreparing" @click="prepareImages([img.java_major])">拉取</button>
                <span v-else class="muted-text">就绪</span>
              </div>
            </div>
          </div>
        </section>

        <section v-if="runtimeQuery.data.value.cached_artifacts.length" class="panel table-panel cache-panel">
          <div class="section-bar">
            <div><strong>已缓存核心与托管制品</strong><small>存放于 artifacts 目录，跨游戏只读复用</small></div>
          </div>
          <div class="data-table cache-table">
            <div class="table-row table-head"><span>类型</span><span>名称与版本</span><span>缓存文件</span><span>大小</span></div>
            <div v-for="art in runtimeQuery.data.value.cached_artifacts" :key="`${art.kind}-${art.filename}`" class="table-row">
              <span class="core-pill" :class="art.kind">{{ art.kind === 'modrinth' ? '扩展' : art.kind }}</span>
              <div class="addon-name">
                <strong>{{ art.label || art.filename }}</strong>
                <small v-if="art.version">{{ art.version }}</small>
              </div>
              <code :title="art.filename">{{ art.filename.length > 24 ? `${art.filename.slice(0, 12)}…jar` : art.filename }}</code>
              <span>{{ formatBytes(art.size_bytes) }}</span>
            </div>
          </div>
        </section>
      </template>
    </template>

    <ModrinthSearchDialog
      :open="searchOpen"
      :initial-core="coreFilter === 'all' ? '' : coreFilter"
      @close="searchOpen = false"
      @imported="queryClient.invalidateQueries({ queryKey: ['addons'] })"
    />
    <ConfirmDialog
      :open="Boolean(deleteTarget)"
      title="删除自定义扩展"
      :description="`确定从扩展库中移除「${deleteTarget?.name}」？若仍有游戏引用它，请先在游戏设置中取消勾选。`"
      confirm-label="删除扩展"
      danger
      :busy="deleteBusy"
      @close="deleteTarget = null"
      @confirm="confirmDelete"
    />
  </div>
</template>

<style scoped>
.upload-btn { position: relative; overflow: hidden; }
.upload-btn input { position: absolute; inset: 0; opacity: 0; cursor: pointer; }
.upload-btn.disabled { opacity: .5; pointer-events: none; }
.section-bar { display: flex; align-items: center; justify-content: space-between; gap: 16px; padding: 18px 20px; border-bottom: 1px solid #e9ede6; }
.section-bar strong { display: block; font-size: .9rem; }
.section-bar small { display: block; color: var(--muted); font-size: .72rem; margin-top: 2px; }
.addon-table .table-row { grid-template-columns: 1.4fr .8fr 1.3fr .8fr .55fr; }
.addon-name strong { display: block; font-size: .82rem; }
.addon-name small { display: block; color: var(--muted); font-size: .68rem; margin-top: 2px; }
.core-badges { display: flex; flex-wrap: wrap; gap: 5px; }
.source-cell { font-size: .74rem; color: var(--muted); }
.switch-inline { display: inline-flex; align-items: center; gap: 7px; font-size: .74rem; font-weight: 600; cursor: pointer; }
.managed-panel { margin-top: 20px; }
.managed-grid { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 12px; }
.managed-card { border: 1px solid var(--line); border-radius: 10px; padding: 14px; background: #fff; display: grid; gap: 6px; }
.managed-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.managed-head strong { font-size: .84rem; }
.managed-card p { margin: 0; font-size: .72rem; color: var(--muted); line-height: 1.5; }
.managed-card small { font-size: .66rem; color: var(--green); font-weight: 600; }
.runtime-summary-grid { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 14px; margin-bottom: 18px; }
.runtime-summary-grid h3 { margin: 8px 0 4px; font-size: 1.15rem; }
.runtime-summary-grid small { color: var(--muted); font-size: .72rem; }
.image-table .table-row { grid-template-columns: .7fr 1.6fr .9fr .6fr; }
.cache-panel { margin-top: 18px; }
.cache-table .table-row { grid-template-columns: .45fr 1.2fr .95fr .5fr; }
.muted-text { font-size: .72rem; color: var(--muted); }
@media (max-width: 980px) { .managed-grid, .runtime-summary-grid { grid-template-columns: 1fr; } .addon-table .table-row { grid-template-columns: 1fr 1fr; } }
</style>
