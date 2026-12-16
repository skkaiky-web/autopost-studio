"""Public-client OAuth for X. No confidential application secrets in the desktop."""
import base64
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import secrets
import time
from urllib.parse import parse_qs, urlencode, urlsplit

import requests
from native_oauth import NativeConnections
from vault import Vault

X_SCOPES = 'tweet.read tweet.write users.read offline.access media.write'


def load_x_client(distribution):
    path = Path(distribution) / 'x-desktop.json'
    if not path.exists():
        return {}
    try:
        config = json.loads(path.read_text(encoding='utf-8-sig'))
        if set(config) != {'client_id', 'redirect_uri'} or not isinstance(config['client_id'], str) or not config['client_id'].strip():
            raise ValueError()
        url = urlsplit(config['redirect_uri'])
        if (url.scheme != 'http' or url.hostname != '127.0.0.1' or not url.port or
                not 1024 <= url.port <= 65535 or url.path != '/oauth2callback/x' or
                url.username or url.password or url.query or url.fragment):
            raise ValueError()
        return config
    except (ValueError, KeyError, TypeError):
        raise RuntimeError('O cadastro X desta edição está inválido. Use um cliente nativo com retorno local e sem chave secreta.') from None


def browser_code(authorize_url, client, scopes, stop, open_browser, timeout=600):
    redirect = client['redirect_uri']
    address = urlsplit(redirect)
    state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b'=').decode()
    outcome = {}

    class Callback(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            target = urlsplit(self.path)
            query = parse_qs(target.query)
            if (outcome or target.path != address.path or self.headers.get('Host') != address.netloc or
                    len(query.get('state', [])) != 1 or not secrets.compare_digest(query['state'][0], state)):
                self.send_error(400, 'Invalid callback')
                return
            if len(query.get('code', [])) == 1 and not query.get('error'):
                outcome['code'] = query['code'][0]
                message = 'Autorização recebida. Volte ao AutoPost para concluir a conexão.'
            else:
                outcome['error'] = True
                message = 'Autorização cancelada. Volte ao AutoPost.'
            body = ('<!doctype html><html lang="pt-BR"><meta charset="utf-8"><title>AutoPost</title><h1>AutoPost Studio</h1><p>' + message + '</p></html>').encode()
            self.send_response(200)
            for key, value in {'Content-Type': 'text/html; charset=utf-8', 'Content-Length': str(len(body)),
                               'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer',
                               'Content-Security-Policy': "default-src 'none'; frame-ancestors 'none'"}.items():
                self.send_header(key, value)
            self.end_headers()
            try:
                self.wfile.write(body)
            except OSError:
                pass

    class Listener(HTTPServer):
        def get_request(self):
            sock, address = super().get_request()
            sock.settimeout(2)
            return sock, address

        def handle_error(self, *_):
            pass

    try:
        listener = Listener(('127.0.0.1', address.port), Callback)
    except OSError:
        raise RuntimeError('A porta de retorno do login X está ocupada. Feche outro login do AutoPost e tente novamente.') from None
    with listener:
        listener.timeout = 0.5
        params = dict(response_type='code', client_id=client['client_id'], redirect_uri=redirect,
                      scope=scopes, state=state, code_challenge=challenge, code_challenge_method='S256')
        if not open_browser(authorize_url + '?' + urlencode(params)):
            raise RuntimeError('Não foi possível abrir o navegador padrão do Windows.')
        deadline = time.monotonic() + timeout
        while not outcome and not stop.is_set() and time.monotonic() < deadline:
            listener.handle_request()
    if stop.is_set() or not outcome:
        raise RuntimeError('Conexão cancelada ou expirada. Tente novamente.')
    if outcome.get('error'):
        raise RuntimeError('Você cancelou a autorização. Nenhuma conta foi conectada.')
    return outcome['code'], verifier


class XConnections(NativeConnections):
    provider = 'twitter'
    scopes = X_SCOPES

    def __init__(self, folder, distribution, session=None):
        self.client = load_x_client(distribution)
        self.vault = Vault(Path(folder) / 'x-accounts.bin')
        self.http = session or requests.Session()

    def request(self, method, url, **kwargs):
        try:
            response = self.http.request(method, url, timeout=(10, 40), allow_redirects=False, **kwargs)
            if response.status_code != 200:
                raise RuntimeError('O X recusou a conexão (HTTP %s). Verifique as permissões e o acesso à API do aplicativo.' % response.status_code)
            return response.json()
        except (requests.RequestException, ValueError):
            raise RuntimeError('Não foi possível concluir a conexão com o X. Tente novamente.') from None

    def token(self, **values):
        return self.request('POST', 'https://api.x.com/2/oauth2/token',
                            data={'client_id': self.client['client_id'], **values})

    def connect(self, provider, stop, open_browser, timeout=600):
        if provider != self.provider:
            raise ValueError('Integração desconhecida.')
        if not self.client:
            raise RuntimeError('Falta ativar o cadastro X do AutoPost nesta edição. Depois da ativação, basta clicar em Conectar conta e autorizar no navegador.')
        code, verifier = browser_code('https://x.com/i/oauth2/authorize', self.client, self.scopes, stop, open_browser, timeout)
        tokens = self.token(code=code, code_verifier=verifier, redirect_uri=self.client['redirect_uri'], grant_type='authorization_code')
        if (not tokens.get('access_token') or not tokens.get('refresh_token') or
                not set(self.scopes.split()).issubset(tokens.get('scope', '').split())):
            raise RuntimeError('As permissões de publicação no X não foram concedidas. Autorize novamente.')
        identity = self.request('GET', 'https://api.x.com/2/users/me', headers={'Authorization': 'Bearer ' + tokens['access_token']})
        user = identity.get('data', {})
        if not user.get('id') or not user.get('username'):
            raise RuntimeError('O X não confirmou a identidade da conta. Nenhuma autorização foi salva.')
        account = {'id': str(user['id']), 'name': '@' + user['username']}
        if stop.is_set():
            raise RuntimeError('Conexão cancelada. Nenhuma autorização foi salva.')
        self.vault.write({'client_id': self.client['client_id'], 'account': account, 'tokens': tokens,
                          'expires': time.time() + tokens.get('expires_in', 7200)})
        return account
