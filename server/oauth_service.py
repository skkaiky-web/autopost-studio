"""AutoPost-owned OAuth broker. Run behind HTTPS; never ship its secrets in the EXE."""
import base64
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import secrets
import sqlite3
import threading
import time
from urllib.parse import urlencode, urlsplit

from cryptography.fernet import Fernet
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse
import requests

SCOPES = 'https://www.googleapis.com/auth/youtube.upload https://www.googleapis.com/auth/youtube.readonly'


def create_app(env=None, transport=None):
    env = os.environ if env is None else env
    public = env.get('AUTOPOST_PUBLIC_URL', '').rstrip('/')
    parsed = urlsplit(public)
    if parsed.scheme != 'https' or not parsed.hostname or parsed.path or parsed.query or parsed.fragment or parsed.username or parsed.password:
        raise RuntimeError('AUTOPOST_PUBLIC_URL deve ser uma origem HTTPS.')
    cipher = Fernet(env['AUTOPOST_ENCRYPTION_KEY'].encode())
    db_path = Path(env.get('AUTOPOST_DATABASE', 'autopost-oauth.sqlite3'))
    db_path.parent.mkdir(parents=True, exist_ok=True)
    lock = threading.RLock()
    client_id = env.get('GOOGLE_CLIENT_ID', '')
    client_secret = env.get('GOOGLE_CLIENT_SECRET', '')
    http = transport or requests.Session()
    app = FastAPI(title='AutoPost OAuth', docs_url=None, redoc_url=None, openapi_url=None)

    @contextmanager
    def db():
        conn = sqlite3.connect(str(db_path), timeout=30)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    with db() as conn:
        conn.executescript('''
        CREATE TABLE IF NOT EXISTS sessions (
          id TEXT PRIMARY KEY, poll_hash TEXT NOT NULL, state_hash TEXT UNIQUE NOT NULL,
          payload BLOB NOT NULL, status TEXT NOT NULL, expires REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS grants (
          id TEXT PRIMARY KEY, secret_hash TEXT NOT NULL, payload BLOB NOT NULL, expires REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS limits (bucket TEXT PRIMARY KEY, count INTEGER NOT NULL, expires REAL NOT NULL);
        ''')

    def hashed(value):
        return hashlib.sha256(value.encode()).hexdigest()

    def seal(value):
        return cipher.encrypt(json.dumps(value).encode())

    def unseal(value):
        return json.loads(cipher.decrypt(value))

    def token_header(header):
        if not header or not header.startswith('Bearer ') or len(header) > 256:
            raise HTTPException(401, 'Autorização necessária')
        return hashed(header[7:])

    def remote(method, url, **kw):
        try:
            response = http.request(method, url, timeout=(10, 35), allow_redirects=False, **kw)
            if response.status_code != 200:
                raise HTTPException(502, 'A rede recusou a autorização; reconecte a conta.')
            return response.json()
        except (requests.RequestException, ValueError):
            raise HTTPException(502, 'Falha ao consultar a rede.') from None

    @app.middleware('http')
    async def security_headers(request, call_next):
        result = await call_next(request)
        result.headers['Cache-Control'] = 'no-store'
        result.headers['Referrer-Policy'] = 'no-referrer'
        result.headers['X-Content-Type-Options'] = 'nosniff'
        result.headers['Content-Security-Policy'] = "default-src 'none'; frame-ancestors 'none'"
        return result

    @app.get('/capabilities')
    def capabilities():
        return {'youtube': {'login': bool(client_id and client_secret), 'publish': True},
                **{name: {'login': False, 'publish': False} for name in ('instagram', 'facebook', 'tiktok', 'linkedin', 'twitter', 'threads')}}

    @app.post('/oauth/start/{provider}')
    def start(provider: str, request: Request):
        if provider != 'youtube' or not client_id or not client_secret:
            raise HTTPException(409, 'Integração indisponível')
        now = time.time()
        with lock, db() as conn:
            conn.execute('DELETE FROM sessions WHERE expires < ?', (now,))
            conn.execute('DELETE FROM grants WHERE expires < ?', (now,))
            conn.execute('DELETE FROM limits WHERE expires < ?', (now,))
            # No trust in arbitrary forwarded headers. Configure proxy trust explicitly at deployment.
            for bucket, maximum in [('global', 200), (hashed(request.client.host), 20)]:
                row = conn.execute('SELECT count FROM limits WHERE bucket=?', (bucket,)).fetchone()
                if row and row['count'] >= maximum:
                    raise HTTPException(429, 'Tente novamente mais tarde')
                conn.execute('INSERT INTO limits VALUES (?,1,?) ON CONFLICT(bucket) DO UPDATE SET count=count+1', (bucket, now + 600))
            sid, poll, state, verifier = (secrets.token_urlsafe(32) for _ in range(4))
            conn.execute('INSERT INTO sessions VALUES (?,?,?,?,?,?)',
                         (sid, hashed(poll), hashed(state), seal({'verifier': verifier}), 'pending', now + 600))
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b'=').decode()
        params = dict(client_id=client_id, redirect_uri=public + '/oauth/callback/youtube',
                      response_type='code', scope=SCOPES, state=state, access_type='offline',
                      prompt='consent', code_challenge=challenge, code_challenge_method='S256')
        return {'session_id': sid, 'poll_secret': poll, 'authorize_url': 'https://accounts.google.com/o/oauth2/v2/auth?' + urlencode(params)}

    @app.get('/oauth/callback/youtube', response_class=HTMLResponse)
    def callback(state: str = '', code: str = '', error: str = ''):
        with lock, db() as conn:
            row = conn.execute('SELECT * FROM sessions WHERE state_hash=? AND status=? AND expires>?',
                               (hashed(state), 'pending', time.time())).fetchone()
            if not row:
                raise HTTPException(400, 'Sessão inválida, já utilizada ou expirada')
            claimed = conn.execute('UPDATE sessions SET status=? WHERE id=? AND status=?', ('exchanging', row['id'], 'pending'))
            if claimed.rowcount != 1:
                raise HTTPException(400, 'Sessão já utilizada')
        try:
            if error or not code:
                raise HTTPException(400, 'Consentimento não concluído')
            tokens = remote('POST', 'https://oauth2.googleapis.com/token', data={
                'client_id': client_id, 'client_secret': client_secret, 'code': code,
                'code_verifier': unseal(row['payload'])['verifier'], 'grant_type': 'authorization_code',
                'redirect_uri': public + '/oauth/callback/youtube'})
            if not tokens.get('refresh_token') or not set(SCOPES.split()).issubset(set(tokens.get('scope', '').split())):
                raise HTTPException(400, 'Permissões incompletas; autorize novamente')
            identity = remote('GET', 'https://www.googleapis.com/youtube/v3/channels',
                              params={'part': 'id,snippet', 'mine': 'true'}, headers={'Authorization': 'Bearer ' + tokens['access_token']})
            items = identity.get('items', [])
            if len(items) != 1:
                raise HTTPException(400, 'Selecione um único canal do YouTube na autorização')
            channel = items[0]
            gid, secret = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
            account = {'id': channel['id'], 'name': channel['snippet']['title'], 'grant_id': gid, 'grant_secret': secret}
            payload = {'account_id': channel['id'], 'tokens': tokens, 'token_expires': time.time() + tokens.get('expires_in', 3600)}
            with lock, db() as conn:
                conn.execute('INSERT INTO grants VALUES (?,?,?,?)', (gid, hashed(secret), seal(payload), time.time() + 600))
                conn.execute('UPDATE sessions SET status=?,payload=? WHERE id=?', ('ready', seal(account), row['id']))
            return '<html lang="pt-BR"><meta charset="utf-8"><title>AutoPost</title><p>Autorização recebida. Volte ao AutoPost e confirme o canal exibido.</p></html>'
        except Exception:
            with db() as conn:
                conn.execute('UPDATE sessions SET status=?,payload=? WHERE id=?', ('failed', seal({}), row['id']))
            return HTMLResponse('<html lang="pt-BR"><meta charset="utf-8"><p>Não foi possível conectar. Volte ao AutoPost e tente novamente.</p></html>', status_code=400)

    @app.get('/oauth/poll/{sid}')
    def poll(sid: str, authorization: str | None = Header(default=None)):
        secret_hash = token_header(authorization)
        with db() as conn:
            row = conn.execute('SELECT * FROM sessions WHERE id=? AND expires>?', (sid, time.time())).fetchone()
        if not row or not secrets.compare_digest(row['poll_hash'], secret_hash):
            raise HTTPException(401, 'Sessão inválida')
        # Same encrypted result can be fetched again after a lost response, until session expiry.
        if row['status'] == 'ready':
            return {'status': 'ready', 'account': unseal(row['payload'])}
        return {'status': 'failed' if row['status'] == 'failed' else 'pending'}

    def grant(conn, gid, authorization):
        secret_hash = token_header(authorization)
        row = conn.execute('SELECT * FROM grants WHERE id=? AND expires>?', (gid, time.time())).fetchone()
        if not row or not secrets.compare_digest(row['secret_hash'], secret_hash):
            raise HTTPException(401, 'Reconecte a conta')
        return unseal(row['payload'])

    @app.post('/grants/{gid}/access')
    def access(gid: str, authorization: str | None = Header(default=None)):
        with lock, db() as conn:
            payload = grant(conn, gid, authorization)
            if payload['token_expires'] < time.time() + 120:
                refreshed = remote('POST', 'https://oauth2.googleapis.com/token', data={
                    'grant_type': 'refresh_token', 'client_id': client_id, 'client_secret': client_secret,
                    'refresh_token': payload['tokens']['refresh_token']})
                payload['tokens'].update(refreshed)
                payload['token_expires'] = time.time() + refreshed.get('expires_in', 3600)
            conn.execute('UPDATE grants SET payload=?,expires=? WHERE id=?', (seal(payload), time.time()+90*86400, gid))
        return {'account_id': payload['account_id'], 'access_token': payload['tokens']['access_token']}

    @app.delete('/grants/{gid}')
    def disconnect(gid: str, authorization: str | None = Header(default=None)):
        with lock, db() as conn:
            grant(conn, gid, authorization)
            conn.execute('DELETE FROM grants WHERE id=?', (gid,))
        # Do not revoke all Google grants: this can affect another installation sharing the client ID.
        return {'disconnected': True}

    return app
