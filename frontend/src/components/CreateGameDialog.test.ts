import { flushPromises, mount } from '@vue/test-utils'
import { reactive } from 'vue'
import { expect, it, vi } from 'vitest'

import { api } from '../api/client'
import type { MapRecord } from '../api/types'
import CreateGameDialog from './CreateGameDialog.vue'

vi.mock('../stores/tasks', () => ({ useTaskStore: () => ({ track: vi.fn() }) }))

it('defaults to no throttling and sends the value configured for the game', async () => {
  const createGame = vi.spyOn(api, 'createGame').mockResolvedValue({
    task_id: 'task-1', game_id: 2, map_id: 1, status: 'pending',
  })
  const map: MapRecord = {
    map_id: 1, state: 'ready', name: 'Spleef', source_type: 'uploaded',
    mc_version: '1.21.11', data_version: null, paper_build: '42', java_major: 21,
    created_at: '', resource_pack: null, server_settings: { pvp: false, custom: {} },
  }
  const dialog = mount(CreateGameDialog, {
    props: { open: false, maps: reactive([map]) },
    global: { stubs: { teleport: true } },
  })
  try {
    await dialog.setProps({ open: true })
    await dialog.get('.advanced-toggle').trigger('click')
    const bukkit = dialog.get('fieldset.bukkit-settings')
    const properties = dialog.get('fieldset.server-properties-settings')
    expect(bukkit.get('legend').text()).toContain('bukkit.yml')
    expect(properties.get('legend').text()).toContain('server.properties')
    expect(properties.text()).toContain('PVP')
    const throttle = bukkit.get<HTMLInputElement>('input[type="number"]')
    expect(throttle.element.value).toBe('0')
    await throttle.setValue('1500')
    await dialog.get('.dialog-actions .primary').trigger('click')
    await flushPromises()

    expect(createGame).toHaveBeenCalledWith(1, undefined, {
      pvp: false, custom: {}, connection_throttle: 1500,
    })
  } finally {
    dialog.unmount()
    createGame.mockRestore()
  }
})
