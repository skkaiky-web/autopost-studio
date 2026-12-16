import {test} from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {fileURLToPath} from 'node:url';
import {createHash} from 'node:crypto';
import {build} from 'esbuild';
import {Miniflare, convertV4MiniflareOptions} from 'miniflare';

test('real local Workers/R2 runtime validates SHA-256, streams video, and serves byte ranges', async () => {
  const output = await build({entryPoints: [fileURLToPath(new URL('../worker.mjs', import.meta.url))], bundle: true, write: false, format: 'esm', platform: 'browser'});
  const mf = new Miniflare(convertV4MiniflareOptions({workers: [{name: 'autopost-test', modules: true, script: output.outputFiles[0].text, compatibilityDate: '2026-10-06',
    r2Buckets: ['MEDIA'], d1Databases: ['DB'], bindings: {PUBLIC_URL: 'https://auth.example.test',
      ENCRYPTION_KEY: Buffer.alloc(32, 7).toString('base64'), INSTAGRAM_CLIENT_ID: '123', INSTAGRAM_CLIENT_SECRET: 'fixture', GRAPH_VERSION: 'v26.0'}}]}));
  try {
    const db = await mf.getD1Database('DB');
    const schema = readFileSync(new URL('../schema.sql', import.meta.url), 'utf8');
    for (const sql of schema.split(';').filter(s => s.trim())) await db.prepare(sql).run();
    const secret = 's'.repeat(43), grant = 'g'.repeat(43);
    await db.prepare('INSERT INTO grants(id,provider,secret_hash,payload,expires) VALUES (?,?,?,?,?)')
      .bind(grant, 'instagram', createHash('sha256').update(secret).digest('base64'), '', Math.floor(Date.now()/1000) + 9000).run();
    const bytes = Buffer.from('test-real-r2-video'), base = 'https://auth.example.test';
    const path = '/grants/' + grant + '/media/12345678-1234-1234-1234-123456789abc';
    const headers = {Authorization: 'Bearer ' + secret};
    const reserve = await mf.dispatchFetch(base + path, {method: 'POST', headers, body: JSON.stringify({size: bytes.length, sha256: createHash('sha256').update(bytes).digest('hex')})});
    assert.equal(reserve.status, 200);
    const media = await reserve.json();
    const bad = await mf.dispatchFetch(base + path, {method: 'PUT', headers: {...headers, 'Content-Length': String(bytes.length)}, body: Buffer.alloc(bytes.length, 1)});
    assert.equal(bad.status, 400);
    const put = await mf.dispatchFetch(base + path, {method: 'PUT', headers: {...headers, 'Content-Length': String(bytes.length)}, body: bytes});
    assert.equal(put.status, 200, await put.text());
    const read = await mf.dispatchFetch(media.video_url, {headers: {Range: 'bytes=5-8'}});
    assert.equal(read.status, 206);
    assert.equal(await read.text(), 'real');
    const head = await mf.dispatchFetch(media.video_url, {method: 'HEAD'});
    assert.equal(head.headers.get('Content-Length'), String(bytes.length));
    await mf.dispatchFetch(base + path, {method: 'DELETE', headers});
    assert.equal((await mf.dispatchFetch(media.video_url)).status, 404);
  } finally { await mf.dispose(); }
});
