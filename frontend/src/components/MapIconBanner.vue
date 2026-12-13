<script setup lang="ts">
import { useQuery } from '@tanstack/vue-query'
import { computed, onBeforeUnmount, ref, watch } from 'vue'

import { api } from '../api/client'

const props = withDefaults(defineProps<{
  mapId: number
  mapName: string
  hasIcon?: boolean
  variant?: 'title' | 'thumb'
}>(), {
  hasIcon: false,
  variant: 'title',
})

const iconQuery = useQuery({
  queryKey: computed(() => ['map-icon', props.mapId]),
  queryFn: () => api.mapIcon(props.mapId),
  enabled: computed(() => Boolean(props.hasIcon)),
  retry: false,
  staleTime: 60_000,
})

const src = ref<string | null>(null)
const broken = ref(false)

function revoke() {
  if (src.value) {
    URL.revokeObjectURL(src.value)
    src.value = null
  }
}

watch(
  [() => props.hasIcon, () => iconQuery.data.value],
  ([hasIcon, blob]) => {
    revoke()
    broken.value = false
    if (hasIcon && blob && blob.size > 0) {
      src.value = URL.createObjectURL(blob)
    }
  },
  { immediate: true },
)

onBeforeUnmount(revoke)
</script>

<template>
  <span v-if="variant === 'title' && src && !broken" class="map-title-icon-clip" aria-hidden="true">
    <img class="map-title-icon" :src="src" :alt="`${mapName} 图标`" @error="broken = true" />
  </span>
  <img v-else-if="variant === 'thumb' && src && !broken" class="detail-map-icon" :src="src" :alt="`${mapName} 图标`" @error="broken = true" />
</template>
