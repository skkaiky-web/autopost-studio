// Cloudflare-owned deployment for AutoPost. Never bundle server secrets in the EXE.
import {parse} from 'lossless-json';
import {mediaRoute, cleanupMedia, MAX_MEDIA_BYTES} from './media.mjs';
import * as tiktok from './tiktok.mjs';
import {pages} from './public-pages.mjs';
export function parseProviderJSON(text) {
  return parse(text, undefined, {parseNumber(value) {
    const number = Number(value);
    return /^-?\d+$/.test(value) && !Number.isSafeInteger(number) ? value : number;
  }});
}
const encoder = new TextEncoder();
const providers = ['instagram', 'facebook', 'threads', 'tiktok'];
const igScopes = ['instagram_business_basic', 'instagram_business_content_publish'];
const fbScopes = ['pages_show_list', 'pages_read_engagement', 'pages_manage_posts'];
const headers = {
  'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer',
  'X-Content-Type-Options': 'nosniff',
  'Content-Security-Policy': "default-src 'none'; frame-ancestors 'none'; base-uri 'none'",
  'Strict-Transport-Security': 'max-age=31536000',
};
class Failure extends Error {
  constructor(status, message, reason = 'authorization_failed') { super(message); this.status = status; this.reason = reason; }
}
const fail = (status, message, reason) => { throw new Failure(status, message, reason); };
const loginErrors = {
  authorization_failed: 'Não foi possível concluir a conexão. Inicie novamente pelo AutoPost.',
  consent_denied: 'A autorização não foi concedida. Inicie novamente pelo AutoPost e confira as permissões.',
  code_exchange: 'O Instagram recusou a troca do código de login. Confira o cadastro do aplicativo e tente conectar novamente.',
  long_token: 'O Instagram não concluiu a autorização de longa duração. Tente conectar novamente.',
  profile_lookup: 'Não foi possível consultar o perfil autorizado no Instagram. Confira a versão da API e tente novamente.',
  missing_permissions: 'Permissões incompletas. Autorize o acesso básico e a publicação.',
  identity_mismatch: 'O Instagram retornou identificadores de conta incompatíveis. A conexão não foi salva.',
  professional_required: 'O Instagram ainda não reconhece a conta como Criador ou Empresa. Confira o tipo de conta.',
  invalid_identifier: 'A API retornou um identificador de conta que precisa de tratamento no AutoPost.',
  invalid_response: 'A API retornou um formato de autorização inesperado.',
  facebook_authorization: 'O Facebook não concluiu a autorização. Tente conectar novamente.',
  no_pages: 'Nenhuma Página com permissão para publicar foi autorizada. Entre com o perfil que administra a Página e selecione-a na autorização do Facebook.',
  tiktok_authorization: 'O TikTok não concluiu o login. Confira a conta de teste, o cadastro do aplicativo e as permissões solicitadas.',
};
async function loginStep(reason, action) {
  try { return await action(); }
  catch (error) {
    const failure = new Failure(502, loginErrors[reason], reason);
    if (error instanceof Failure && error.diagnostic) failure.diagnostic = error.diagnostic;
    throw failure;
  }
}
const json = (value, status = 200) => new Response(JSON.stringify(value), {
  status, headers: {...headers, 'Content-Type': 'application/json; charset=utf-8'},
});
const html = (message, status = 200) => new Response(
  '<!doctype html><html lang="pt-BR"><meta charset="utf-8"><meta name="viewport" content="width=device-width"><title>AutoPost Studio</title><h1>AutoPost Studio</h1><p>' + message + '</p></html>',
  {status, headers: {...headers, 'Content-Type': 'text/html; charset=utf-8'}});
function encode(bytes) { return btoa(String.fromCharCode(...new Uint8Array(bytes))); }
function decode(value) { return Uint8Array.from(atob(value), c => c.charCodeAt(0)); }
function random() { return encode(crypto.getRandomValues(new Uint8Array(32))).replaceAll('+', '-').replaceAll('/', '_').replaceAll('=', ''); }
async function hash(value) { return encode(await crypto.subtle.digest('SHA-256', encoder.encode(value))); }
async function key(env) {
  const bytes = decode(env.ENCRYPTION_KEY || '');
  if (bytes.length !== 32) fail(503, 'Configuração de segurança pendente.');
  return crypto.subtle.importKey('raw', bytes, 'AES-GCM', false, ['encrypt', 'decrypt']);
}
export async function seal(env, value, context) {
  const iv = crypto.getRandomValues(new Uint8Array(12));
  const encrypted = await crypto.subtle.encrypt({name: 'AES-GCM', iv, additionalData: encoder.encode(context)}, await key(env), encoder.encode(JSON.stringify(value)));
  return encode(iv) + '.' + encode(encrypted);
}
export async function unseal(env, value, context) {
  const [iv, encrypted] = value.split('.');
  return JSON.parse(new TextDecoder().decode(await crypto.subtle.decrypt({name: 'AES-GCM', iv: decode(iv), additionalData: encoder.encode(context)}, await key(env), decode(encrypted))));
}
function origin(env) {
  const url = new URL(env.PUBLIC_URL);
  if (url.protocol !== 'https:' || url.username || url.password || url.pathname !== '/' || url.search || url.hash) fail(503, 'Endereço do serviço inválido.');
  return url.origin;
}
function configured(env, provider) {
  if (provider === 'tiktok') return tiktok.configured(env);
  const credentials = provider === 'instagram' ? env.INSTAGRAM_CLIENT_ID && env.INSTAGRAM_CLIENT_SECRET :
    provider === 'facebook' ? env.FACEBOOK_CLIENT_ID && env.FACEBOOK_CLIENT_SECRET : false;
  return !!(credentials && env.DB && env.ENCRYPTION_KEY && /^v\d+\.0$/.test(env.GRAPH_VERSION) && env.PUBLIC_URL);
}
function callbackURL(env, provider) { return origin(env) + '/oauth/callback/' + provider + '/'; }
async function authorization(request) {
  const value = request.headers.get('Authorization') || '';
  if (!/^Bearer [A-Za-z0-9_-]{43}$/.test(value)) fail(401, 'Autorização necessária.');
  return hash(value.slice(7));
}
async function remote(fetcher, endpoint, params = {}, method = 'GET', token = '') {
  const url = new URL(endpoint);
  const options = {method, redirect: 'manual', signal: AbortSignal.timeout(25000), headers: {}};
  if (method === 'GET') url.search = new URLSearchParams(params).toString();
  else options.body = new URLSearchParams(params);
  if (token) options.headers.Authorization = 'Bearer ' + token;
  try {
    const response = await fetcher(url.toString(), options);
    let result;
    try { result = parseProviderJSON(await response.text()); }
    catch {
      const failure = new Failure(502, 'A rede retornou uma resposta inválida.');
      failure.diagnostic = {http_status: response.status, transport: 'invalid_json'};
      throw failure;
    }
    if (!response.ok || !result || result.error) {
      const failure = new Failure(502, 'A rede recusou a autorização. Reconecte sua conta.');
      const code = result?.error?.code ?? result?.code;
      const subcode = result?.error?.error_subcode;
      const message = String(result?.error?.message ?? result?.error_message ?? '').toLowerCase();
      const categories = {
        invalid_client: /client.?secret|client.?id|app.?secret|app.?id|application id|invalid platform app/,
        redirect_mismatch: /redirect|redirect_uri/,
        invalid_code: /code.*(invalid|expired|used|not found)|invalid.*code|matching code/,
        missing_form: /required|missing|multipart|content.type/,
      };
      failure.diagnostic = {http_status: response.status,
        ...(Number.isSafeInteger(code) ? {provider_code: code} : {}),
        ...(Number.isSafeInteger(subcode) ? {provider_subcode: subcode} : {}),
        categories: Object.entries(categories).filter(([, pattern]) => pattern.test(message)).map(([name]) => name)};
      throw failure;
    }
    return result;
  } catch (error) {
    if (error instanceof Failure) throw error;
    const failure = new Failure(502, 'Não foi possível consultar a rede. Tente conectar novamente.');
    failure.diagnostic = {transport: ['TimeoutError', 'AbortError', 'TypeError'].includes(error?.name) ? error.name : 'network_failure'};
    throw failure;
  }
}
function validateTokens(tokens) {
  if (typeof tokens.access_token !== 'string' || !tokens.access_token || !Number.isFinite(tokens.expires_in) || tokens.expires_in < 60) fail(502, 'Resposta de autorização incompleta.');
  return tokens;
}
function oneObject(response, field) {
  if (!Object.hasOwn(response, 'data')) return response;
  if (Object.hasOwn(response, field) || !Array.isArray(response.data) || response.data.length !== 1 || !response.data[0]) fail(502, 'Resposta de autorização ambígua.', 'invalid_response');
  return response.data[0];
}
function providerId(value) {
  if (typeof value === 'number' && !Number.isSafeInteger(value)) fail(502, 'Identificador de conta inválido.', 'invalid_identifier');
  if (!/^\d+$/.test(String(value || ''))) fail(502, 'Identificador de conta inválido.', 'invalid_identifier');
  return String(value);
}
export async function exchangeInstagram(env, code, fetcher, now) {
  if (!/^v\d+\.0$/.test(env.GRAPH_VERSION)) fail(503, 'Versão da API pendente.');
  const response = await loginStep('code_exchange', () => remote(fetcher, 'https://api.instagram.com/oauth/access_token', {
    client_id: env.INSTAGRAM_CLIENT_ID, client_secret: env.INSTAGRAM_CLIENT_SECRET,
    redirect_uri: callbackURL(env, 'instagram'), grant_type: 'authorization_code', code,
  }, 'POST'));
  const short = oneObject(response, 'access_token');
  const granted = new Set(String(short.permissions || '').split(/[,\s]+/));
  if (!short.access_token || !short.user_id || !igScopes.every(s => granted.has(s))) fail(403, loginErrors.missing_permissions, 'missing_permissions');
  const tokens = await loginStep('long_token', async () => validateTokens(await remote(fetcher, 'https://graph.instagram.com/access_token', {
    grant_type: 'ig_exchange_token', client_secret: env.INSTAGRAM_CLIENT_SECRET, access_token: short.access_token,
  })));
  const profile = await loginStep('profile_lookup', async () => oneObject(await remote(fetcher, 'https://graph.instagram.com/' + env.GRAPH_VERSION + '/me', {fields: 'id,user_id,username,account_type'}, 'GET', tokens.access_token), 'id'));
  // The code exchange returns the app-scoped ID; user_id from /me is the
  // professional account ID used for publishing. These may differ.
  if (providerId(profile.id) !== providerId(short.user_id) || !profile.username) fail(502, loginErrors.identity_mismatch, 'identity_mismatch');
  if (!['BUSINESS', 'MEDIA_CREATOR'].includes(String(profile.account_type).toUpperCase())) fail(403, loginErrors.professional_required, 'professional_required');
  return {account: {id: providerId(profile.user_id), name: String(profile.username), provider: 'instagram'},
    access_token: tokens.access_token, token_expires: now + tokens.expires_in, refreshed: now};
}
export async function exchangeFacebook(env, code, fetcher, now) {
  const api = 'https://graph.facebook.com/' + env.GRAPH_VERSION;
  const short = await loginStep('facebook_authorization', () => remote(fetcher, api + '/oauth/access_token', {
    client_id: env.FACEBOOK_CLIENT_ID, client_secret: env.FACEBOOK_CLIENT_SECRET,
    redirect_uri: callbackURL(env, 'facebook'), code,
  }));
  if (typeof short.access_token !== 'string' || !short.access_token) fail(502, loginErrors.invalid_response, 'invalid_response');
  const tokens = await loginStep('facebook_authorization', async () => validateTokens(await remote(fetcher, api + '/oauth/access_token', {
    client_id: env.FACEBOOK_CLIENT_ID, client_secret: env.FACEBOOK_CLIENT_SECRET,
    grant_type: 'fb_exchange_token', fb_exchange_token: short.access_token,
  })));
  const permissions = await remote(fetcher, api + '/me/permissions', {}, 'GET', tokens.access_token);
  if (!Array.isArray(permissions.data) || !fbScopes.every(scope => permissions.data.some(p => p.permission === scope && p.status === 'granted')))
    fail(403, loginErrors.missing_permissions, 'missing_permissions');
  const pages = new Map(), cursors = new Set();
  let after;
  for (let batch = 0; batch < 20; batch++) {
    const response = await remote(fetcher, api + '/me/accounts', {fields: 'id,name,access_token,tasks', limit: '100', ...(after ? {after} : {})}, 'GET', tokens.access_token);
    if (!Array.isArray(response.data)) fail(502, loginErrors.invalid_response, 'invalid_response');
    for (const page of response.data) {
      if (!Array.isArray(page.tasks) || !page.tasks.some(task => ['CREATE_CONTENT', 'MANAGE'].includes(task))) continue;
      if (typeof page.access_token !== 'string' || !page.access_token || typeof page.name !== 'string' || !page.name.trim() || page.name.length > 200)
        fail(502, loginErrors.invalid_response, 'invalid_response');
      const id = providerId(page.id);
      pages.set(id, {account: {id, name: page.name, provider: 'facebook'}, access_token: page.access_token,
        token_expires: now + tokens.expires_in, refreshed: now});
    }
    if (!response.paging?.next) break;
    after = response.paging?.cursors?.after;
    if (typeof after !== 'string' || after.length > 2048 || cursors.has(after) || batch === 19)
      fail(502, loginErrors.invalid_response, 'invalid_response');
    cursors.add(after); // Never follow a provider-supplied URL with a token.
  }
  if (!pages.size) fail(403, loginErrors.no_pages, 'no_pages');
  return [...pages.values()];
}
async function completeSession(env, sessionId, provider, data, now) {
  const id = random(), secret = random();
  const account = {...data.account, grant_id: id, grant_secret: secret};
  await env.DB.batch([
    env.DB.prepare('INSERT INTO grants(id,provider,secret_hash,payload,expires) VALUES (?,?,?,?,?)').bind(id, provider, await hash(secret), await seal(env, data, 'grant:' + id), now + 600),
    env.DB.prepare("UPDATE sessions SET status='ready',payload=? WHERE id=?").bind(await seal(env, account, 'session:' + sessionId), sessionId),
  ]);
}
async function cleanup(db, now) {
  await db.batch(['sessions', 'grants', 'limits'].map(table => db.prepare('DELETE FROM ' + table + ' WHERE expires < ?').bind(now)));
}
async function rateLimit(env, request, now, family, maximum, period) {
  // Cloudflare overwrites CF-Connecting-IP at its edge. No user-provided X-Forwarded-For.
  const identity = request.headers.get('CF-Connecting-IP') || 'unknown';
  const bucket = family + ':' + await hash(identity) + ':' + Math.floor(now / period);
  const row = await env.DB.prepare('INSERT INTO limits(bucket,count,expires) VALUES (?,1,?) ON CONFLICT(bucket) DO UPDATE SET count=count+1 RETURNING count').bind(bucket, now + period * 2).first();
  const limited = () => { const error = new Failure(429, 'Muitas solicitações. Aguarde e tente novamente.'); error.retryAfter = period - (now % period); throw error; };
  if (row.count > maximum) limited();
  if (family === 'start') {
    const global = await env.DB.prepare('INSERT INTO limits(bucket,count,expires) VALUES (?,1,?) ON CONFLICT(bucket) DO UPDATE SET count=count+1 RETURNING count').bind('start:global:' + Math.floor(now / period), now + period * 2).first();
    if (global.count > 200) limited();
  }
}
async function session(env, id, secretHash, now) {
  const row = await env.DB.prepare('SELECT * FROM sessions WHERE id=? AND poll_hash=? AND expires>?').bind(id, secretHash, now).first();
  if (!row) fail(401, 'Sessão inválida ou expirada.');
  return row;
}
async function grant(env, id, secretHash, now) {
  const row = await env.DB.prepare('SELECT * FROM grants WHERE id=? AND secret_hash=? AND expires>?').bind(id, secretHash, now).first();
  if (!row) fail(401, 'Autorização inválida ou expirada. Reconecte a conta.');
  return row;
}
export function createWorker(fetcher = fetch, time = () => Math.floor(Date.now() / 1000)) {
  return {
    async scheduled(event, env) { await cleanupMedia(env, time()); await cleanup(env.DB, time()); },
    async fetch(request, env) {
      try {
        const url = new URL(request.url), now = time();
        if (url.origin !== origin(env)) fail(400, 'Endereço inválido.');
        if (env.PUBLIC_PAGES_ENABLED === 'true' && ['GET', 'HEAD'].includes(request.method)
            && ['/autopost-icon.png', '/favicon.ico'].includes(url.pathname)) {
          if (url.pathname === '/favicon.ico') url.pathname = '/autopost.ico';
          return env.BRAND_ASSETS.fetch(new Request(url, {method: request.method}));
        }
        if (env.PUBLIC_PAGES_ENABLED === 'true' && request.method === 'GET' && Object.hasOwn(pages,url.pathname))
          return new Response(pages[url.pathname],{headers:{...headers,'Content-Type':'text/html; charset=utf-8',
            'Content-Security-Policy':"default-src 'none'; img-src 'self'; style-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'"}});
        if (request.method === 'GET' && url.pathname === '/') return html('Serviço de conexão do AutoPost. Inicie a conexão pelo programa.');
        if (request.method === 'GET' && url.pathname === '/capabilities') return json(Object.fromEntries(providers.map(p => [p, {login: configured(env, p), publish: configured(env, p) && (p === 'facebook' || p === 'tiktok' || p === 'instagram' && !!env.MEDIA), ...(p === 'instagram' ? {max_media_bytes: MAX_MEDIA_BYTES} : {}), ...(p === 'tiktok' ? {public_posting: configured(env,p) && env.TIKTOK_PUBLIC_POSTING_APPROVED === 'true'} : {})}])));
        if (!env.DB || !env.ENCRYPTION_KEY) fail(503, 'Serviço aguardando configuração.');
        // No cross-origin browser client is supported; OAuth callbacks are top-level navigation.
        if (request.headers.has('Origin') && request.headers.get('Origin') !== origin(env)) fail(403, 'Origem não permitida.');
        const media = await mediaRoute(request, env, now, {hash, random,
          grant: async id => { await rateLimit(env, request, now, 'media', 120, 60); return grant(env, id, await authorization(request), now); },
          seal: (value, context) => seal(env, value, context), unseal: (value, context) => unseal(env, value, context)});
        if (media) return media;
        if (request.method === 'POST' && url.pathname === '/oauth/start/tiktok') {
          if (!configured(env, 'tiktok')) fail(409, 'TikTok aguardando ativação.');
          await rateLimit(env, request, now, 'start', 10, 600);
          await cleanup(env.DB, now);
          const body = await request.text();
          if (body.length > 1000) fail(400, 'Solicitação inválida.');
          let input; try { input = JSON.parse(body); } catch { fail(400, 'Solicitação inválida.'); }
          if (!tiktok.desktopRedirect(input.redirect_uri) || !/^[a-f0-9]{64}$/.test(input.code_challenge)) fail(400, 'Retorno desktop inválido.');
          const id = random(), poll = random(), state = random();
          const data = {redirect_uri: input.redirect_uri, code_challenge: input.code_challenge};
          await env.DB.prepare('INSERT INTO sessions(id,provider,poll_hash,state_hash,status,payload,expires) VALUES (?,?,?,?,?,?,?)')
            .bind(id, 'tiktok', await hash(poll), await hash(state), 'pending', await seal(env, data, 'session:' + id), now + 600).run();
          const params = new URLSearchParams({client_key: env.TIKTOK_CLIENT_KEY, response_type: 'code', scope: tiktok.scopes.join(','),
            state, redirect_uri: data.redirect_uri, code_challenge: data.code_challenge, code_challenge_method: 'S256'});
          return json({session_id: id, poll_secret: poll, authorize_url: 'https://www.tiktok.com/v2/auth/authorize/?' + params});
        }
        const tikComplete = url.pathname.match(/^\/oauth\/tiktok\/complete\/([\w-]{43})$/);
        if (tikComplete && request.method === 'POST') {
          await rateLimit(env, request, now, 'poll', 120, 60);
          const row = await session(env, tikComplete[1], await authorization(request), now);
          if (row.provider !== 'tiktok' || row.status !== 'pending') fail(409, 'Sessão utilizada ou expirada.');
          const raw = await request.text(); if (raw.length > 6000) fail(400, 'Solicitação inválida.');
          let input; try { input = JSON.parse(raw); } catch { fail(400, 'Solicitação inválida.'); }
          const saved = await unseal(env, row.payload, 'session:' + row.id);
          if (typeof input.state !== 'string' || await hash(input.state) !== row.state_hash || typeof input.code !== 'string'
              || !input.code || input.code.length > 4096 || !/^[A-Za-z0-9._~-]{43,128}$/.test(input.code_verifier)
              || await tiktok.challenge(input.code_verifier) !== saved.code_challenge) fail(400, 'Retorno de autorização inválido.');
          const claimed = await env.DB.prepare("UPDATE sessions SET status='exchanging' WHERE id=? AND status='pending' RETURNING id").bind(row.id).first();
          if (!claimed) fail(409, 'Sessão já utilizada.');
          try {
            await completeSession(env, row.id, 'tiktok', await tiktok.exchange(env, saved, input.code, input.code_verifier, fetcher, now), now);
          } catch {
            await env.DB.prepare("UPDATE sessions SET status='failed',payload=? WHERE id=?").bind(JSON.stringify({reason:'tiktok_authorization'}), row.id).run();
            fail(403, loginErrors.tiktok_authorization);
          }
          return json({ready: true});
        }
        const start = url.pathname.match(/^\/oauth\/start\/(instagram|facebook|threads)$/);
        if (start && request.method === 'POST') {
          const provider = start[1];
          if (!configured(env, provider)) fail(409, 'Integração aguardando ativação.');
          await key(env);
          await rateLimit(env, request, now, 'start', 10, 600);
          await cleanup(env.DB, now);
          const id = random(), poll = random(), state = random();
          await env.DB.prepare('INSERT INTO sessions(id,provider,poll_hash,state_hash,status,payload,expires) VALUES (?,?,?,?,?,?,?)').bind(id, provider, await hash(poll), await hash(state), 'pending', '', now + 600).run();
          const facebook = provider === 'facebook';
          const params = new URLSearchParams({client_id: facebook ? env.FACEBOOK_CLIENT_ID : env.INSTAGRAM_CLIENT_ID,
            redirect_uri: callbackURL(env, provider), response_type: 'code', state,
            ...(facebook && env.FACEBOOK_CONFIG_ID ? {config_id: env.FACEBOOK_CONFIG_ID, override_default_response_type: 'true'} : {scope: (facebook ? fbScopes : igScopes).join(',')})});
          return json({session_id: id, poll_secret: poll, authorize_url: (facebook ? 'https://www.facebook.com/' + env.GRAPH_VERSION + '/dialog/oauth?' : 'https://www.instagram.com/oauth/authorize?') + params});
        }
        const callback = url.pathname.match(/^\/oauth\/callback\/(instagram|facebook|threads)\/$/);
        if (callback && request.method === 'GET') {
          const provider = callback[1], state = url.searchParams.get('state') || '';
          if (!configured(env, provider) || !/^[\w-]{43}$/.test(state) || url.searchParams.getAll('state').length !== 1 || url.searchParams.getAll('code').length > 1) fail(400, 'Sessão inválida. Inicie pelo AutoPost.');
          // Atomic claim: duplicated or simultaneous callbacks cannot exchange the code twice.
          const row = await env.DB.prepare("UPDATE sessions SET status='exchanging' WHERE state_hash=? AND provider=? AND status='pending' AND expires>? RETURNING id").bind(await hash(state), provider, now).first();
          if (!row) fail(400, 'Sessão utilizada ou expirada. Inicie novamente pelo AutoPost.');
          try {
            const code = url.searchParams.get('code');
            if (url.searchParams.has('error') || !code || code.length > 4096) fail(400, loginErrors.consent_denied, 'consent_denied');
            if (provider === 'facebook') {
              const pages = await exchangeFacebook(env, code, fetcher, now);
              if (pages.length > 1) {
                await env.DB.prepare("UPDATE sessions SET status='select_page',payload=? WHERE id=?").bind(await seal(env, pages, 'session:' + row.id), row.id).run();
                return html('Autorização recebida. Volte ao AutoPost e escolha a Página onde deseja publicar.');
              }
              await completeSession(env, row.id, provider, pages[0], now);
            } else await completeSession(env, row.id, provider, await exchangeInstagram(env, code, fetcher, now), now);
            return html('Autorização recebida. Volte ao AutoPost para confirmar a conta.');
          } catch (error) {
            // Only fixed, allowlisted diagnostics; never retain provider error text or URLs.
            const reason = error instanceof Failure && Object.hasOwn(loginErrors, error.reason) ? error.reason : 'authorization_failed';
            await env.DB.prepare("UPDATE sessions SET status='failed',payload=? WHERE id=?").bind(JSON.stringify({reason, ...(error instanceof Failure && error.diagnostic ? {diagnostic: error.diagnostic} : {})}), row.id).run();
            return html(loginErrors[reason], 400);
          }
        }
        const poll = url.pathname.match(/^\/oauth\/poll\/([\w-]{43})$/);
        if (poll && request.method === 'GET') {
          await rateLimit(env, request, now, 'poll', 120, 60);
          const row = await session(env, poll[1], await authorization(request), now);
          if (row.status === 'select_page') {
            const pages = await unseal(env, row.payload, 'session:' + row.id);
            return json({status: 'select_page', pages: pages.map(p => ({id: p.account.id, name: p.account.name}))});
          }
          if (row.status === 'failed') {
            let reason = 'authorization_failed';
            try { const saved = JSON.parse(row.payload).reason; if (Object.hasOwn(loginErrors, saved)) reason = saved; } catch {}
            return json({status: 'failed', reason});
          }
          return json(row.status === 'ready' ? {status: 'ready', account: await unseal(env, row.payload, 'session:' + row.id)} : {status: row.status});
        }
        const select = url.pathname.match(/^\/oauth\/select\/([\w-]{43})$/);
        if (select && request.method === 'POST') {
          await rateLimit(env, request, now, 'poll', 120, 60);
          const row = await session(env, select[1], await authorization(request), now);
          if (row.provider !== 'facebook' || row.status !== 'select_page') fail(409, 'Seleção já concluída ou indisponível.');
          const body = await request.text();
          if (body.length > 200) fail(400, 'Página inválida.');
          let id; try { id = JSON.parse(body).page_id; } catch { fail(400, 'Página inválida.'); }
          const pages = await unseal(env, row.payload, 'session:' + row.id);
          const chosen = pages.find(p => p.account.id === id);
          if (!chosen) fail(403, 'Página não autorizada.');
          const claim = await env.DB.prepare("UPDATE sessions SET status='selecting' WHERE id=? AND status='select_page' RETURNING id").bind(row.id).first();
          if (!claim) fail(409, 'Seleção já concluída.');
          await completeSession(env, row.id, 'facebook', chosen, now);
          return json({selected: true});
        }
        const access = url.pathname.match(/^\/grants\/([\w-]{43})(\/access)?$/);
        if (access && (request.method === 'DELETE' && !access[2] || request.method === 'POST' && access[2])) {
          await rateLimit(env, request, now, 'grant', 60, 60);
          const secretHash = await authorization(request), id = access[1];
          const row = await grant(env, id, secretHash, now);
          if (request.method === 'DELETE') {
            await env.DB.prepare('DELETE FROM grants WHERE id=? AND secret_hash=?').bind(id, secretHash).run();
            return json({disconnected: true});
          }
          let data = await unseal(env, row.payload, 'grant:' + id);
          if (row.provider === 'tiktok' && data.token_expires < now + 300) {
            const claimed = await env.DB.prepare('UPDATE grants SET refresh_lock=? WHERE id=? AND refresh_lock<? RETURNING id').bind(now + 60, id, now).first();
            if (!claimed) fail(409, 'Autorização sendo renovada. Aguarde alguns segundos.');
            try {
              // Reload after acquiring the lock to avoid rotating a stale refresh token.
              const latest = await grant(env, id, secretHash, now);
              data = await unseal(env, latest.payload, 'grant:' + id);
              if (data.token_expires < now + 300) data = await tiktok.refresh(env, data, fetcher, now);
              const updated = await env.DB.prepare('UPDATE grants SET payload=?,refresh_lock=0 WHERE id=? AND secret_hash=?').bind(await seal(env, data, 'grant:' + id), id, secretHash).run();
              if (!updated.meta.changes) fail(401, 'Autorização desconectada.');
            } catch { fail(401, 'Não foi possível renovar o TikTok. Reconecte sua conta.'); }
            finally { await env.DB.prepare('UPDATE grants SET refresh_lock=0 WHERE id=?').bind(id).run(); }
          }
          if (data.token_expires <= now + 60) fail(401, 'Autorização expirada. Reconecte a conta.');
          if (row.provider === 'instagram' && data.token_expires < now + 7 * 86400 && data.refreshed < now - 86400) {
            const claimed = await env.DB.prepare('UPDATE grants SET refresh_lock=? WHERE id=? AND refresh_lock<? RETURNING id').bind(now + 60, id, now).first();
            if (!claimed) fail(409, 'Autorização sendo renovada. Aguarde alguns segundos.');
            try {
              const tokens = validateTokens(await remote(fetcher, 'https://graph.instagram.com/refresh_access_token', {grant_type: 'ig_refresh_token', access_token: data.access_token}));
              data = {...data, access_token: tokens.access_token, token_expires: now + tokens.expires_in, refreshed: now};
              const updated = await env.DB.prepare('UPDATE grants SET payload=?,refresh_lock=0 WHERE id=? AND secret_hash=?').bind(await seal(env, data, 'grant:' + id), id, secretHash).run();
              if (!updated.meta.changes) fail(401, 'Autorização desconectada.');
            } finally {
              await env.DB.prepare('UPDATE grants SET refresh_lock=0 WHERE id=?').bind(id).run();
            }
          }
          const result = await env.DB.prepare('UPDATE grants SET expires=? WHERE id=? AND secret_hash=?').bind(now + 90 * 86400, id, secretHash).run();
          if (!result.meta.changes) fail(401, 'Autorização desconectada.');
          return json({account_id: data.account.id, provider: row.provider, access_token: data.access_token, expires_at: data.token_expires});
        }
        fail(404, 'Recurso não encontrado.');
      } catch (error) {
        // Never log request URLs, OAuth codes, provider responses, credentials or tokens.
        const response = json({error: error instanceof Failure ? error.message : 'Falha interna do serviço.'}, error instanceof Failure ? error.status : 500);
        if (error instanceof Failure && error.status === 429 && Number.isInteger(error.retryAfter))
          response.headers.set('Retry-After', String(error.retryAfter));
        return response;
      }
    },
  };
}
export default createWorker();
