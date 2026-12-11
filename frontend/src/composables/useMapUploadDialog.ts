import { getActivePinia } from 'pinia'
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import { onBeforeRouteLeave } from 'vue-router'

import { ApiError } from '../api/client'
import type { MapUploadFiles, MapUploadResult, ResourcePack } from '../api/types'
import { useToastStore } from '../stores/toasts'
import {
  inspectMapZip,
  inspectResourcePackZip,
} from '../utils/zipDiag'

type UploadTarget = 'map' | 'resourcePack'
type SendUpload = (files: MapUploadFiles, onProgress: (value: number) => void) => Promise<MapUploadResult>

const maxUploadBytes = 2 * 1024 ** 3
const maxResourcePackBytes = 250 * 1024 ** 2
const TRANSIENT_CODES = new Set(['upload_capacity_reached', 'upload_completing', 'import_in_progress'])

export function useMapUploadDialog(options: {
  confirmLeave: string
  waitMessage: string
  failureMessage: string
  importFailureMessage?: string
  onMapSelected?: (file: File) => void
  onClose: () => void
  onUploaded: (result: MapUploadResult) => void
}) {
  const dragTarget = ref<UploadTarget | null>(null)
  const mapFile = ref<File | null>(null)
  const resourcePack = ref<File | null>(null)
  const resourcePackRequired = ref(false)
  const resourcePackPrompt = ref('')
  const paperBuild = ref('')
  const paperUrl = ref('')
  const paperSha256 = ref('')
  const artifactAdvanced = ref(false)
  const progress = ref(0)
  const phase = ref<'idle' | 'uploading' | 'validating' | 'creating'>('idle')
  const detectedMap = ref<{ mcVersion: string | null; javaMajor: number | null } | null>(null)
  const detectedPack = ref<{ packFormat: number | null } | null>(null)
  const mapPrecheckError = ref('')
  const packPrecheckError = ref('')
  const actionErrorTitle = ref('')
  const actionError = ref('')
  const errorBanner = ref<HTMLElement | null>(null)
  const busy = computed(() => phase.value !== 'idle')
  const combinedSizeError = computed(() =>
    (mapFile.value?.size ?? 0) + (resourcePack.value?.size ?? 0) > maxUploadBytes
      ? '地图和资源文件总大小不能超过 2 GiB'
      : '',
  )
  const hasPrecheckError = computed(() => Boolean(mapPrecheckError.value || packPrecheckError.value || combinedSizeError.value))
  const importFailureTitle = options.importFailureMessage ?? '地图无法导入'

  const error = computed(() => actionError.value || mapPrecheckError.value || packPrecheckError.value || combinedSizeError.value)
  const errorTitle = computed(() => actionError.value
    ? actionErrorTitle.value
    : mapPrecheckError.value || combinedSizeError.value ? importFailureTitle : packPrecheckError.value ? '玩家资源包无法导入' : '')

  let controller: AbortController | null = null
  const seq = { map: 0, resourcePack: 0 }
  const pending: Record<UploadTarget, Promise<void> | null> = { map: null, resourcePack: null }

  const bindErrorBanner = (el: unknown) => { errorBanner.value = el instanceof HTMLElement ? el : null }
  const scrollErrorIntoView = () => { void nextTick(() => errorBanner.value?.scrollIntoView?.({ behavior: 'smooth', block: 'nearest' })) }

  function setActionError(message: string, title = '') {
    actionErrorTitle.value = message === title ? '' : title
    actionError.value = message
    if (message) scrollErrorIntoView()
  }

  function notifyFailure(title: string, detail: string) {
    if (getActivePinia()) useToastStore().push(title, detail === title ? '' : detail, 'danger')
  }

  function clearResourcePack() {
    seq.resourcePack += 1
    pending.resourcePack = resourcePack.value = detectedPack.value = null
    packPrecheckError.value = ''
    setActionError('')
  }

  function reset(existingPack?: ResourcePack | null) {
    seq.map += 1
    pending.map = dragTarget.value = mapFile.value = detectedMap.value = controller = null
    mapPrecheckError.value = paperBuild.value = paperUrl.value = paperSha256.value = ''
    clearResourcePack()
    resourcePackRequired.value = existingPack?.required ?? false
    resourcePackPrompt.value = existingPack?.prompt ?? ''
    artifactAdvanced.value = false
    progress.value = 0
    phase.value = 'idle'
  }

  function confirmUploadNavigation(event: BeforeUnloadEvent) {
    if (!busy.value) return
    event.preventDefault()
    event.returnValue = ''
  }

  watch(busy, (active) => {
    if (active) window.addEventListener('beforeunload', confirmUploadNavigation)
    else window.removeEventListener('beforeunload', confirmUploadNavigation)
  })

  onBeforeRouteLeave(() => {
    if (!busy.value) return true
    if (phase.value !== 'uploading') {
      window.alert(options.waitMessage)
      return false
    }
    if (!window.confirm(options.confirmLeave)) return false
    controller?.abort()
    return true
  })

  onBeforeUnmount(() => {
    window.removeEventListener('beforeunload', confirmUploadNavigation)
    if (phase.value === 'uploading') controller?.abort()
  })

  function selectZip(target: UploadTarget, files: FileList | null) {
    const file = files?.[0]
    if (busy.value || !file) return
    const label = target === 'map' ? '地图' : '玩家资源包'
    if (files.length !== 1) return setActionError(`请只为${label}选择一个 ZIP 文件`)
    if (!/\.zip$/i.test(file.name)) {
      const ext = /\.(rar|7z|tar\.gz|tgz|gz|tar|xz|bz2)$/i.exec(file.name)?.[1]
      return setActionError(
        ext
          ? `不支持 ${ext.toUpperCase()} 格式，请将${label}重新打包为标准 ZIP 文件`
          : /\.mcworld$/i.test(file.name)
            ? `不支持基岩版 .mcworld 文件，请上传 Java 版${label} ZIP 文件`
            : `请为${label}选择一个 ZIP 文件（当前文件：${file.name}）`,
      )
    }
    setActionError('')
    const currentSeq = ++seq[target]
    const isMap = target === 'map'
    const errRef = isMap ? mapPrecheckError : packPrecheckError
    errRef.value = ''
    if (isMap) {
      mapFile.value = file
      detectedMap.value = null
      options.onMapSelected?.(file)
    } else {
      resourcePack.value = file
      detectedPack.value = null
    }
    const maxBytes = isMap ? maxUploadBytes : maxResourcePackBytes
    if (file.size > maxBytes) {
      errRef.value = isMap ? '地图和资源文件总大小不能超过 2 GiB' : '玩家资源包不能超过 250 MiB'
      pending[target] = Promise.resolve()
      return scrollErrorIntoView()
    }
    if (combinedSizeError.value) scrollErrorIntoView()

    pending[target] = (async () => {
      if (isMap) {
        const diag = await inspectMapZip(file)
        if (currentSeq !== seq.map) return
        if (diag.ok) detectedMap.value = diag
        else { mapPrecheckError.value = diag.message; scrollErrorIntoView() }
      } else {
        const diag = await inspectResourcePackZip(file)
        if (currentSeq !== seq.resourcePack) return
        if (diag.ok) detectedPack.value = diag
        else { packPrecheckError.value = diag.message; scrollErrorIntoView() }
      }
    })()
  }

  function pickZip(event: Event, target: UploadTarget) {
    const input = event.currentTarget as HTMLInputElement
    selectZip(target, input.files)
    input.value = ''
  }

  function dragOver(event: DragEvent, target: UploadTarget | null = null) {
    const transfer = event.dataTransfer
    if (!transfer?.types.includes('Files')) return
    event.preventDefault()
    dragTarget.value = busy.value ? null : target
    transfer.dropEffect = dragTarget.value ? 'copy' : 'none'
  }

  function dragLeave(event: DragEvent) {
    const zone = event.currentTarget as HTMLElement
    if (!(event.relatedTarget instanceof Node) || !zone.contains(event.relatedTarget)) dragTarget.value = null
  }

  function dropZip(event: DragEvent, target?: UploadTarget) {
    dragTarget.value = null
    const transfer = event.dataTransfer
    if (!transfer?.files.length && !transfer?.types.includes('Files')) return
    event.preventDefault()
    if (target && transfer) selectZip(target, transfer.files)
  }

  function validatePaperArtifact(): boolean {
    if (Boolean(paperUrl.value.trim()) !== Boolean(paperSha256.value.trim())) {
      setActionError('Paper URL 和 SHA-256 必须同时填写')
      return false
    }
    if (paperSha256.value && !/^[a-fA-F0-9]{64}$/.test(paperSha256.value.trim())) {
      setActionError('Paper SHA-256 必须是 64 位十六进制')
      return false
    }
    return true
  }

  async function submitUpload(send: SendUpload) {
    if (busy.value || !mapFile.value) return
    if (!validatePaperArtifact()) return
    if (hasPrecheckError.value) return scrollErrorIntoView()

    setActionError('')
    progress.value = 0
    phase.value = 'uploading'
    const currentController = new AbortController()
    controller = currentController
    let validating = false
    try {
      await Promise.all([pending.map, pending.resourcePack])
      if (currentController.signal.aborted) { phase.value = 'idle'; return }
      if (hasPrecheckError.value) { phase.value = 'idle'; return scrollErrorIntoView() }
      const result = await send({
        mapFile: mapFile.value,
        paperBuild: paperBuild.value.trim() || undefined,
        resourcePack: resourcePack.value ?? undefined,
        resourcePackRequired: resourcePackRequired.value,
        resourcePackPrompt: resourcePackPrompt.value.trim() || undefined,
        paperUrl: paperUrl.value.trim() || undefined,
        paperSha256: paperSha256.value.trim() || undefined,
        signal: currentController.signal,
      }, (value) => {
        progress.value = value
        if (value >= 1) { validating = true; phase.value = 'validating' }
      })
      phase.value = 'idle'
      options.onUploaded(result)
    } catch (reason) {
      phase.value = 'idle'
      if (reason instanceof ApiError && reason.code === 'upload_canceled') {
        setActionError('')
      } else {
        const isImportFailure = validating
          || (reason instanceof ApiError && (reason.status === 422 || (reason.status === 409 && !TRANSIENT_CODES.has(reason.code))))
        const title = isImportFailure ? importFailureTitle : options.failureMessage
        const detail = reason instanceof ApiError
          ? reason.message
          : reason instanceof Error && reason.message ? reason.message : title
        setActionError(detail, title)
        notifyFailure(title, detail)
      }
    } finally {
      if (controller === currentController) controller = null
    }
  }

  function cancel() {
    if (phase.value === 'uploading') controller?.abort()
    else if (!busy.value) options.onClose()
  }

  return {
    dragTarget, mapFile, resourcePack, resourcePackRequired, resourcePackPrompt,
    paperBuild, paperUrl, paperSha256, artifactAdvanced, progress, phase, busy,
    detectedMap, detectedPack, mapPrecheckError, packPrecheckError, hasPrecheckError,
    actionErrorTitle, actionError, errorTitle, error, bindErrorBanner,
    reset, clearResourcePack, pickZip, dragOver, dragLeave, dropZip,
    validatePaperArtifact, submitUpload, cancel, setActionError, notifyFailure,
  }
}
