"""Desktop client for the application's own OAuth service."""
import time
import math
import re
import threading
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit
import requests
from vault import Vault


def retry_delay(value):
    try:
        delay = int(value) if str(value).strip().isdigit() else math.ceil(parsedate_to_datetime(value).timestamp() - time.time())
        return max(1, delay)
    except (TypeError, ValueError, OverflowError):
        return 60


class ConnectionRateLimit(RuntimeError):
    def __init__(self, delay):
        self.retry_after = delay
        super().__init__(f'O serviço de conexão limitou as solicitações (HTTP 429). Aguarde cerca de {delay} segundo(s) e retome o mesmo pedido. Não é necessário reconectar a conta. O original foi preservado.')


class MediaSlotBusy(RuntimeError):
    def __init__(self):
        super().__init__('Instagram: há outro vídeo no armazenamento temporário. Retome a fila para concluir primeiro o pedido pendente. Se ele estiver em outra instalação, conclua-o lá ou aguarde a expiração do envio temporário (até 2 horas). Não é necessário reconectar a conta. O original foi preservado.')


def server_url(value):
    url = urlsplit(value.strip())
    if url.scheme != 'https' or not url.hostname or url.username or url.password or url.query or url.fragment or url.path not in ('', '/'):
        raise ValueError('Informe a origem HTTPS do servidor do AutoPost, sem caminho ou credenciais.')
    return value.strip().rstrip('/')


class Connections:
    def __init__(self, folder, url, session=None):
        self.url = server_url(url)
        self.vault = Vault(folder / 'accounts.bin')
        self.http = session or requests.Session()
        self._access_cache = {}
        self.retry_stop = threading.Event()
        self.retry_report = lambda _: None

    def configure_retry(self, stop, report):
        self.retry_stop, self.retry_report = stop, report

    def wait_rate_limit(self, delay):
        for remaining in range(delay, 0, -1):
            if remaining == delay or remaining % 10 == 0:
                self.retry_report(f'Serviço de conexão ocupado (HTTP 429). Nova consulta em {remaining}s; você pode pausar.')
            if self.retry_stop.wait(1):
                raise RuntimeError('Espera cancelada. O pedido continua salvo e o original foi preservado.')

    def call(self, method, path, secret=None, **kw):
        access = method == 'POST' and re.fullmatch(r'/grants/[A-Za-z0-9_-]{43}/access', path)
        safe_retry = bool(access or method == 'GET' and (path == '/capabilities' or re.fullmatch(r'/oauth/poll/[A-Za-z0-9_-]{43}',path)))
        key = (path, secret)
        cached = self._access_cache.get(key) if access else None
        if cached and cached[0] > time.monotonic():
            return dict(cached[1])
        self._access_cache.pop(key, None)
        headers = {'Authorization': 'Bearer ' + secret} if secret else {}
        waited = 0
        for attempt in range(4):
            try:
                response = self.http.request(method, self.url + path, headers=headers, timeout=(10, 45), allow_redirects=False, **kw)
            except requests.RequestException:
                raise RuntimeError('Não foi possível acessar o servidor de conexão.') from None
            if response.status_code in (409, 429) and re.fullmatch(r'/grants/[A-Za-z0-9_-]{43}/media/[a-f0-9-]{36}', path):
                try:
                    error = response.json()
                except ValueError:
                    error = {}
                if isinstance(error, dict) and (error.get('code') == 'media_busy' or
                        error.get('error') == 'Há outro envio temporário em andamento. Aguarde a limpeza ou conclua o pedido.'):
                    raise MediaSlotBusy()
            if response.status_code != 429: break
            delay = retry_delay(response.headers.get('Retry-After'))
            if not safe_retry or attempt == 3 or waited + delay > 180:
                raise ConnectionRateLimit(delay)
            self.wait_rate_limit(delay)
            waited += delay
        if response.status_code != 200:
            raise RuntimeError('Servidor de conexão recusou a operação (HTTP %s). Verifique a configuração ou reconecte a conta.' % response.status_code)
        try:
            result = response.json()
        except ValueError:
            raise RuntimeError('O serviço de conexão retornou uma resposta incompleta. O pedido foi preservado.') from None
        if access and isinstance(result,dict) and result.get('access_token'):
            expiry = result.get('expires_at')
            if type(expiry) in (int,float) and math.isfinite(expiry):
                ttl = min(300, expiry - time.time() - 60)
                if ttl > 0:
                    self._access_cache[key] = (time.monotonic() + ttl,dict(result))
        return result

    def accounts(self):
        return self.vault.read().get(self.url, {})

    def connect(self, provider, stop, open_browser):
        result = self.call('POST', '/oauth/start/' + provider)
        auth = urlsplit(result['authorize_url'])
        if provider != 'youtube' or auth.scheme != 'https' or auth.hostname != 'accounts.google.com':
            raise RuntimeError('O servidor retornou um endereço de autorização inesperado.')
        open_browser(result['authorize_url'])
        deadline = time.monotonic() + 600
        while time.monotonic() < deadline and not stop.wait(2):
            status = self.call('GET', '/oauth/poll/' + result['session_id'], result['poll_secret'])
            if status['status'] == 'failed':
                raise RuntimeError('Login não concluído. Verifique o consentimento e o cadastro do aplicativo.')
            if status['status'] == 'ready':
                # Caller confirms the channel shown before persisting the grant.
                return status['account']
        raise RuntimeError('Conexão cancelada ou expirada. Você pode tentar novamente.')

    def save(self, provider, account):
        getattr(self, '_access_cache', {}).clear()
        data = self.vault.read()
        data.setdefault(self.url, {})[provider] = account
        self.vault.write(data)

    def disconnect(self, provider):
        getattr(self, '_access_cache', {}).clear()
        data = self.vault.read()
        account = data.get(self.url, {}).get(provider)
        if account:
            self.call('DELETE', '/grants/' + account['grant_id'], account['grant_secret'])
            del data[self.url][provider]
            self.vault.write(data)

    def access(self, provider, expected_id):
        account = self.accounts().get(provider)
        if not account or account['id'] != expected_id:
            raise RuntimeError('Reconecte a conta original deste pedido para continuar.')
        result = self.call('POST', '/grants/' + account['grant_id'] + '/access', account['grant_secret'])
        if result['account_id'] != expected_id:
            raise RuntimeError('O servidor retornou uma conta diferente da selecionada.')
        return result['access_token']
