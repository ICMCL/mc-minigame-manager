export function parseMcVersion(version: string | undefined): [number, number, number] | null {
  if (!version) return null
  const match = version.trim().match(/^(\d+)\.(\d+)(?:\.(\d+))?/)
  return match ? [Number(match[1]), Number(match[2]), Number(match[3] ?? 0)] : null
}

export function mcVersionAtLeast(
  version: string | undefined,
  min: [number, number, number],
): boolean {
  const parsed = parseMcVersion(version)
  if (!parsed) return false
  if (parsed[0] !== min[0]) return parsed[0] > min[0]
  if (parsed[1] !== min[1]) return parsed[1] > min[1]
  return parsed[2] >= min[2]
}
