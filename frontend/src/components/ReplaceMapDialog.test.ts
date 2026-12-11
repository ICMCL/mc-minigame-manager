import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import { afterEach, expect, it, vi } from 'vitest'

import { api } from '../api/client'
import type { MapRecord } from '../api/types'
import { makeTestMapZipFile, makeTestResourcePackZipFile } from '../testZipFixtures'
import ReplaceMapDialog from './ReplaceMapDialog.vue'

vi.mock('vue-router', () => ({ onBeforeRouteLeave: vi.fn() }))
enableAutoUnmount(afterEach)
afterEach(() => vi.restoreAllMocks())

const map: MapRecord = {
  map_id: 7, name: 'Castle', state: 'ready', source_type: 'uploaded', mc_version: '1.20.4',
  data_version: 3700, paper_build: '497', java_major: 21, created_at: '2026-08-31T00:00:00Z',
  server_settings: { custom: {} }, resource_pack: {
    filename: 'pack.zip', sha1: 'abc', sha256: 'def', size_bytes: 100, pack_format: 22,
    required: true, prompt: 'Install pack', url: '/pack.zip',
  },
}

it.each(['keep', 'remove', 'replace'])('uploads a map with resource pack mode: %s', async (mode) => {
  const result = { map_id: map.map_id, name: map.name, mc_version: map.mc_version }
  const replace = vi.spyOn(api, 'replaceMap').mockResolvedValue(result)
  const dialog = mount(ReplaceMapDialog, { props: { open: true, map }, global: { stubs: { teleport: true } } })
  const drop = (selector: string, file: File) => dialog.get(selector).trigger('drop', {
    dataTransfer: { types: ['Files'], files: [file] },
  })
  const mapFile = makeTestMapZipFile('Castle-v2.zip', '1.20.4')
  const resourcePack = mode === 'replace' ? makeTestResourcePackZipFile('pack-v2.zip', 22) : undefined
  await drop('.drop-zone', mapFile)
  if (resourcePack) await drop('.resource-pack-picker', resourcePack)
  await flushPromises()
  if (mode === 'remove') await dialog.get('.resource-pack-picker input[type="checkbox"]').setValue(false)
  await dialog.get('.dialog-actions .primary').trigger('click')
  await flushPromises()

  expect(replace).toHaveBeenCalledWith(map.map_id, expect.objectContaining({
    mapFile, resourcePack, keepResourcePack: mode !== 'remove',
    resourcePackRequired: true, resourcePackPrompt: 'Install pack',
  }), expect.any(Function))
  expect(dialog.emitted('replaced')).toEqual([[result]])
})