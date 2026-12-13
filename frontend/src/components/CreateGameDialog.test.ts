import { flushPromises, mount } from '@vue/test-utils'
import { reactive } from 'vue'
import { afterEach, expect, it, vi } from 'vitest'

import { api } from '../api/client'
import type { MapRecord } from '../api/types'
import CreateGameDialog from './CreateGameDialog.vue'

vi.mock('../stores/tasks', () => ({ useTaskStore: () => ({ track: vi.fn() }) }))

afterEach(() => {
  vi.restoreAllMocks()
})

const sampleMap: MapRecord = {
  map_id: 1, state: 'ready', name: 'Spleef', source_type: 'uploaded',
  mc_version: '1.21.11', data_version: null, paper_build: '42', java_major: 21,
  created_at: '', resource_pack: null, server_settings: { pvp: false, custom: {} },
}

it('defaults to no throttling and sends the value configured for the game', async () => {
  vi.spyOn(api, 'addonsCatalog').mockResolvedValue([])
  vi.spyOn(api, 'addons').mockResolvedValue([])
  const createGame = vi.spyOn(api, 'createGame').mockResolvedValue({
    task_id: 'task-1', game_id: 2, map_id: 1, status: 'pending',
  })
  const dialog = mount(CreateGameDialog, {
    props: { open: false, maps: reactive([sampleMap]) },
    global: { stubs: { teleport: true, RouterLink: { template: '<a><slot /></a>' } } },
  })
  try {
    await dialog.setProps({ open: true })
    await flushPromises()
    await dialog.get('.advanced-toggle').trigger('click')
    const bukkit = dialog.get('fieldset.bukkit-settings')
    const properties = dialog.get('fieldset.server-properties-settings')
    expect(bukkit.get('legend').text()).toContain('bukkit.yml')
    expect(properties.get('legend').text()).toContain('server.properties')
    expect(properties.text()).toContain('PVP')
    const throttle = bukkit.get<HTMLInputElement>('input[type="number"]')
    expect(throttle.element.value).toBe('0')
    await throttle.setValue('1500')
    await dialog.get('.dialog-actions .create-only').trigger('click')
    await flushPromises()

    expect(createGame).toHaveBeenCalledWith(1, undefined, {
      pvp: false, custom: {}, connection_throttle: 1500,
    })
  } finally {
    dialog.unmount()
  }
})

it('supports switching to Fabric with default optimizations, recording, voice, and create-and-start', async () => {
  vi.spyOn(api, 'addonsCatalog').mockImplementation(async (core) => core === 'fabric'
    ? [
        {
          key: 'lithium', name: 'Lithium', description: 'opt', category: 'optimization',
          supported_cores: ['fabric'], default_enabled: true, recommended: false,
          requires_client_mod: false, available: true, bundled_by_core: false,
          reason: null, modrinth_project_id: 'gvQqBUqZ',
        },
      ]
    : [])
  vi.spyOn(api, 'addons').mockResolvedValue([])
  const createGame = vi.spyOn(api, 'createGame').mockResolvedValue({
    task_id: 'task-2', game_id: 3, map_id: 1, status: 'pending',
  })
  const dialog = mount(CreateGameDialog, {
    props: { open: false, maps: reactive([sampleMap]) },
    global: { stubs: { teleport: true, RouterLink: { template: '<a><slot /></a>' } } },
  })
  try {
    await dialog.setProps({ open: true })
    await flushPromises()
    await dialog.get('[data-core="fabric"]').trigger('click')
    await flushPromises()
    const checkboxes = dialog.findAll<HTMLInputElement>('.feature-card input[type="checkbox"]')
    await checkboxes[0]!.setValue(true)
    await checkboxes[1]!.setValue(true)
    await dialog.get('.dialog-actions .primary').trigger('click')
    await flushPromises()

    expect(createGame).toHaveBeenCalledWith(
      1,
      undefined,
      { pvp: false, custom: {} },
      expect.objectContaining({
        serverCore: 'fabric',
        autoStart: true,
        addonConfig: expect.objectContaining({
          managed_addons: ['lithium'],
          voice_enabled: true,
          recording_enabled: true,
        }),
      }),
    )
  } finally {
    dialog.unmount()
  }
})
