// TikTok secrets and rotating refresh tokens never leave the broker.
export const scopes = ['user.info.basic', 'video.publish'];
const api = 'https://open.tiktokapis.com/v2';
export function configured(env) {
  return !!(env.TIKTOK_CLIENT_KEY && env.TIKTOK_CLIENT_SECRET && env.DB && env.ENCRYPTION_KEY && env.PUBLIC_URL);
}
export function desktopRedirect(value) {
  return typeof value === 'string' && /^http:\/\/127\.0\.0\.1:[0-9]{1,5}\/oauth\/tiktok\/callback\/$/.test(value)
    && +new URL(value).port >= 1024 && +new URL(value).port <= 65535;
}
export async function challenge(verifier) {
  return [...new Uint8Array(await crypto.subtle.digest('SHA-256', new TextEncoder().encode(verifier)))].map(b => b.toString(16).padStart(2, '0')).join('');
}
export async function request(fetcher, path, params, token = '') {
  const url = api + path + (token ? '?' + new URLSearchParams(params) : '');
  const response = await fetcher(url, {method: token ? 'GET' : 'POST', redirect: 'manual', signal: AbortSignal.timeout(25000),
    headers: token ? {Authorization: 'Bearer ' + token} : {'Content-Type': 'application/x-www-form-urlencoded'},
    ...(token ? {} : {body: new URLSearchParams(params)})});
  const data = await response.json();
  if (!response.ok || !data || typeof data !== 'object' || (data.error && data.error.code !== 'ok'))
    throw new Error('TikTok authorization rejected');
  return data;
}
function tokens(value, now) {
  if (typeof value.open_id !== 'string' || !/^[A-Za-z0-9_.-]{1,200}$/.test(value.open_id)
      || typeof value.access_token !== 'string' || !value.access_token || typeof value.refresh_token !== 'string' || !value.refresh_token
      || value.token_type !== 'Bearer' || !Number.isSafeInteger(value.expires_in) || value.expires_in < 60
      || !Number.isSafeInteger(value.refresh_expires_in) || value.refresh_expires_in < 60
      || !scopes.every(s => String(value.scope).split(',').includes(s))) throw new Error('TikTok grant incomplete');
  return {access_token: value.access_token, refresh_token: value.refresh_token, token_expires: now + value.expires_in,
    refresh_expires: now + value.refresh_expires_in, refreshed: now};
}
export async function exchange(env, data, code, verifier, fetcher, now) {
  const result = await request(fetcher, '/oauth/token/', {client_key: env.TIKTOK_CLIENT_KEY, client_secret: env.TIKTOK_CLIENT_SECRET,
    grant_type: 'authorization_code', code, code_verifier: verifier, redirect_uri: data.redirect_uri});
  const grant = tokens(result, now);
  const profile = (await request(fetcher, '/user/info/', {fields: 'open_id,display_name'}, grant.access_token))?.data?.user;
  if (profile?.open_id !== result.open_id || typeof profile.display_name !== 'string' || !profile.display_name.trim() || profile.display_name.length > 200)
    throw new Error('TikTok identity mismatch');
  return {...grant, account: {id: result.open_id, name: profile.display_name, provider: 'tiktok'}};
}
export async function refresh(env, data, fetcher, now) {
  if (data.refresh_expires <= now + 60) throw new Error('TikTok grant expired');
  const result = await request(fetcher, '/oauth/token/', {client_key: env.TIKTOK_CLIENT_KEY, client_secret: env.TIKTOK_CLIENT_SECRET,
    grant_type: 'refresh_token', refresh_token: data.refresh_token});
  if (result.open_id !== data.account.id) throw new Error('TikTok identity mismatch');
  return {...data, ...tokens(result, now)};
}
