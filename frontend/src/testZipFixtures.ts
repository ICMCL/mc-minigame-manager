const enc = new TextEncoder()

export interface TestZipEntry {
  name: string; data?: Uint8Array | string; flag?: number
  method?: number; externalAttr?: number; uncompressedSizeOverride?: number
}

function concat(parts: Uint8Array[]): Uint8Array<ArrayBuffer> {
  const out = new Uint8Array(new ArrayBuffer(parts.reduce((s, p) => s + p.byteLength, 0)))
  for (let i = 0, off = 0; i < parts.length; i += 1) { out.set(parts[i]!, off); off += parts[i]!.byteLength }
  return out
}

export function buildStoredZip(entries: TestZipEntry[]): Uint8Array<ArrayBuffer> {
  const locals: Uint8Array[] = [], centrals: Uint8Array[] = []
  let offset = 0
  for (const e of entries) {
    const name = enc.encode(e.name)
    const data = e.data === undefined ? new Uint8Array(0) : typeof e.data === 'string' ? enc.encode(e.data) : e.data
    const flag = e.flag ?? 0x800, method = e.method ?? 0, uSize = e.uncompressedSizeOverride ?? data.byteLength
    const lh = new Uint8Array(30 + name.byteLength), lv = new DataView(lh.buffer)
    lv.setUint32(0, 0x04034b50, true); lv.setUint16(4, 20, true); lv.setUint16(6, flag, true); lv.setUint16(8, method, true)
    lv.setUint32(18, data.byteLength, true); lv.setUint32(22, uSize, true); lv.setUint16(26, name.byteLength, true); lh.set(name, 30)
    const ch = new Uint8Array(46 + name.byteLength), cv = new DataView(ch.buffer)
    cv.setUint32(0, 0x02014b50, true); cv.setUint16(4, 0x0314, true); cv.setUint16(6, 20, true); cv.setUint16(8, flag, true); cv.setUint16(10, method, true)
    cv.setUint32(20, data.byteLength, true); cv.setUint32(24, uSize, true); cv.setUint16(28, name.byteLength, true)
    cv.setUint32(38, e.externalAttr ?? 0, true); cv.setUint32(42, offset, true); ch.set(name, 46)
    locals.push(lh, data); centrals.push(ch); offset += lh.byteLength + data.byteLength
  }
  const cdSize = centrals.reduce((s, p) => s + p.byteLength, 0), eocd = new Uint8Array(22), ev = new DataView(eocd.buffer)
  ev.setUint32(0, 0x06054b50, true); ev.setUint16(8, entries.length, true); ev.setUint16(10, entries.length, true)
  ev.setUint32(12, cdSize, true); ev.setUint32(16, offset, true)
  return concat([...locals, ...centrals, eocd])
}

const nbtStr = (s: string) => { const b = enc.encode(s), o = new Uint8Array(2 + b.byteLength); new DataView(o.buffer).setUint16(0, b.byteLength, false); o.set(b, 2); return o }

export function buildJavaLevelDat(versionName?: string, dataVersion = 3700): Uint8Array<ArrayBuffer> {
  const dv = new Uint8Array(4); new DataView(dv.buffer).setInt32(0, dataVersion, false)
  const ver = versionName === undefined ? [] : [new Uint8Array([10]), nbtStr('Version'), new Uint8Array([8]), nbtStr('Name'), nbtStr(versionName), new Uint8Array([0])]
  return concat([new Uint8Array([10]), nbtStr(''), new Uint8Array([10]), nbtStr('Data'), new Uint8Array([3]), nbtStr('DataVersion'), dv, ...ver, new Uint8Array([0, 0])])
}

export const makeTestMapZipFile = (fileName = 'Castle.zip', mcVersion = '1.20.4', levelPath = 'world/level.dat') =>
  new File([buildStoredZip([{ name: levelPath, data: buildJavaLevelDat(mcVersion) }])], fileName, { type: 'application/zip' })

export const makeTestResourcePackZipFile = (fileName = 'Textures.zip', packFormat = 22) =>
  new File([buildStoredZip([{ name: 'pack.mcmeta', data: JSON.stringify({ pack: { pack_format: packFormat, description: 'Test pack' } }) }])], fileName, { type: 'application/zip' })
