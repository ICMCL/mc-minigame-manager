import { QueryClient, VueQueryPlugin } from '@tanstack/vue-query'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { api } from '../api/client'
import MapIconBanner from './MapIconBanner.vue'

describe('MapIconBanner', () => {
  let wrapper: VueWrapper | undefined
  let queryClient: QueryClient

  beforeEach(() => {
    queryClient = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } })
  })

  afterEach(() => {
    wrapper?.unmount()
    wrapper = undefined
    queryClient.clear()
    vi.restoreAllMocks()
  })

  async function render(props: { mapId: number; mapName: string; hasIcon?: boolean; variant?: 'title' | 'thumb' }) {
    wrapper = mount(MapIconBanner, {
      props,
      global: {
        plugins: [[VueQueryPlugin, { queryClient }]],
      },
    })
    await flushPromises()
    return wrapper
  }

  it('skips fetching and renders nothing when hasIcon is false', async () => {
    const fetchIcon = vi.spyOn(api, 'mapIcon')
    const banner = await render({ mapId: 1, mapName: 'SkyWars', hasIcon: false })
    expect(fetchIcon).not.toHaveBeenCalled()
    expect(banner.find('img').exists()).toBe(false)
  })

  it('renders title icon when loaded and revokes object URL on unmount', async () => {
    const createUrl = vi.spyOn(URL, 'createObjectURL').mockReturnValue('blob:map-icon-1')
    const revokeUrl = vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => {})
    vi.spyOn(api, 'mapIcon').mockResolvedValue(new Blob([new Uint8Array([137, 80, 78, 71])], { type: 'image/png' }))

    const banner = await render({ mapId: 2, mapName: 'BedWars', hasIcon: true })
    expect(createUrl).toHaveBeenCalledTimes(1)
    expect(banner.find('img.map-title-icon').attributes('src')).toBe('blob:map-icon-1')

    banner.unmount()
    wrapper = undefined
    expect(revokeUrl).toHaveBeenCalledWith('blob:map-icon-1')
  })

  it('hides banner when icon fetch returns null or image decoding fails', async () => {
    vi.spyOn(api, 'mapIcon').mockResolvedValueOnce(null)
    const missing = await render({ mapId: 3, mapName: 'Missing', hasIcon: true })
    expect(missing.find('img').exists()).toBe(false)

    missing.unmount()
    vi.spyOn(URL, 'createObjectURL').mockReturnValue('blob:broken-icon')
    vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => {})
    vi.spyOn(api, 'mapIcon').mockResolvedValueOnce(new Blob([new Uint8Array([1, 2, 3])], { type: 'image/png' }))
    const broken = await render({ mapId: 4, mapName: 'Broken', hasIcon: true })
    expect(broken.find('img').exists()).toBe(true)
    await broken.find('img').trigger('error')
    expect(broken.find('img').exists()).toBe(false)
  })
})
