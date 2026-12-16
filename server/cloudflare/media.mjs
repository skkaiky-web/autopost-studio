// Temporary, private R2 staging for Instagram Login's video_url workflow.
// No public bucket: only expiring, unguessable read URLs for a reviewed upload.
export const MAX_MEDIA_BYTES = 95 * 1024 * 1024;
const json = (data, status = 200) => Response.json(data, {status, headers: {'Cache-Control': 'no-store'}});
const bad = (status, error) => json({error}, status);
const keyFor = row => 'instagram/' + row.grant_id + '/' + row.id;
export async function cleanupMedia(env, now) {
  if (!env.MEDIA) return;
  const {results} = await env.DB.prepare('SELECT * FROM media WHERE expires<=? LIMIT 100').bind(now).all();
  for (const row of results) {
    await env.MEDIA.delete(keyFor(row));
    await env.DB.prepare('DELETE FROM media WHERE grant_id=? AND id=? AND expires<=?').bind(row.grant_id, row.id, now).run();
  }
}
export async function mediaRoute(request, env, now, auth) {
  const url = new URL(request.url);
  const read = url.pathname.match(/^\/media\/([\w-]{43})$/);
  const write = url.pathname.match(/^\/grants\/([\w-]{43})\/media\/([a-f0-9-]{36})$/);
  if (!read && !write) return null;
  if (!env.MEDIA) return bad(503, 'O armazenamento temporário dos Reels ainda precisa ser ativado pelo responsável pelo AutoPost.');
  if (read) {
    if (!['GET', 'HEAD'].includes(request.method)) return bad(405, 'Método inválido.');
    const row = await env.DB.prepare("SELECT media.* FROM media JOIN grants ON grants.id=media.grant_id WHERE media.read_hash=? AND media.expires>? AND grants.expires>? AND media.status='ready'").bind(await auth.hash(read[1]), now, now).first();
    if (!row) return bad(404, 'Vídeo indisponível.');
    let range;
    const header = request.headers.get('Range');
    if (header) {
      const match = /^bytes=(\d+)-(\d*)$/.exec(header);
      if (!match) return new Response(null, {status: 416});
      const start = Number(match[1]), end = match[2] ? Number(match[2]) : row.size - 1;
      if (!Number.isSafeInteger(start) || !Number.isSafeInteger(end) || start > end || start >= row.size) return new Response(null, {status: 416});
      range = {offset: start, length: Math.min(end, row.size - 1) - start + 1};
    }
    const object = request.method === 'HEAD' ? await env.MEDIA.head(keyFor(row)) : await env.MEDIA.get(keyFor(row), range ? {range} : undefined);
    if (!object || object.size !== row.size) return bad(404, 'Vídeo indisponível.');
    const headers = {'Content-Type': 'video/mp4', 'Content-Length': String(range?.length ?? row.size),
      'Accept-Ranges': 'bytes', 'Cache-Control': 'private, no-store', 'Referrer-Policy': 'no-referrer',
      'X-Content-Type-Options': 'nosniff', 'X-Robots-Tag': 'noindex, nofollow'};
    if (range) headers['Content-Range'] = `bytes ${range.offset}-${range.offset + range.length - 1}/${row.size}`;
    return new Response(request.method === 'HEAD' ? null : object.body, {status: range ? 206 : 200, headers});
  }
  const grant = await auth.grant(write[1]);
  if (grant.provider !== 'instagram') return bad(403, 'Destino inválido.');
  const id = write[2], gid = write[1];
  let row = await env.DB.prepare('SELECT * FROM media WHERE grant_id=? AND id=?').bind(gid, id).first();
  const view = async () => ({status: row.status, size: row.size, sha256: row.sha256, expires_at: row.expires,
    video_url: env.PUBLIC_URL.replace(/\/$/, '') + '/media/' + (await auth.unseal(row.payload, 'media:' + gid + ':' + id)).read_secret});
  if (request.method === 'POST') {
    if (Number(request.headers.get('Content-Length')) > 2048) return bad(413, 'Pedido muito grande.');
    const body = await request.json();
    if (!Number.isSafeInteger(body.size) || body.size < 1 || body.size > MAX_MEDIA_BYTES || !/^[a-f0-9]{64}$/.test(body.sha256 || '')) return bad(400, 'Use um MP4 de até 95 MiB.');
    if (!row) {
      await cleanupMedia(env, now);
      const secret = auth.random();
      await env.DB.prepare("INSERT INTO media(grant_id,id,size,sha256,status,read_hash,payload,expires) SELECT ?,?,?,?,'pending',?,?,? WHERE (SELECT count(*) FROM media)<4 AND (SELECT count(*) FROM media WHERE grant_id=?)<1 ON CONFLICT(grant_id,id) DO NOTHING").bind(gid, id, body.size, body.sha256, await auth.hash(secret), await auth.seal({read_secret: secret}, 'media:' + gid + ':' + id), now + 7200, gid).run();
      row = await env.DB.prepare('SELECT * FROM media WHERE grant_id=? AND id=?').bind(gid, id).first();
      // This is storage occupancy, not a per-minute request limit. Retrying in
      // 60 seconds cannot free another job's reservation.
      if (!row) return json({code: 'media_busy', error: 'Há outro envio temporário em andamento. Aguarde a limpeza ou conclua o pedido.'}, 409);
    }
    if (row.size !== body.size || row.sha256 !== body.sha256) return bad(409, 'O vídeo difere do pedido original.');
    if (row.expires <= now) return bad(410, 'Envio temporário expirado.');
    return json(await view());
  }
  if (!row) return bad(404, 'Envio não encontrado.');
  if (request.method === 'DELETE') {
    // Revoke the URL before deleting; retain a tombstone until scheduled cleanup.
    await env.DB.prepare("UPDATE media SET status='deleted',expires=? WHERE grant_id=? AND id=?").bind(now, gid, id).run();
    await env.MEDIA.delete(keyFor(row));
    return json({deleted: true});
  }
  if (row.expires <= now || row.status === 'deleted') return bad(410, 'Envio temporário expirado.');
  if (request.method === 'GET') return json(await view());
  if (request.method !== 'PUT') return bad(405, 'Método inválido.');
  if (Number(request.headers.get('Content-Length')) !== row.size) return bad(400, 'Tamanho do vídeo incompatível.');
  if (row.status !== 'ready') {
    // R2 validates the checksum while streaming; no full video in Worker memory.
    try {
      const object = await env.MEDIA.put(keyFor(row), request.body, {sha256: row.sha256, httpMetadata: {contentType: 'video/mp4'}});
      if (!object || object.size !== row.size) return bad(400, 'Arquivo incompleto.');
    } catch { return bad(400, 'Não foi possível validar os bytes do vídeo. Reenvie o mesmo pedido.'); }
    const saved = await env.DB.prepare("UPDATE media SET status='ready' WHERE grant_id=? AND id=? AND status='pending' AND expires>?").bind(gid, id, now).run();
    if (!saved.meta.changes) return bad(409, 'O envio foi cancelado durante o carregamento.');
    row.status = 'ready';
  }
  return json(await view());
}
