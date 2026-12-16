"""Desktop PKCE callback; the confidential client secret stays in Cloudflare."""
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import re
import secrets
import time
from urllib.parse import parse_qs, urlsplit

from connections import Connections, server_url
from hosted_oauth import opaque
from vault import Vault

SCOPES = {'user.info.basic', 'video.publish'}


def load_tiktok_client(distribution):
    path = Path(distribution) / 'tiktok-desktop.json'
    if not path.exists():
        return {}
    value = json.loads(path.read_text(encoding='utf-8-sig'))
    if (not isinstance(value, dict) or set(value) != {'auth_server', 'client_key'}
            or not isinstance(value['client_key'], str) or not re.fullmatch(r'[A-Za-z0-9_-]{5,100}', value['client_key'])):
        raise ValueError('Cadastro público TikTok inválido. A chave secreta não deve estar no aplicativo.')
    value['auth_server'] = server_url(value['auth_server'])
    return value


class TikTokConnections(Connections):
    def __init__(self, folder, distribution, session=None):
        self.client = load_tiktok_client(distribution)
        if self.client:
            super().__init__(folder, self.client['auth_server'], session)
        else:
            self.url, self.http = '', session
        self.vault = Vault(Path(folder) / 'tiktok-accounts.bin')

    def accounts(self):
        account = super().accounts().get('tiktok') if self.client else None
        if not account or account.get('client_key') != self.client['client_key']:
            return {}
        return {'tiktok': {k: account[k] for k in ('id', 'name')}}

    def validate_authorization(self, target, redirect, challenge):
        url = urlsplit(target)
        params = parse_qs(url.query)
        expected = {'client_key': self.client['client_key'], 'redirect_uri': redirect, 'response_type': 'code',
                    'code_challenge': challenge, 'code_challenge_method': 'S256'}
        if (url.scheme != 'https' or url.netloc != 'www.tiktok.com' or url.path != '/v2/auth/authorize/' or url.fragment
                or set(params) != {*expected, 'state', 'scope'} or any(params.get(k) != [v] for k,v in expected.items())
                or len(params.get('scope', [])) != 1 or set(params['scope'][0].split(',')) != SCOPES
                or len(params.get('state', [])) != 1):
            raise RuntimeError('Endereço de autorização TikTok inválido.')
        return opaque(params['state'][0])

    def connect(self, provider, stop, open_browser, timeout=600):
        if provider != 'tiktok': raise ValueError('Integração desconhecida.')
        if not self.client:
            raise RuntimeError('O login TikTok aguarda o cadastro do aplicativo nesta edição. O usuário não precisa fornecer chaves.')
        if self.call('GET','/capabilities').get('tiktok',{}).get('login') is not True:
            raise RuntimeError('O serviço de login TikTok ainda está aguardando ativação.')
        verifier = secrets.token_urlsafe(64)
        challenge = hashlib.sha256(verifier.encode()).hexdigest()  # TikTok desktop requires hex, not base64url.
        outcome, state = {}, ''
        class Callback(BaseHTTPRequestHandler):
            def log_message(self, *_): pass
            def do_GET(self):
                target = urlsplit(self.path)
                query = parse_qs(target.query)
                if (outcome or target.path != '/oauth/tiktok/callback/'
                        or self.headers.get('Host') != '127.0.0.1:%s' % self.server.server_port
                        or len(query.get('state', [])) != 1 or not secrets.compare_digest(query['state'][0], state)):
                    self.send_error(400, 'Invalid callback'); return
                if len(query.get('code', [])) == 1 and 0 < len(query['code'][0]) <= 4096 and 'error' not in query:
                    outcome['code'] = query['code'][0]
                else: outcome['error'] = True
                body = '<!doctype html><meta charset="utf-8"><title>AutoPost Studio</title><h1>AutoPost Studio</h1><p>Retorno recebido. Volte ao AutoPost para conferir a conexão.</p>'.encode()
                self.send_response(200)
                for k,v in {'Content-Type':'text/html; charset=utf-8','Content-Length':str(len(body)), 'Cache-Control':'no-store',
                            'Referrer-Policy':'no-referrer', 'Content-Security-Policy':"default-src 'none'; frame-ancestors 'none'"}.items(): self.send_header(k,v)
                self.end_headers()
                try: self.wfile.write(body)
                except OSError: pass
        class Listener(HTTPServer):
            def get_request(self):
                sock, address = super().get_request(); sock.settimeout(2); return sock, address
            def handle_error(self, *_): pass
        with Listener(('127.0.0.1',0), Callback) as listener:
            listener.timeout = 0.5
            redirect = 'http://127.0.0.1:%s/oauth/tiktok/callback/' % listener.server_port
            start = self.call('POST','/oauth/start/tiktok', json={'redirect_uri':redirect, 'code_challenge':challenge})
            sid, secret = opaque(start.get('session_id')), opaque(start.get('poll_secret'))
            state = self.validate_authorization(start.get('authorize_url',''), redirect, challenge)
            if stop.is_set() or open_browser(start['authorize_url']) is False:
                raise RuntimeError('Conexão cancelada ou navegador indisponível.')
            deadline = time.monotonic() + min(timeout,600)
            while not outcome and not stop.is_set() and time.monotonic() < deadline: listener.handle_request()
        if stop.is_set() or not outcome or outcome.get('error'):
            raise RuntimeError('A autorização TikTok foi cancelada ou expirou.')
        self.call('POST','/oauth/tiktok/complete/' + sid, secret,
                  json={'state':state, 'code':outcome['code'], 'code_verifier':verifier})
        result = self.call('GET','/oauth/poll/' + sid, secret)
        account = result.get('account',{})
        if (result.get('status') != 'ready' or account.get('provider') != 'tiktok'
                or not isinstance(account.get('id'),str) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,200}',account['id'])
                or not isinstance(account.get('name'),str) or not account['name'].strip() or len(account['name']) > 200):
            raise RuntimeError('O TikTok não confirmou a identidade da conta.')
        gid, gs = opaque(account.get('grant_id')), opaque(account.get('grant_secret'))
        access = self.call('POST','/grants/' + gid + '/access',gs)
        if access.get('account_id') != account['id'] or access.get('provider') != 'tiktok' or not access.get('access_token'):
            raise RuntimeError('O servidor retornou uma conta TikTok diferente.')
        if stop.is_set():
            self.call('DELETE','/grants/' + gid,gs)
            raise RuntimeError('Conexão cancelada.')
        self.save('tiktok', {**{k:account[k] for k in ('id','name','grant_id','grant_secret')}, 'client_key':self.client['client_key']})
        return {k:account[k] for k in ('id','name')}

    def access(self, provider, expected_id):
        if provider != 'tiktok' or self.accounts().get(provider,{}).get('id') != expected_id:
            raise RuntimeError('Reconecte a conta TikTok original deste pedido.')
        # Connections.accounts() contains private grant fields; our public view does not.
        saved = super().accounts()['tiktok']
        result = self.call('POST','/grants/' + opaque(saved['grant_id']) + '/access',opaque(saved['grant_secret']))
        if result.get('account_id') != expected_id or result.get('provider') != provider or not result.get('access_token'):
            raise RuntimeError('Autorização TikTok incompatível com a conta selecionada.')
        return result['access_token']

    def public_posting_allowed(self):
        # Fail closed until the service's operator records the completed TikTok audit.
        return self.call('GET','/capabilities').get('tiktok',{}).get('public_posting') is True
