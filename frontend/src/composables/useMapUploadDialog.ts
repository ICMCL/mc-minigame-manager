import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { onBeforeRouteLeave } from 'vue-router'

import { ApiError } from '../api/client'
import type { MapUploadFiles, MapUploadResult, ResourcePack } from '../api/types'

type UploadTarget = 'map' | 'resourcePack'
type SendUpload = (files: MapUploadFiles, onProgress: (value: number) => void) => Promise<MapUploadResult>

const maxUploadBytes = 2 * 1024 ** 3
const maxResourcePackBytes = 250 * 1024 ** 2

export function useMapUploadDialog(options: {
  confirmLeave: string
  waitMessage: string
  failureMessage: string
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
  const error = ref('')
  const busy = computed(() => phase.value !== 'idle')
  let controller: AbortController | null = null

  function reset(existingPack?: ResourcePack | null) {
    dragTarget.value = null
    mapFile.value = null
    resourcePack.value = null
    resourcePackRequired.value = existingPack?.required ?? false
    resourcePackPrompt.value = existingPack?.prompt ?? ''
    paperBuild.value = ''
    paperUrl.value = ''
    paperSha256.value = ''
    artifactAdvanced.value = false
    progress.value = 0
    phase.value = 'idle'
    error.value = ''
    controller = null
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
    if (files.length !== 1 || !/\.zip$/i.test(file.name)) {
      error.value = `请为${label}选择一个 ZIP 文件`
      return
    }
    if (target === 'map') {
      mapFile.value = file
      options.onMapSelected?.(file)
    } else resourcePack.value = file
    error.value = ''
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
      error.value = 'Paper URL 和 SHA-256 必须同时填写'
      return false
    }
    if (paperSha256.value && !/^[a-fA-F0-9]{64}$/.test(paperSha256.value.trim())) {
      error.value = 'Paper SHA-256 必须是 64 位十六进制'
      return false
    }
    return true
  }

  async function submitUpload(send: SendUpload) {
    if (busy.value || !mapFile.value) return
    if (resourcePack.value && resourcePack.value.size > maxResourcePackBytes) {
      error.value = '玩家资源包不能超过 250 MiB'
      return
    }
    if (mapFile.value.size + (resourcePack.value?.size ?? 0) > maxUploadBytes) {
      error.value = '地图和资源文件总大小不能超过 2 GiB'
      return
    }
    if (!validatePaperArtifact()) return
    error.value = ''
    phase.value = 'uploading'
    controller = new AbortController()
    try {
      const result = await send({
        mapFile: mapFile.value,
        paperBuild: paperBuild.value.trim() || undefined,
        resourcePack: resourcePack.value ?? undefined,
        resourcePackRequired: resourcePackRequired.value,
        resourcePackPrompt: resourcePackPrompt.value.trim() || undefined,
        paperUrl: paperUrl.value.trim() || undefined,
        paperSha256: paperSha256.value.trim() || undefined,
        signal: controller.signal,
      }, (value) => {
        progress.value = value
        if (value >= 1) phase.value = 'validating'
      })
      phase.value = 'idle'
      options.onUploaded(result)
    } catch (reason) {
      error.value = reason instanceof ApiError && reason.code === 'upload_canceled'
        ? ''
        : reason instanceof ApiError ? reason.message : options.failureMessage
      phase.value = 'idle'
    } finally {
      controller = null
    }
  }

  function cancel() {
    if (phase.value === 'uploading') controller?.abort()
    else if (!busy.value) options.onClose()
  }

  return {
    dragTarget, mapFile, resourcePack, resourcePackRequired, resourcePackPrompt,
    paperBuild, paperUrl, paperSha256, artifactAdvanced, progress, phase, busy, error,
    reset, pickZip, dragOver, dragLeave, dropZip, validatePaperArtifact, submitUpload, cancel,
  }
}
