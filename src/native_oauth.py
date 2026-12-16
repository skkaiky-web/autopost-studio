"""Google desktop OAuth: browser + local callback + PKCE, with no hosted broker."""
import base64
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import secrets
import time
from urllib.parse import parse_qs, urlencode, urlsplit

import requests
from vault import Vault

SCOPES = 'https://www.googleapis.com/auth/youtube.upload https://www.googleapis.com/auth/youtube.readonly'


class NativeConnections:
    provider = 'youtube'
    scopes = SCOPES
    vault_name = 'google-accounts.bin'

    def __init__(self, folder, distribution, session=None):
        self.vault = Vault(Path(folder) / self.vault_name)
        self.http = session or requests.Session()
        self.config_path = Path(distribution) / 'google-desktop.json'
        self.client = {}
        if self.config_path.exists():
            try:
                self.client = json.loads(self.config_path.read_text(encoding='utf-8-sig'))['installed']
                client_id = self.client['client_id']
                if not isinstance(client_id, str) or not client_id.endswith('.apps.googleusercontent.com'):
                    raise ValueError()
            except (KeyError, ValueError, TypeError):
                raise RuntimeError('O cadastro Google desta edição está inválido. O responsável pelo AutoPost precisa corrigir a distribuição.') from None

    def accounts(self):
        record = self.vault.read()
        if record.get('client_id') != self.client.get('client_id'):
            return {}
        account = record.get('account')
        return {self.provider: {'id': account['id'], 'name': account['name']}} if account else {}

    def request(self, method, url, **kwargs):
        try:
            response = self.http.request(method, url, timeout=(10, 40), allow_redirects=False, **kwargs)
            if response.status_code != 200:
                raise RuntimeError('O Google não autorizou a operação. Tente conectar novamente; o cadastro do aplicativo pode precisar de liberação.')
            return response.json()
        except (requests.RequestException, ValueError):
            raise RuntimeError('Não foi possível concluir a conexão com o Google. Verifique a internet e tente novamente.') from None

    def token(self, **values):
        values['client_id'] = self.client['client_id']
        # Google desktop clients are public clients. This value is not a confidential Web client secret.
        if self.client.get('client_secret'):
            values['client_secret'] = self.client['client_secret']
        return self.request('POST', 'https://oauth2.googleapis.com/token', data=values)

    def connect(self, provider, stop, open_browser, timeout=600):
        if provider != self.provider:
            raise ValueError('Integração desconhecida.')
        if not self.client:
            raise RuntimeError('O login desta edição ainda não foi ativado pelo responsável pelo AutoPost. Falta registrar o aplicativo no Google e incluir o cadastro na distribuição. Você não precisa configurar servidor nem informar senha no programa.')
        state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(64)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b'=').decode()
        outcome = {}

        class Callback(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                target = urlsplit(self.path)
                query = parse_qs(target.query)
                valid = (not outcome and target.path == '/oauth2callback' and
                         self.headers.get('Host') == '127.0.0.1:%s' % self.server.server_port and
                         len(query.get('state', [])) == 1 and secrets.compare_digest(query['state'][0], state))
                if not valid:
                    self.send_error(400, 'Invalid callback')
                    return
                if len(query.get('code', [])) == 1 and not query.get('error'):
                    outcome['code'] = query['code'][0]
                    message = 'Autorização recebida. Volte ao AutoPost para concluir a conexão.'
                else:
                    outcome['error'] = True
                    message = 'Login cancelado. Volte ao AutoPost para tentar novamente.'
                body = ('<!doctype html><html lang="pt-BR"><meta charset="utf-8"><title>AutoPost</title><h1>AutoPost Studio</h1><p>' + message + '</p></html>').encode('utf-8')
                self.send_response(200)
                self.send_header('Content-Type', 'text/html; charset=utf-8')
                self.send_header('Content-Length', str(len(body)))
                self.send_header('Cache-Control', 'no-store')
                self.send_header('Referrer-Policy', 'no-referrer')
                self.send_header('Content-Security-Policy', "default-src 'none'; frame-ancestors 'none'")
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

        with Listener(('127.0.0.1', 0), Callback) as listener:
            listener.timeout = 0.5
            redirect = 'http://127.0.0.1:%s/oauth2callback' % listener.server_port
            params = {'client_id': self.client['client_id'], 'redirect_uri': redirect, 'response_type': 'code',
                      'scope': self.scopes, 'state': state, 'code_challenge': challenge, 'code_challenge_method': 'S256',
                      'access_type': 'offline', 'prompt': 'consent select_account'}
            if not open_browser('https://accounts.google.com/o/oauth2/v2/auth?' + urlencode(params)):
                raise RuntimeError('Não foi possível abrir o navegador padrão. Configure um navegador no Windows e tente novamente.')
            deadline = time.monotonic() + timeout
            while not outcome and not stop.is_set() and time.monotonic() < deadline:
                listener.handle_request()
        if stop.is_set() or not outcome:
            raise RuntimeError('A conexão foi cancelada ou expirou. Clique em Conectar conta para tentar novamente.')
        if outcome.get('error'):
            raise RuntimeError('Você cancelou a autorização no Google. Nenhuma conta foi conectada.')
        tokens = self.token(code=outcome['code'], code_verifier=verifier, redirect_uri=redirect, grant_type='authorization_code')
        if not tokens.get('access_token') or not tokens.get('refresh_token') or not set(self.scopes.split()).issubset(set(tokens.get('scope', '').split())):
            raise RuntimeError('As permissões necessárias não foram concedidas. Conecte novamente e autorize o acesso a ' + self.provider + '.')
        account = self.identify(tokens['access_token'])
        if stop.is_set():
            raise RuntimeError('Conexão cancelada. A conta não foi salva no programa.')
        self.vault.write({'client_id': self.client['client_id'], 'account': account, 'tokens': tokens,
                          'expires': time.time() + tokens.get('expires_in', 3600)})
        return account

    def identify(self, access_token):
        identity = self.request('GET', 'https://www.googleapis.com/youtube/v3/channels',
                                params={'part': 'id,snippet', 'mine': 'true'}, headers={'Authorization': 'Bearer ' + access_token})
        items = identity.get('items', [])
        if len(items) != 1:
            raise RuntimeError('A autorização precisa corresponder a um canal do YouTube. Selecione o canal desejado no Google e tente novamente.')
        return {'id': items[0]['id'], 'name': items[0]['snippet']['title']}

    def access(self, provider, expected_id):
        account = self.accounts().get(provider)
        if not account or account['id'] != expected_id:
            raise RuntimeError('Reconecte a conta original deste pedido para continuar.')
        record = self.vault.read()
        if record['expires'] < time.time() + 120:
            refreshed = self.token(refresh_token=record['tokens']['refresh_token'], grant_type='refresh_token')
            if not refreshed.get('access_token'):
                raise RuntimeError('A autorização expirou. Conecte o canal novamente.')
            record['tokens'].update(refreshed)
            record['expires'] = time.time() + refreshed.get('expires_in', 3600)
            self.vault.write(record)
        return record['tokens']['access_token']

    def disconnect(self, provider):
        if provider != self.provider:
            raise ValueError('Rede desconhecida')
        self.vault.write({})
