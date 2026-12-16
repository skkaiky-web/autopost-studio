import {test} from 'node:test';
import assert from 'node:assert/strict';
import {DatabaseSync} from 'node:sqlite';
import {readFileSync} from 'node:fs';
import {createHash} from 'node:crypto';
import {cleanupMedia} from '../media.mjs';
import {createWorker, seal, unseal, parseProviderJSON} from '../worker.mjs';
import * as tt from '../tiktok.mjs';

test('TikTok desktop PKCE is bound to session, one-use and refresh rotates encrypted tokens', async () => {
  let now = 1800000000;
  const env = {...fixture().env,TIKTOK_CLIENT_KEY:'key-test',TIKTOK_CLIENT_SECRET:'secret-test'};
  const seen = [];
  const worker = createWorker(async (url, options) => {
    seen.push({url,options});
    if (url.includes('/oauth/token/')) {
      const refresh = options.body.get('grant_type') === 'refresh_token';
      if (refresh) assert.equal(options.body.get('refresh_token'),'refresh-first');
      else assert.equal(options.body.get('code_verifier'),'v'.repeat(64));
      return Response.json({open_id:'user-open-id', access_token:refresh ? 'access-second':'access-first',
        refresh_token:refresh ? 'refresh-second':'refresh-first',expires_in:86400,refresh_expires_in:31536000,
        scope:'user.info.basic,video.publish',token_type:'Bearer'});
    }
    assert.equal(options.headers.Authorization,'Bearer access-first');
    return Response.json({data:{user:{open_id:'user-open-id',display_name:'Creator'}},error:{code:'ok'}});
  },() => now);
  const send = async (path, method='GET', secret='', body) => worker.fetch(new Request(env.PUBLIC_URL + path,
    {method,headers:secret ? {Authorization:'Bearer ' + secret}:{},...(body ? {body:JSON.stringify(body)}:{})}),env);
  const body = {redirect_uri:'http://127.0.0.1:12345/oauth/tiktok/callback/',code_challenge:await tt.challenge('v'.repeat(64))};
  assert.deepEqual((await (await send('/capabilities')).json()).tiktok,{login:true,publish:true,public_posting:false});
  env.TIKTOK_PUBLIC_POSTING_APPROVED = 'true';
  assert.equal((await (await send('/capabilities')).json()).tiktok.public_posting,true);
  delete env.TIKTOK_PUBLIC_POSTING_APPROVED;
  assert.equal((await send('/oauth/start/tiktok','POST','',{...body,redirect_uri:'https://evil.example/callback/'})).status,400);
  const start = await (await send('/oauth/start/tiktok','POST','',body)).json();
  const url = new URL(start.authorize_url);
  assert.equal(url.origin,'https://www.tiktok.com');
  assert.equal(url.searchParams.get('code_challenge'),body.code_challenge);
  const complete = '/oauth/tiktok/complete/' + start.session_id;
  const answer = {state:url.searchParams.get('state'),code:'fixture-code',code_verifier:'v'.repeat(64)};
  assert.equal((await send(complete,'POST',start.poll_secret,{...answer,code_verifier:'x'.repeat(64)})).status,400);
  assert.equal((await send(complete,'POST',start.poll_secret,{...answer,state:'wrong'})).status,400);
  assert.equal((await send(complete,'POST',start.poll_secret,answer)).status,200);
  assert.equal((await send(complete,'POST',start.poll_secret,answer)).status,409);
  const account = (await (await send('/oauth/poll/' + start.session_id,'GET',start.poll_secret)).json()).account;
  const access = '/grants/' + account.grant_id + '/access';
  assert.equal((await (await send(access,'POST',account.grant_secret)).json()).access_token,'access-first');
  now += 86400;
  assert.equal((await (await send(access,'POST',account.grant_secret)).json()).access_token,'access-second');
  const row = env.DB.sql.prepare('SELECT * FROM grants').get();
  assert.ok(!row.payload.includes('refresh-second'));
  const decrypted = await unseal(env,row.payload,'grant:' + row.id);
  assert.equal(decrypted.refresh_token,'refresh-second');
  assert.equal(seen.filter(c => c.url.includes('/oauth/token/')).length,2);
});

test('TikTok token errors and missing scopes cannot become a successful grant', async () => {
  const env = {TIKTOK_CLIENT_KEY:'test-key',TIKTOK_CLIENT_SECRET:'test-secret'};
  for (const body of [{error:'invalid_request'}, {open_id:'u',access_token:'x',refresh_token:'r',expires_in:86400,
      refresh_expires_in:31536000,token_type:'Bearer',scope:'user.info.basic'}]) {
    await assert.rejects(tt.exchange(env,{redirect_uri:'http://127.0.0.1:12345/oauth/tiktok/callback/'},'code','verifier',
      async () => Response.json(body),1800000000));
  }
});

function facebookFixture(options = {}) {
  const env = {...fixture().env, FACEBOOK_CLIENT_ID: '456', FACEBOOK_CLIENT_SECRET: 'test-secret', GRAPH_VERSION: 'v26.0'};
  const pages = options.pages ?? [{id: '100000000000001', name: 'Demo Cortes', tasks: ['CREATE_CONTENT'], access_token: 'page-private-token'}];
  const calls = [];
  const worker = createWorker(async (target, init) => {
    const url = new URL(target); calls.push({url, init});
    assert.equal(url.hostname, 'graph.facebook.com');
    if (url.pathname.endsWith('/oauth/access_token')) return Response.json({access_token: 'user-token', expires_in: 5184000});
    assert.equal(init.headers.Authorization, 'Bearer user-token');
    if (url.pathname.endsWith('/me/permissions')) return Response.json({data: ['pages_show_list', 'pages_read_engagement', ...(options.missingScope ? [] : ['pages_manage_posts'])].map(permission => ({permission, status: 'granted'}))});
    if (url.pathname.endsWith('/me/accounts')) return Response.json({data: pages});
    throw new Error('Unexpected Facebook endpoint');
  }, () => 1800000000);
  const request = (path, method = 'GET', secret = '', body) => worker.fetch(new Request(env.PUBLIC_URL + path, {method,
    headers: secret ? {Authorization: 'Bearer ' + secret} : {}, ...(body ? {body: JSON.stringify(body)} : {})}), env);
  return {env, calls, request,
    start: async () => (await request('/oauth/start/facebook', 'POST')).json(),
    callback: s => request('/oauth/callback/facebook/?code=fixture-code&state=' + new URL(s.authorize_url).searchParams.get('state')),
    poll: async s => (await request('/oauth/poll/' + s.session_id, 'GET', s.poll_secret)).json(),
  };
}

test('Facebook one-page login stores only encrypted Page token and activates correct provider', async () => {
  const f = facebookFixture();
  const s = await f.start(), url = new URL(s.authorize_url);
  assert.equal(url.origin + url.pathname, 'https://www.facebook.com/v26.0/dialog/oauth');
  assert.equal(url.searchParams.get('client_id'), '456');
  assert.equal((await f.callback(s)).status, 200);
  assert.equal((await f.callback(s)).status, 400);
  const p = await f.poll(s);
  assert.equal(p.account.provider, 'facebook');
  assert.equal(p.account.id, '100000000000001');
  assert.ok(!JSON.stringify(p).includes('page-private-token'));
  const row = f.env.DB.sql.prepare('SELECT * FROM grants').get();
  assert.ok(!row.payload.includes('page-private-token'));
  const access = await (await f.request('/grants/' + p.account.grant_id + '/access', 'POST', p.account.grant_secret)).json();
  assert.equal(access.access_token, 'page-private-token');
  assert.equal(access.provider, 'facebook');
  const caps = await (await f.request('/capabilities')).json();
  assert.equal(caps.facebook.login, true);
  assert.equal(caps.facebook.publish, true);
});

test('Facebook selection only lists authorized Page names and IDs, rejects other Pages and replay', async () => {
  const f = facebookFixture({pages: ['10', '20'].map(id => ({id, name: 'Page ' + id, tasks: ['CREATE_CONTENT'], access_token: 'secret-' + id}))});
  const s = await f.start(); await f.callback(s);
  assert.deepEqual(await f.poll(s), {status: 'select_page', pages: [{id: '10', name: 'Page 10'}, {id: '20', name: 'Page 20'}]});
  const path = '/oauth/select/' + s.session_id;
  assert.equal((await f.request(path, 'POST', 'z'.repeat(43), {page_id: '20'})).status, 401);
  assert.equal((await f.request(path, 'POST', s.poll_secret, {page_id: '99'})).status, 403);
  assert.equal((await f.request(path, 'POST', s.poll_secret, {page_id: '20'})).status, 200);
  assert.equal((await f.request(path, 'POST', s.poll_secret, {page_id: '10'})).status, 409);
  assert.equal((await f.poll(s)).account.id, '20');
  assert.equal(f.env.DB.sql.prepare('SELECT COUNT(*) AS n FROM grants').get().n, 1);
});

test('Facebook refuses missing permissions and profiles without content creation access', async () => {
  for (const [options, reason] of [[{missingScope: true}, 'missing_permissions'], [{pages: []}, 'no_pages'],
    [{pages: [{id: '1', name: 'Read only', tasks: ['ANALYZE'], access_token: 'private'}]}, 'no_pages']]) {
    const f = facebookFixture(options), s = await f.start(); await f.callback(s);
    assert.deepEqual(await f.poll(s), {status: 'failed', reason});
    assert.equal(f.env.DB.sql.prepare('SELECT COUNT(*) AS n FROM grants').get().n, 0);
  }
});

test('Facebook configured flow uses pinned config ID instead of client-supplied scopes', async () => {
  const f = facebookFixture(); f.env.FACEBOOK_CONFIG_ID = '777';
  const url = new URL((await f.start()).authorize_url);
  assert.equal(url.searchParams.get('config_id'), '777');
  assert.equal(url.searchParams.get('override_default_response_type'), 'true');
  assert.equal(url.searchParams.has('scope'), false);
});

// Exercise real SQLite statements, including atomic claims and transaction rollback.
class D1 {
  constructor() { this.sql = new DatabaseSync(':memory:'); this.sql.exec(readFileSync(new URL('../schema.sql', import.meta.url), 'utf8')); }
  prepare(query) {
    const sql = this.sql;
    let values = [];
    const stmt = {
      bind(...v) { values = v; return stmt; },
      async first() { return sql.prepare(query).get(...values) || null; },
      async all() { return {results: sql.prepare(query).all(...values)}; },
      async run() { const result = sql.prepare(query).run(...values); return {meta: {changes: Number(result.changes)}}; },
    };
    return stmt;
  }
  async batch(statements) {
    this.sql.exec('BEGIN');
    try { const result = []; for (const s of statements) result.push(await s.run()); this.sql.exec('COMMIT'); return result; }
    catch (e) { this.sql.exec('ROLLBACK'); throw e; }
  }
}
function fixture(options = {}) {
  let now = 1800000000;
  const calls = [];
  const env = {DB: new D1(), PUBLIC_URL: 'https://auth.example.test', ENCRYPTION_KEY: Buffer.alloc(32, 7).toString('base64'), INSTAGRAM_CLIENT_ID: '123', INSTAGRAM_CLIENT_SECRET: 'fixture-secret', GRAPH_VERSION: 'v25.0'};
  const remote = async (url, init) => {
    calls.push({url, init});
    const path = new URL(url).pathname;
    if (options.rejectEndpoint === path) return Response.json({error: {message: 'private-token-and-code-must-not-leak', code: 190}}, {status: 400});
    if (options.outage) throw new Error('secret-must-not-leak');
    if (path === '/oauth/access_token') {
      const body = JSON.stringify({data: [{access_token: 'short-token', user_id: '42', permissions: options.missingScope ? 'instagram_business_basic' : 'instagram_business_basic,instagram_business_content_publish'}]});
      return new Response(options.longIds ? body.replace('"user_id":"42"', '"user_id":9007199254740993') : body);
    }
    if (path === '/access_token' || path === '/refresh_access_token') return Response.json({access_token: path.includes('refresh') ? 'renewed-token' : 'long-token', expires_in: 5184000});
    if (path.endsWith('/me')) {
      const profile = {id: options.wrongIdentity ? '99' : '42', user_id: '900', username: 'criador', account_type: options.personal ? 'PERSONAL' : 'MEDIA_CREATOR'};
      let body = JSON.stringify(options.wrappedProfile ? {data: [profile]} : profile);
      if (options.longIds) body = body.replace('"id":"42"', '"id":9007199254740993').replace('"user_id":"900"', '"user_id":18000000000000001');
      return new Response(body);
    }
    throw new Error('Unexpected endpoint');
  };
  const worker = createWorker(remote, () => now);
  const request = (path, method = 'GET', secret = '', extraHeaders = {}) => worker.fetch(new Request(env.PUBLIC_URL + path, {method, headers: {...extraHeaders, ...(secret ? {Authorization: 'Bearer ' + secret} : {})}}), env);
  const start = async () => (await request('/oauth/start/instagram', 'POST')).json();
  const callback = s => request('/oauth/callback/instagram/?code=fixture-code&state=' + new URL(s.authorize_url).searchParams.get('state'));
  const poll = s => request('/oauth/poll/' + s.session_id, 'GET', s.poll_secret);
  return {env, worker, calls, request, start, callback, poll, advance(seconds) { now += seconds; }};
}

class MediaBucket {
  data = new Map();
  async put(key, body, options) {
    const bytes = Buffer.from(await new Response(body).arrayBuffer());
    if (createHash('sha256').update(bytes).digest('hex') !== options.sha256) throw new Error('checksum mismatch');
    this.data.set(key, bytes);
    return {size: bytes.length};
  }
  async head(key) { const b = this.data.get(key); return b ? {size: b.length} : null; }
  async get(key, options) {
    const b = this.data.get(key);
    if (!b) return null;
    const r = options?.range;
    return {size: b.length, body: r ? b.subarray(r.offset, r.offset + r.length) : b};
  }
  async delete(key) { this.data.delete(key); }
}
async function mediaFixture() {
  const f = fixture();
  f.env.MEDIA = new MediaBucket();
  const s = await f.start(); await f.callback(s);
  const {account} = await (await f.poll(s)).json();
  await f.request('/grants/' + account.grant_id + '/access', 'POST', account.grant_secret);
  const path = '/grants/' + account.grant_id + '/media/12345678-1234-1234-1234-123456789abc';
  const sha256 = createHash('sha256').update('test-video').digest('hex');
  const send = (method, body, secret = account.grant_secret, target = path) => f.worker.fetch(new Request(f.env.PUBLIC_URL + target, {method,
    headers: {Authorization: 'Bearer ' + secret, ...(body ? {'Content-Length': String(Buffer.byteLength(body))} : {})}, ...(body ? {body} : {})}), f.env);
  const reserve = () => send('POST', JSON.stringify({size: 10, sha256}));
  return {...f, path, send, reserve, account};
}
test('temporary media authenticates uploads, validates bytes, supports ranges, expires and cleans up', async () => {
  const f = await mediaFixture();
  assert.equal((await f.send('POST', '{}', 'x'.repeat(43))).status, 401);
  let response = await f.reserve(); assert.equal(response.status, 200);
  const first = await response.json(), readPath = new URL(first.video_url).pathname;
  assert.equal((await f.request(readPath)).status, 404);
  assert.equal((await f.send('PUT', 'wrong-size')).status, 400);
  assert.equal((await f.send('PUT', 'test-video')).status, 200);
  assert.equal(await (await f.request(readPath)).text(), 'test-video');
  const ranged = await f.request(readPath, 'GET', '', {Range: 'bytes=2-5'});
  assert.equal(ranged.status, 206); assert.equal(await ranged.text(), 'st-v');
  assert.equal(ranged.headers.get('Content-Range'), 'bytes 2-5/10');
  assert.equal((await f.request(readPath, 'GET', '', {Range: 'bytes=99-'})).status, 416);
  assert.equal((await (await f.reserve()).json()).video_url, first.video_url);
  assert.ok(!JSON.stringify(f.env.DB.sql.prepare('SELECT * FROM media').all()).includes(readPath.split('/').pop()));
  f.advance(7201);
  assert.equal((await f.request(readPath)).status, 404);
  await cleanupMedia(f.env, 1800007201);
  assert.equal(f.env.MEDIA.data.size, 0);
  assert.equal(f.env.DB.sql.prepare('SELECT count(*) n FROM media').get().n, 0);
});
test('disconnect revokes temporary media immediately; one upload per grant and immutable fingerprint', async () => {
  const f = await mediaFixture();
  const media = await (await f.reserve()).json();
  assert.equal((await f.send('POST', JSON.stringify({size: 10, sha256: '0'.repeat(64)}))).status, 409);
  const busy = await f.send('POST', JSON.stringify({size: 10, sha256: '0'.repeat(64)}), f.account.grant_secret, f.path.replace('789abc', '789abd'));
  assert.equal(busy.status, 409);
  assert.equal((await busy.json()).code, 'media_busy');
  assert.equal(busy.headers.get('Retry-After'), null);
  // The existing reservation remains available, with the same URL and bytes.
  assert.equal((await (await f.reserve()).json()).video_url, media.video_url);
  await f.send('PUT', 'test-video');
  await f.request('/grants/' + f.account.grant_id, 'DELETE', f.account.grant_secret);
  assert.equal((await f.request(new URL(media.video_url).pathname)).status, 404);
});
test('release revokes URL and clears bytes; next job can reserve after cleanup', async () => {
  const f = await mediaFixture();
  const media = await (await f.reserve()).json();
  await f.send('PUT', 'test-video');
  assert.equal((await f.send('DELETE')).status, 200);
  assert.equal((await f.request(new URL(media.video_url).pathname)).status, 404);
  assert.equal(f.env.MEDIA.data.size, 0);
  const another = await f.send('POST', JSON.stringify({size: 10, sha256: '0'.repeat(64)}), f.account.grant_secret, f.path.replace('789abc', '789abd'));
  assert.equal(another.status, 200);
});
test('unconfigured R2 never advertises publication or accepts video', async () => {
  const f = fixture();
  assert.equal((await (await f.request('/capabilities')).json()).instagram.publish, false);
  assert.equal((await f.request('/media/' + 'r'.repeat(43))).status, 503);
});
test('complete login, encrypted persistence, polling authentication, refresh and disconnect', async () => {
  const f = fixture(), s = await f.start();
  const url = new URL(s.authorize_url);
  assert.equal(url.origin, 'https://www.instagram.com');
  assert.equal(url.searchParams.get('redirect_uri'), f.env.PUBLIC_URL + '/oauth/callback/instagram/');
  assert.equal((await f.request('/oauth/poll/' + s.session_id)).status, 401);
  assert.equal((await f.callback(s)).status, 200);
  assert.equal((await f.callback(s)).status, 400);
  assert.equal(f.calls.length, 3);
  const {account} = await (await f.poll(s)).json();
  assert.equal(account.id, '900');
  assert.equal(account.provider, 'instagram');
  assert.ok(!JSON.stringify(f.env.DB.sql.prepare('SELECT * FROM grants').all()).includes('long-token'));
  const path = '/grants/' + account.grant_id;
  assert.equal((await f.request(path + '/access', 'POST', s.poll_secret)).status, 401);
  assert.equal((await (await f.request(path + '/access', 'POST', account.grant_secret)).json()).access_token, 'long-token');
  f.advance(55 * 86400);
  assert.equal((await (await f.request(path + '/access', 'POST', account.grant_secret)).json()).access_token, 'renewed-token');
  assert.equal((await f.request(path, 'DELETE', account.grant_secret)).status, 200);
  assert.equal((await f.request(path + '/access', 'POST', account.grant_secret)).status, 401);
});
test('denied consent consumes state without exchanging a code', async () => {
  const f = fixture(), s = await f.start();
  const state = new URL(s.authorize_url).searchParams.get('state');
  assert.equal((await f.request('/oauth/callback/instagram/?error=access_denied&state=' + state)).status, 400);
  assert.equal((await f.callback(s)).status, 400);
  assert.deepEqual(await (await f.poll(s)).json(), {status: 'failed', reason: 'consent_denied'});
  assert.equal(f.calls.length, 0);
});
for (const option of ['missingScope', 'wrongIdentity', 'outage', 'personal']) {
  test(option + ' fails closed without storing an authorization', async () => {
    const f = fixture({[option]: true}), s = await f.start();
    const result = await f.callback(s);
    assert.equal(result.status, 400);
    assert.ok(!(await result.text()).includes('secret-must-not-leak'));
    const expected = {missingScope: 'missing_permissions', wrongIdentity: 'identity_mismatch', outage: 'code_exchange', personal: 'professional_required'};
    assert.deepEqual(await (await f.poll(s)).json(), {status: 'failed', reason: expected[option]});
    assert.equal(f.env.DB.sql.prepare('SELECT count(*) n FROM grants').get().n, 0);
  });
}
for (const [path, reason] of [['/oauth/access_token', 'code_exchange'], ['/access_token', 'long_token'], ['/v25.0/me', 'profile_lookup']]) {
  test('safe authenticated diagnostic for ' + reason, async () => {
    const f = fixture({rejectEndpoint: path}), s = await f.start();
    const response = await f.callback(s);
    assert.equal(response.status, 400);
    assert.ok(!(await response.text()).includes('private-token'));
    assert.deepEqual(await (await f.poll(s)).json(), {status: 'failed', reason});
    assert.equal((await f.request('/oauth/poll/' + s.session_id)).status, 401);
    const saved = f.env.DB.sql.prepare('SELECT status,payload FROM sessions').get();
    assert.deepEqual(JSON.parse(saved.payload), {reason, diagnostic: {http_status: 400, provider_code: 190, categories: []}});
    assert.ok(!saved.payload.includes('private-token'));
    assert.equal(f.env.DB.sql.prepare('SELECT count(*) n FROM grants').get().n, 0);
  });
}
test('supports documented wrapped profile and keeps professional ID distinct from app-scoped ID', async () => {
  const f = fixture({wrappedProfile: true}), s = await f.start();
  assert.equal((await f.callback(s)).status, 200);
  assert.equal((await (await f.poll(s)).json()).account.id, '900');
});
test('preserves large unquoted Instagram IDs through exchange, identity validation and storage', async () => {
  const f = fixture({longIds: true, wrappedProfile: true}), s = await f.start();
  assert.equal((await f.callback(s)).status, 200);
  const {account} = await (await f.poll(s)).json();
  assert.equal(account.id, '18000000000000001');
  const access = await (await f.request('/grants/' + account.grant_id + '/access', 'POST', account.grant_secret)).json();
  assert.equal(access.account_id, '18000000000000001');
});
test('lossless ID parsing preserves expiry numbers, strings and distinct adjacent large IDs', () => {
  const result = parseProviderJSON('{"id":9007199254740993,"other":9007199254740992,"expires_in":5184000,"token":"9007199254740993","fraction":0.25}');
  assert.equal(result.id, '9007199254740993');
  assert.notEqual(result.id, result.other);
  assert.equal(result.expires_in, 5184000);
  assert.equal(result.token, '9007199254740993');
  assert.equal(result.fraction, 0.25);
  assert.throws(() => parseProviderJSON('{"id":1,"id":2}'));
});
test('invalid, expired and duplicated state never reaches Meta', async () => {
  const f = fixture(), s = await f.start();
  assert.equal((await f.request('/oauth/callback/instagram/?state=invalid&code=a')).status, 400);
  const state = new URL(s.authorize_url).searchParams.get('state');
  assert.equal((await f.request('/oauth/callback/instagram/?state=' + state + '&state=' + state + '&code=a')).status, 400);
  f.advance(601);
  assert.equal((await f.callback(s)).status, 400);
  assert.equal((await f.poll(s)).status, 401);
  assert.equal(f.calls.length, 0);
});
test('unclaimed grant expires after ten minutes', async () => {
  const f = fixture(), s = await f.start(); await f.callback(s);
  const {account} = await (await f.poll(s)).json(); f.advance(601);
  assert.equal((await f.request('/grants/' + account.grant_id + '/access', 'POST', account.grant_secret)).status, 401);
});
test('storage ciphertext is bound to its record and rejects tampering', async () => {
  const f = fixture(); const data = await seal(f.env, {secret: 'private'}, 'grant:1');
  assert.deepEqual(await unseal(f.env, data, 'grant:1'), {secret: 'private'});
  await assert.rejects(unseal(f.env, data, 'grant:2'));
  await assert.rejects(unseal(f.env, data.slice(0, -5) + 'AAAAA', 'grant:1'));
});
test('disabled integrations and missing server credentials are reported truthfully', async () => {
  const f = fixture(); delete f.env.INSTAGRAM_CLIENT_SECRET;
  const c = await (await f.request('/capabilities')).json();
  assert.ok(Object.values(c).every(v => !v.login && !v.publish));
  assert.equal((await f.request('/oauth/start/instagram', 'POST')).status, 409);
  assert.equal((await f.request('/oauth/start/facebook', 'POST')).status, 409);
});
test('cross-origin calls rejected; rate limit expires; responses cannot be cached', async () => {
  const f = fixture();
  assert.equal((await f.request('/oauth/start/instagram', 'POST', '', {Origin: 'https://evil.test'})).status, 403);
  for (let i = 0; i < 10; i++) assert.equal((await f.request('/oauth/start/instagram', 'POST')).status, 200);
  const result = await f.request('/oauth/start/instagram', 'POST');
  assert.equal(result.status, 429); assert.equal(result.headers.get('Cache-Control'), 'no-store');
  const wait = Number(result.headers.get('Retry-After'));
  assert.ok(Number.isInteger(wait) && wait >= 1 && wait <= 600);
  f.advance(wait - 1);
  assert.equal((await f.request('/oauth/start/instagram','POST')).status,429);
  f.advance(1);
  assert.equal((await f.request('/oauth/start/instagram','POST')).status,200);
  f.advance(601); assert.equal((await f.request('/oauth/start/instagram', 'POST')).status, 200);
});

test('public policy pages require explicit enablement and preserve service capabilities', async () => {
  const f = fixture();
  assert.notEqual((await f.request('/privacy')).status,200);
  f.env.PUBLIC_PAGES_ENABLED = 'true';
  for (const path of ['/', '/terms', '/privacy']) {
    const response = await f.request(path);
    assert.equal(response.status,200);
    assert.match(response.headers.get('Content-Type'),/text\/html/);
    assert.match(response.headers.get('Content-Security-Policy'),/frame-ancestors 'none'/);
    const body = await response.text();
    assert.ok(body.includes('support@example.com'));
    assert.ok(!body.includes('<script'));
  }
  assert.equal((await f.request('/capabilities')).status,200);
});
