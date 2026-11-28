import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { defineComponent, h } from 'vue'
import { createMemoryHistory, createRouter, RouterView } from 'vue-router'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { api } from '../api/client'
import type { MapRecord, MapUploadResult } from '../api/types'
import ReplaceMapDialog from './ReplaceMapDialog.vue'

let wrapper: VueWrapper | undefined

const sampleMap: MapRecord = {
  map_id: 7,
  state: 'ready',
  name: 'Castle Arena',
  source_type: 'uploaded',
  mc_version: '1.20.4',
  data_version: 3700,
  paper_build: '497',
  java_major: 21,
  created_at: '2026-08-31T00:00:00Z',
  resource_pack: {
    filename: 'castle-pack.zip',
    sha1: 'a'.repeat(40),
    sha256: 'b'.repeat(64),
    size_bytes: 1024,
    pack_format: 22,
    required: true,
    prompt: 'Install pack',
    url: 'https://packs.example.com/resource-packs/maps/7/aaa/castle-pack.zip',
  },
  server_settings: { pvp: false, custom: {} },
}

afterEach(() => {
  wrapper?.unmount()
  wrapper = undefined
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

async function render(map: MapRecord = sampleMap, onReplaced = vi.fn()) {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      {
        path: '/maps/7',
        component: defineComponent({
          setup: () => () => h(ReplaceMapDialog, {
            open: true,
            map,
            onReplaced,
          }),
        }),
      },
      { path: '/maps', component: { template: '<div>Maps</div>' } },
    ],
  })
  await router.push('/maps/7')
  await router.isReady()
  wrapper = mount(RouterView, {
    global: { plugins: [router], stubs: { teleport: true } },
  })
  return { dialog: wrapper.findComponent(ReplaceMapDialog), router, onReplaced }
}

describe('ReplaceMapDialog', () => {
  it('uploads replacement ZIP and preserves existing resource pack by default', async () => {
    const result: MapUploadResult = { map_id: 7, name: 'Castle Arena', mc_version: '1.20.4' }
    const replaceSpy = vi.spyOn(api, 'replaceMap').mockImplementation(async (_id, _input, onProgress) => {
      onProgress(1)
      return result
    })
    const { dialog, onReplaced } = await render()
    const mapFile = new File(['world-v2'], 'Castle-v2.zip')

    await dialog.get('.drop-zone').trigger('drop', {
      dataTransfer: { types: ['Files'], files: [mapFile] },
    })
    await dialog.get('.dialog-actions .primary').trigger('click')
    await flushPromises()

    expect(replaceSpy).toHaveBeenCalledWith(
      7,
      expect.objectContaining({
        mapFile,
        keepResourcePack: true,
        resourcePack: undefined,
      }),
      expect.any(Function),
    )
    expect(onReplaced).toHaveBeenCalledWith(result)
  })

  it('sends keepResourcePack=false when user unchecks keeping the existing pack', async () => {
    const replaceSpy = vi.spyOn(api, 'replaceMap').mockResolvedValue({
      map_id: 7, name: 'Castle Arena', mc_version: '1.20.4',
    })
    const { dialog } = await render()
    const mapFile = new File(['world-v2'], 'Castle-v2.zip')

    await dialog.get('.drop-zone').trigger('drop', {
      dataTransfer: { types: ['Files'], files: [mapFile] },
    })
    await dialog.get('.resource-pack-picker input[type="checkbox"]').setValue(false)
    await dialog.get('.dialog-actions .primary').trigger('click')
    await flushPromises()

    expect(replaceSpy).toHaveBeenCalledWith(
      7,
      expect.objectContaining({
        mapFile,
        keepResourcePack: false,
      }),
      expect.any(Function),
    )
  })

  it('allows uploading a replacement resource pack with inherited options', async () => {
    const replaceSpy = vi.spyOn(api, 'replaceMap').mockResolvedValue({
      map_id: 7, name: 'Castle Arena', mc_version: '1.21.4',
    })
    const { dialog } = await render()
    const mapFile = new File(['world-v2'], 'Castle-v2.zip')
    const packFile = new File(['pack-v2'], 'new-pack.zip')

    await dialog.get('.drop-zone').trigger('drop', {
      dataTransfer: { types: ['Files'], files: [mapFile] },
    })
    await dialog.get('.resource-pack-picker').trigger('drop', {
      dataTransfer: { types: ['Files'], files: [packFile] },
    })
    await dialog.get('.dialog-actions .primary').trigger('click')
    await flushPromises()

    expect(replaceSpy).toHaveBeenCalledWith(
      7,
      expect.objectContaining({
        mapFile,
        resourcePack: packFile,
        resourcePackRequired: true,
        resourcePackPrompt: 'Install pack',
      }),
      expect.any(Function),
    )
  })

  it('blocks navigation while server is validating replacement', async () => {
    const alert = vi.fn()
    vi.stubGlobal('alert', alert)
    let finish!: (result: MapUploadResult) => void
    vi.spyOn(api, 'replaceMap').mockImplementation((_id, _input, onProgress) => {
      onProgress(1)
      return new Promise((resolve) => { finish = resolve })
    })
    const { dialog, router } = await render()
    const mapFile = new File(['world-v2'], 'Castle-v2.zip')
    await dialog.get('.drop-zone').trigger('drop', {
      dataTransfer: { types: ['Files'], files: [mapFile] },
    })
    await dialog.get('.dialog-actions .primary').trigger('click')
    await flushPromises()

    await router.push('/maps')
    expect(alert).toHaveBeenCalledOnce()
    expect(router.currentRoute.value.path).toBe('/maps/7')

    finish({ map_id: 7, name: 'Castle Arena', mc_version: '1.20.4' })
    await flushPromises()
  })
})
