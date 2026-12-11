import { describe, expect, it } from 'vitest'

import {
  buildJavaLevelDat,
  buildStoredZip,
  makeTestMapZipFile,
  makeTestResourcePackZipFile,
} from '../testZipFixtures'
import { inspectMapZip, inspectResourcePackZip } from './zipDiag'

async function compress(data: Uint8Array, format: CompressionFormat): Promise<Uint8Array> {
  const copy = new Uint8Array(data.byteLength)
  copy.set(data)
  return new Uint8Array(await new Response(new Blob([copy]).stream().pipeThrough(new CompressionStream(format))).arrayBuffer())
}

const bedrockBytes = (() => {
  const buf = new Uint8Array(12); const v = new DataView(buf.buffer)
  v.setUint32(0, 10, true); v.setUint32(4, 4, true); buf[8] = 0x0a
  return buf
})()

describe('inspectMapZip & inspectResourcePackZip', () => {
  it('detects version from gzipped + deflated level.dat', async () => {
    const gz = await compress(buildJavaLevelDat('1.21.4', 4189), 'gzip')
    const deflated = await compress(gz, 'deflate-raw')
    const zip = buildStoredZip([
      { name: 'MyMap/world/level.dat', data: deflated, method: 8, uncompressedSizeOverride: gz.byteLength },
    ])
    await expect(inspectMapZip(new File([zip], 'MyMap.zip'))).resolves.toEqual({
      ok: true, mcVersion: '1.21.4', javaMajor: 21,
    })
  })

  it.each([
    ['RAR header', new File([new Uint8Array([0x52, 0x61, 0x72, 0x21, 0x1a, 0x07, 1])], 'a.zip'), 'RAR'],
    ['7z header', new File([new Uint8Array([0x37, 0x7a, 0xbc, 0xaf, 0x27, 0x1c, 0])], 'a.zip'), '7z'],
    ['truncated ZIP', new File([new Uint8Array([0x50, 0x4b, 0x03, 0x04, 1, 2])], 'a.zip'), '目录尾记录缺失'],
    ['encrypted entry', new File([buildStoredZip([{ name: 'level.dat', data: 'x', flag: 0x1 }])], 'a.zip'), '加密'],
    ['Deflate64 entry', new File([buildStoredZip([{ name: 'r.mca', data: 'x', method: 9 }])], 'a.zip'), 'Deflate64'],
    ['pack as map', makeTestResourcePackZipFile('a.zip'), 'pack.mcmeta'],
    ['__MACOSX nested', new File([buildStoredZip([{ name: 'S/world/level.dat', data: buildJavaLevelDat('1.20.4') }, { name: '__MACOSX/._S', data: 'x' }])], 'a.zip'), '__MACOSX'],
    ['root + world conflict', new File([buildStoredZip([{ name: 'level.dat', data: buildJavaLevelDat('1.20.4') }, { name: 'world/x', data: 'x' }])], 'a.zip'), '同时包含 level.dat 和 world 目录'],
    ['Bedrock save', new File([buildStoredZip([{ name: 'level.dat', data: bedrockBytes }])], 'a.zip'), '基岩版'],
    ['legacy 1.8 save', new File([buildStoredZip([{ name: 'level.dat', data: buildJavaLevelDat(undefined) }])], 'a.zip'), '1.8.9'],
    ['snapshot version', makeTestMapZipFile('a.zip', '24w14a'), '24w14a'],
    ['unsupported release', makeTestMapZipFile('a.zip', '1.6.4'), '1.6.4'],
  ])('diagnoses map %s ahead of upload', async (_case, file, snippet) => {
    await expect(inspectMapZip(file)).resolves.toMatchObject({
      ok: false, message: expect.stringContaining(snippet),
    })
  })

  it('validates resource pack metadata and diagnoses nested or misplaced packs', async () => {
    await expect(inspectResourcePackZip(makeTestResourcePackZipFile('ok.zip', 34))).resolves.toEqual({ ok: true, packFormat: 34 })
    const nested = new File([buildStoredZip([{ name: 'MyPack/pack.mcmeta', data: '{"pack":{"pack_format":22}}' }])], 'nested.zip')
    await expect(inspectResourcePackZip(nested)).resolves.toMatchObject({ ok: false, message: expect.stringContaining('MyPack/pack.mcmeta') })
    await expect(inspectResourcePackZip(makeTestMapZipFile('world.zip'))).resolves.toMatchObject({ ok: false, message: expect.stringContaining('level.dat') })
  })
})
