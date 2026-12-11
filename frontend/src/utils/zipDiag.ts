import { requiredJavaMajor, VERSION_PATTERN } from './java'

export type MapZipDiagResult = { ok: true; mcVersion: string | null; javaMajor: number | null } | { ok: false; message: string }
export type ResourcePackZipDiagResult = { ok: true; packFormat: number | null } | { ok: false; message: string }

const MAX_CD = 64 * 1024 ** 2, MAX_LEVEL_DAT = 16 * 1024 ** 2, MAX_MCMETA = 1024 ** 2, EOCD_WIN = 65_577
const MAP_METHODS = new Set([0, 8, 12, 14])
const METHOD_NAMES: Record<number, string> = { 9: 'Deflate64', 93: 'Zstandard', 99: 'AES 加密' }
const MAGIC: Array<[number[], string]> = [
  [[0x52, 0x61, 0x72, 0x21, 0x1a, 0x07], 'RAR'],
  [[0x37, 0x7a, 0xbc, 0xaf, 0x27, 0x1c], '7z'],
  [[0x1f, 0x8b], 'GZ/TAR.GZ'],
  [[0xfd, 0x37, 0x7a, 0x58, 0x5a, 0x00], 'XZ/TAR.XZ'],
  [[0x28, 0xb5, 0x2f, 0xfd], 'Zstandard'],
]
const NBT_FIXED = [0, 1, 2, 4, 8, 4, 8]
const utf8 = new TextDecoder('utf-8')

class DiagAbort extends Error {}
function fail(message: string): never { throw new DiagAbort(message) }
const hasPrefix = (b: Uint8Array, p: number[]) => b.byteLength >= p.length && p.every((v, i) => b[i] === v)
const dv = (b: Uint8Array) => new DataView(b.buffer, b.byteOffset, b.byteLength)

interface ZipEntry {
  rawName: string; parts: string[]; isDir: boolean; method: number
  compressedSize: number; uncompressedSize: number; headerOffset: number
}

async function sliceBytes(file: Blob, start: number, end: number, label: string): Promise<Uint8Array<ArrayBuffer>> {
  try { return new Uint8Array(await file.slice(start, end).arrayBuffer()) }
  catch { return fail(`无法读取所选${label}文件，请重新选择`) }
}

async function readEntries(file: File, label: string): Promise<ZipEntry[]> {
  if (file.size === 0) fail(`${label}文件为空（0 字节），无法导入`)
  const tailStart = Math.max(0, file.size - EOCD_WIN)
  const [head, tail] = await Promise.all([
    sliceBytes(file, 0, Math.min(file.size, 16), label),
    sliceBytes(file, tailStart, file.size, label),
  ])
  for (const [magic, fmt] of MAGIC) {
    if (hasPrefix(head, magic)) fail(`${label}实际上是 ${fmt} 压缩包而非 ZIP，请重新打包为标准 ZIP 格式`)
  }
  const badZipMsg = hasPrefix(head, [0x50, 0x4b, 0x03, 0x04])
    ? `${label}的 ZIP 目录尾记录缺失，文件可能未下载完整或已损坏`
    : `${label}不是有效的 ZIP 压缩包，或文件已损坏`
  if (tail.byteLength < 22) fail(badZipMsg)

  const tv = dv(tail)
  let eocd = -1
  for (let pos = tail.byteLength - 22; pos >= 0; pos -= 1) {
    if (tv.getUint32(pos, true) === 0x06054b50 && pos + 22 + tv.getUint16(pos + 20, true) === tail.byteLength) {
      eocd = pos; break
    }
  }
  if (eocd < 0) fail(badZipMsg)
  const disk = tv.getUint16(eocd + 4, true), cdDisk = tv.getUint16(eocd + 6, true)
  if ((disk !== 0 && disk !== 0xffff) || (cdDisk !== 0 && cdDisk !== 0xffff)) fail(`${label}是分卷 ZIP 压缩包，请合并为单个标准 ZIP`)

  let cdSize = tv.getUint32(eocd + 12, true), cdOffset = tv.getUint32(eocd + 16, true), cdLimit = tailStart + eocd
  if (eocd >= 20 && tv.getUint32(eocd - 20, true) === 0x07064b50) {
    if (tv.getUint32(eocd - 4, true) > 1) fail(`${label}是分卷 ZIP 压缩包，请合并为单个标准 ZIP`)
    const z64Off = Number(tv.getBigUint64(eocd - 12, true))
    if (!Number.isSafeInteger(z64Off) || z64Off < 0 || z64Off + 56 > file.size) fail(`${label}的 ZIP64 目录头损坏`)
    const zv = dv(await sliceBytes(file, z64Off, z64Off + 56, label))
    if (zv.getUint32(0, true) !== 0x06064b50) fail(`${label}的 ZIP64 目录记录无效`)
    cdSize = Number(zv.getBigUint64(40, true)); cdOffset = Number(zv.getBigUint64(48, true)); cdLimit = z64Off
  }
  if (!Number.isSafeInteger(cdSize) || !Number.isSafeInteger(cdOffset) || cdOffset < 0 || cdSize < 0 || cdOffset + cdSize > cdLimit) {
    fail(`${label}的 ZIP 中央目录偏移异常，文件可能已损坏`)
  }
  if (cdSize > MAX_CD) fail(`${label}包含的文件条目过多，超过限制`)

  const cd = await sliceBytes(file, cdOffset, cdOffset + cdSize, label)
  const view = dv(cd)
  const entries: ZipEntry[] = []
  for (let cur = 0; cur < cd.byteLength;) {
    if (cur + 46 > cd.byteLength || view.getUint32(cur, true) !== 0x02014b50) fail(`${label}的 ZIP 中央目录条目损坏`)
    const flag = view.getUint16(cur + 8, true), method = view.getUint16(cur + 10, true)
    let compressedSize = view.getUint32(cur + 20, true), uncompressedSize = view.getUint32(cur + 24, true)
    const nameLen = view.getUint16(cur + 28, true), extraLen = view.getUint16(cur + 30, true)
    const end = cur + 46 + nameLen + extraLen + view.getUint16(cur + 32, true)
    if (end > cd.byteLength) fail(`${label}的 ZIP 目录条目长度越界`)
    let headerOffset = view.getUint32(cur + 42, true)

    if (uncompressedSize === 0xffffffff || compressedSize === 0xffffffff || headerOffset === 0xffffffff) {
      for (let p = cur + 46 + nameLen, extraEnd = p + extraLen; p + 4 <= extraEnd;) {
        const id = view.getUint16(p, true), next = p + 4 + view.getUint16(p + 2, true)
        if (next > extraEnd) break
        if (id === 0x0001) {
          let zp = p + 4
          if (uncompressedSize === 0xffffffff && zp + 8 <= next) { uncompressedSize = Number(view.getBigUint64(zp, true)); zp += 8 }
          if (compressedSize === 0xffffffff && zp + 8 <= next) { compressedSize = Number(view.getBigUint64(zp, true)); zp += 8 }
          if (headerOffset === 0xffffffff && zp + 8 <= next) headerOffset = Number(view.getBigUint64(zp, true))
          break
        }
        p = next
      }
    }

    const normalized = utf8.decode(cd.subarray(cur + 46, cur + 46 + nameLen)).replace(/\\/g, '/')
    const parts = normalized.split('/').filter((s) => s && s !== '.')
    const rawName = parts.join('/')
    if (flag & 0x1) fail(`${label}包含加密文件: ${rawName || normalized}`)
    if (parts.length) {
      const isDir = normalized.endsWith('/') || ((view.getUint32(cur + 38, true) >>> 16) & 0o170000) === 0o040000
      entries.push({ rawName, parts, isDir, method, compressedSize, uncompressedSize, headerOffset })
    }
    cur = end
  }
  return entries
}

async function inflateBounded(input: Uint8Array<ArrayBuffer>, format: CompressionFormat, maxBytes: number): Promise<Uint8Array<ArrayBuffer>> {
  const reader = new Blob([input]).stream().pipeThrough(new DecompressionStream(format)).getReader()
  const chunks: Uint8Array[] = []
  let total = 0
  try {
    for (;;) {
      const { done, value } = await reader.read()
      if (done) break
      if ((total += value.byteLength) > maxBytes) { await reader.cancel().catch(() => {}); throw new RangeError('TOO_LARGE') }
      chunks.push(value)
    }
  } finally { reader.releaseLock() }
  const out = new Uint8Array(total)
  for (let i = 0, off = 0; i < chunks.length; i += 1) { out.set(chunks[i]!, off); off += chunks[i]!.byteLength }
  return out
}

async function readEntryBytes(file: File, entry: ZipEntry, maxBytes: number, tooLargeMsg: string): Promise<Uint8Array<ArrayBuffer> | null> {
  if (entry.headerOffset < 0 || entry.headerOffset + 30 > file.size) fail(`压缩包已损坏，条目偏移越界: ${entry.rawName}`)
  const lv = dv(await sliceBytes(file, entry.headerOffset, entry.headerOffset + 30, '压缩包'))
  if (lv.getUint32(0, true) !== 0x04034b50) fail(`压缩包本地文件头损坏: ${entry.rawName}`)
  const start = entry.headerOffset + 30 + lv.getUint16(26, true) + lv.getUint16(28, true), end = start + entry.compressedSize
  if (entry.compressedSize < 0 || end > file.size) fail(`压缩包数据不完整: ${entry.rawName}`)
  if (entry.method === 0) return entry.compressedSize > maxBytes ? fail(tooLargeMsg) : sliceBytes(file, start, end, '压缩包')
  if (entry.method !== 8 || typeof DecompressionStream === 'undefined') return null
  try { return await inflateBounded(await sliceBytes(file, start, end, '压缩包'), 'deflate-raw', maxBytes) }
  catch (err) { return err instanceof RangeError && err.message === 'TOO_LARGE' ? fail(tooLargeMsg) : fail(`压缩包数据损坏，无法解压 ${entry.rawName}`) }
}

const need = (v: DataView, end: number) => { if (end > v.byteLength) throw new RangeError('EOF'); return end }
const readNbtStr = (v: DataView, pos: number): [string, number] => {
  const len = v.getUint16(need(v, pos + 2) - 2, false)
  const end = need(v, pos + 2 + len)
  return [utf8.decode(new Uint8Array(v.buffer, v.byteOffset + pos + 2, len)), end]
}

function scanCompound(v: DataView, pos: number, depth: number, onEntry?: (t: number, name: string, p: number) => number | null): number {
  if (depth > 512) throw new RangeError('Depth')
  for (let cur = pos;;) {
    const type = v.getUint8(need(v, cur + 1) - 1); cur += 1
    if (type === 0) return cur
    const [name, next] = readNbtStr(v, cur)
    cur = onEntry?.(type, name, next) ?? skipNbt(v, next, type, depth + 1)
  }
}

function skipNbt(v: DataView, pos: number, type: number, depth: number): number {
  if (depth > 512) throw new RangeError('Depth')
  if (NBT_FIXED[type]) return need(v, pos + NBT_FIXED[type]!)
  if (type === 8) return readNbtStr(v, pos)[1]
  if (type === 7 || type === 11 || type === 12) {
    const len = v.getInt32(need(v, pos + 4) - 4, false)
    if (len < 0) throw new RangeError('EOF')
    return need(v, pos + 4 + len * (type === 7 ? 1 : type === 11 ? 4 : 8))
  }
  if (type === 9) {
    const elemType = v.getUint8(need(v, pos + 5) - 5), count = v.getInt32(pos + 1, false)
    let cur = pos + 5
    if (count <= 0) return cur
    if (elemType === 0) throw new RangeError('Bad list')
    if (NBT_FIXED[elemType]) return need(v, cur + count * NBT_FIXED[elemType]!)
    for (let i = 0; i < count; i += 1) cur = skipNbt(v, cur, elemType, depth + 1)
    return cur
  }
  if (type === 10) return scanCompound(v, pos, depth)
  throw new RangeError('Bad tag')
}

function parseLevelDat(raw: Uint8Array): { hasData: boolean; versionName: string | null } {
  const v = dv(raw)
  if (v.byteLength < 4 || v.getUint8(0) !== 10) throw new RangeError('Not compound')
  let hasData = false, versionName: string | null = null
  scanCompound(v, readNbtStr(v, 1)[1], 0, (t, name, p) => name !== 'Data' || t !== 10 ? null : (
    hasData = true,
    scanCompound(v, p, 1, (dt, dName, dp) => dName !== 'Version' || dt !== 10 ? null : scanCompound(v, dp, 2, (vt, vName, vp) => {
      if (vName !== 'Name' || vt !== 8) return null
      const [val, next] = readNbtStr(v, vp); versionName = val.trim(); return next
    }))
  ))
  return { hasData, versionName }
}

export async function inspectMapZip(file: File): Promise<MapZipDiagResult> {
  try {
    const entries = await readEntries(file, '地图文件')
    let fileCount = 0
    for (const entry of entries) {
      if (!MAP_METHODS.has(entry.method)) fail(`地图压缩包使用了不支持的压缩算法（${METHOD_NAMES[entry.method] ?? `算法 #${entry.method}`}），请使用标准 ZIP 重新打包: ${entry.rawName}`)
      if (!entry.isDir) fileCount += 1
    }
    if (!fileCount) fail('地图压缩包为空，未包含任何文件')

    const topLevel = new Set(entries.map((e) => e.parts[0]!))
    const wrapped = topLevel.size === 1 && !entries.some((e) => e.parts.length === 1 && !e.isDir)
    const levelDats: Array<{ entry: ZipEntry; unwrapped: string[] }> = []
    let hasPackMcmeta = false, hasMcworld = false, hasWorldChild = false
    for (const entry of entries) {
      const unwrapped = wrapped ? entry.parts.slice(1) : entry.parts
      if (!unwrapped.length) continue
      if (unwrapped[0] === 'world') hasWorldChild = true
      if (entry.isDir) continue
      const base = unwrapped[unwrapped.length - 1]!
      if (base === 'level.dat') levelDats.push({ entry, unwrapped })
      else if (unwrapped.length === 1 && base === 'pack.mcmeta') hasPackMcmeta = true
      else if (base.toLowerCase().endsWith('.mcworld')) hasMcworld = true
    }
    if (!levelDats.length) {
      fail(`地图压缩包中未找到 level.dat${hasPackMcmeta ? '（检测到 pack.mcmeta，这似乎是玩家资源包而非世界存档）' : hasMcworld ? '（检测到基岩版 .mcworld 文件，仅支持 Minecraft Java 版地图）' : '，请确认上传的是 Minecraft Java 版世界存档'}`)
    }

    const rootLevel = levelDats.find((item) => item.unwrapped.length === 1)
    let selected: ZipEntry
    if (rootLevel) {
      if (hasWorldChild) fail('压缩包根目录同时包含 level.dat 和 world 目录，世界目录结构冲突')
      selected = rootLevel.entry
    } else {
      const shallow = levelDats.filter((item) => item.unwrapped.length === 2).sort((a, b) => a.unwrapped.join('/').localeCompare(b.unwrapped.join('/')))[0]
      if (!shallow) {
        const example = [...levelDats].sort((a, b) => a.entry.parts.length - b.entry.parts.length || a.entry.rawName.localeCompare(b.entry.rawName))[0]!.entry.rawName
        fail(`检测到 level.dat 位于“${example}”，目录层级过深${topLevel.has('__MACOSX') ? '（包含 __MACOSX 目录导致外层文件夹无法自动展开，请直接打包世界目录内容）' : '，请确保 level.dat 位于压缩包根目录或一级世界目录内'}`)
      }
      selected = shallow.entry
    }

    const sizeErr = `无法从 ${selected.rawName} 读取版本：文件大小超过 16 MiB 限制`
    if (selected.uncompressedSize > MAX_LEVEL_DAT) fail(sizeErr)
    let raw = await readEntryBytes(file, selected, MAX_LEVEL_DAT, sizeErr)
    if (raw === null || (hasPrefix(raw, [0x1f, 0x8b]) && typeof DecompressionStream === 'undefined')) {
      return { ok: true, mcVersion: null, javaMajor: null }
    }
    if (hasPrefix(raw, [0x1f, 0x8b])) {
      try { raw = await inflateBounded(raw, 'gzip', MAX_LEVEL_DAT) }
      catch (err) { return err instanceof RangeError && err.message === 'TOO_LARGE' ? fail(sizeErr) : fail(`无法解析 ${selected.rawName}：GZip 数据已损坏`) }
    }
    if (raw.byteLength >= 9) {
      const bv = dv(raw), ver = bv.getUint32(0, true)
      if (ver >= 1 && ver <= 32 && bv.getUint32(4, true) === raw.byteLength - 8 && raw[8] === 0x0a) {
        fail(`检测到 ${selected.rawName} 为 Minecraft 基岩版存档格式，当前仅支持 Java 版地图`)
      }
    }
    let parsed: { hasData: boolean; versionName: string | null }
    try { parsed = parseLevelDat(raw) }
    catch { return fail(`无法解析 ${selected.rawName}：不是有效的 Minecraft Java 版存档文件或文件已损坏`) }
    if (!parsed.hasData) fail(`${selected.rawName} 缺少有效的世界 Data 结构，无法识别版本`)
    if (!parsed.versionName) fail(`${selected.rawName} 中未记录版本号（常见于 Minecraft 1.8.9 及更早存档），无法自动识别版本`)
    if (!VERSION_PATTERN.test(parsed.versionName)) fail(`地图版本“${parsed.versionName}”不受支持（仅支持正式发布版本，不支持快照或实验版）`)
    const javaMajor = requiredJavaMajor(parsed.versionName)
    if (javaMajor === null) fail(`Minecraft ${parsed.versionName} 不在当前 Paper Java 兼容表中（支持 1.7.10–1.21.11 及 26.1+）`)
    return { ok: true, mcVersion: parsed.versionName, javaMajor }
  } catch (err) {
    return { ok: false, message: err instanceof DiagAbort ? err.message : '无法预检地图压缩包' }
  }
}

export async function inspectResourcePackZip(file: File): Promise<ResourcePackZipDiagResult> {
  try {
    const entries = await readEntries(file, '玩家资源包')
    const rootMeta: ZipEntry[] = []
    let nestedMeta = '', hasLevelDat = false
    for (const entry of entries) {
      if (entry.isDir) continue
      const base = entry.parts[entry.parts.length - 1]!
      if (entry.parts.length === 1 && base === 'pack.mcmeta') rootMeta.push(entry)
      else if (base === 'pack.mcmeta' && !nestedMeta) nestedMeta = entry.rawName
      else if (base === 'level.dat') hasLevelDat = true
    }
    if (rootMeta.length > 1) fail('资源包 ZIP 根目录包含重复的 pack.mcmeta')
    const metaEntry = rootMeta[0]
    if (!metaEntry) {
      const detail = nestedMeta
        ? `（检测到位于“${nestedMeta}”，请直接打包资源包根目录内容，不要多套一层文件夹）`
        : hasLevelDat ? '（检测到 level.dat，这似乎是世界存档而非玩家资源包）' : ''
      fail(detail ? `资源包 ZIP 根目录未找到 pack.mcmeta${detail}` : '资源包 ZIP 根目录必须且只能包含一个 pack.mcmeta')
    }
    const raw = await readEntryBytes(file, metaEntry, MAX_MCMETA, 'pack.mcmeta 文件过大（超过 1 MiB）')
    if (raw === null) return { ok: true, packFormat: null }
    let format: unknown
    try {
      const pack = (JSON.parse(utf8.decode(raw).replace(/^\uFEFF/, '')) as Record<string, unknown>)?.pack as Record<string, unknown> | undefined
      if (!pack || typeof pack !== 'object' || Array.isArray(pack)) throw new TypeError('Bad pack')
      format = pack.pack_format ?? (Array.isArray(pack.min_format) ? pack.min_format[0] : pack.min_format)
    } catch { return fail('pack.mcmeta 不是有效的资源包元数据') }
    if (typeof format !== 'number' || !Number.isInteger(format) || format < 1) fail('pack.mcmeta 中的 pack_format 必须是正整数')
    return { ok: true, packFormat: format }
  } catch (err) {
    return { ok: false, message: err instanceof DiagAbort ? err.message : '客户端资源包不是有效的 ZIP' }
  }
}
