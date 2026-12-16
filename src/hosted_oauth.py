"""Client for the AutoPost-owned Meta broker; provider secrets remain on the server."""
import json
import re
import time
import requests
from urllib.parse import parse_qs, urlsplit

from connections import Connections, server_url
from vault import Vault

IG_SCOPES = {'instagram_business_basic', 'instagram_business_content_publish'}
FB_SCOPES = {'pages_show_list', 'pages_read_engagement', 'pages_manage_posts'}


def load_hosted_client(distribution):
    path = distribution / 'social-desktop.json'
    if not path.exists():
        return {}
    value = json.loads(path.read_text(encoding='utf-8-sig'))
    allowed = {'auth_server', 'instagram_client_id', 'facebook_client_id', 'facebook_config_id'}
    if (not isinstance(value, dict) or not set(value) <= allowed or 'auth_server' not in value or
            not {'instagram_client_id', 'facebook_client_id'} & set(value)):
        raise ValueError('O cadastro social deve conter somente o endereço público e o ID do aplicativo.')
    for field in set(value) - {'auth_server'}:
        if not isinstance(value[field], str) or not re.fullmatch(r'[0-9]{1,30}', value[field]):
            raise ValueError('ID do cadastro social inválido.')
    if 'facebook_config_id' in value and 'facebook_client_id' not in value:
        raise ValueError('Configuração Facebook sem aplicativo.')
    value['auth_server'] = server_url(value['auth_server'])
    return value


def opaque(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_-]{43}', value):
        raise RuntimeError('O servidor retornou uma autorização inválida.')
    return value


class InstagramConnections(Connections):
    provider = 'instagram'
    label = 'Instagram'

    def __init__(self, folder, distribution, session=None):
        self.client = load_hosted_client(distribution)
        if self.provider + '_client_id' not in self.client:
            self.client = {}
        if self.client:
            super().__init__(folder, self.client['auth_server'], session)
        else:
            self.url = ''
            self.http = session
        self.vault = Vault(folder / 'meta-accounts.bin')

    def accounts(self):
        if not self.client:
            return {}
        account = super().accounts().get(self.provider)
        return {self.provider: {'id': account['id'], 'name': account['name']}} if account else {}

    def validate_authorization(self, target):
        url = urlsplit(target)
        params = parse_qs(url.query)
        expected = {'client_id': self.client[self.provider + '_client_id'],
                    'redirect_uri': self.url + '/oauth/callback/' + self.provider + '/', 'response_type': 'code'}
        if self.provider == 'facebook' and self.client.get('facebook_config_id'):
            expected.update(config_id=self.client['facebook_config_id'], override_default_response_type='true')
            extras = {'state'}
        else:
            extras = {'state', 'scope'}
            scopes = FB_SCOPES if self.provider == 'facebook' else IG_SCOPES
            if len(params.get('scope', [])) != 1 or set(re.split(r'[,\s]+', params['scope'][0])) != scopes:
                raise RuntimeError('O servidor retornou permissões inesperadas.')
        host, path = ('www.facebook.com', '/v26.0/dialog/oauth') if self.provider == 'facebook' else ('www.instagram.com', '/oauth/authorize')
        if (url.scheme != 'https' or url.netloc != host or url.path != path or url.fragment or
                any(params.get(k) != [v] for k, v in expected.items()) or
                len(params.get('state', [])) != 1 or set(params) != {*expected, *extras}):
            raise RuntimeError('O servidor retornou um endereço de autorização inesperado.')
        opaque(params['state'][0])

    def connect(self, provider, stop, open_browser, timeout=600, select_page=None):
        if provider != self.provider:
            raise ValueError('Integração desconhecida.')
        if not self.client:
            raise RuntimeError('O login do ' + self.label + ' ainda está sendo ativado nesta edição.')
        capabilities = self.call('GET', '/capabilities')
        if capabilities.get(provider, {}).get('login') is not True:
            raise RuntimeError('O serviço do ' + self.label + ' ainda precisa de ativação pelo responsável pelo AutoPost.')
        result = self.call('POST', '/oauth/start/' + provider)
        sid, poll_secret = opaque(result.get('session_id')), opaque(result.get('poll_secret'))
        self.validate_authorization(result.get('authorize_url', ''))
        if stop.is_set():
            raise RuntimeError('Conexão cancelada.')
        if open_browser(result['authorize_url']) is False:
            raise RuntimeError('Não foi possível abrir o navegador para conectar o ' + self.label + '.')
        deadline = time.monotonic() + min(timeout, 600)
        while time.monotonic() < deadline and not stop.wait(2):
            status = self.call('GET', '/oauth/poll/' + sid, poll_secret)
            if status.get('status') == 'failed':
                if provider == 'facebook':
                    if status.get('reason') == 'no_pages':
                        raise RuntimeError('Nenhuma Página foi autorizada para publicar. Entre com o perfil administrador da Página e selecione-a na autorização do Facebook.')
                    raise RuntimeError('O Facebook não concluiu o login. Tente novamente e autorize a Página e as permissões solicitadas.')
                raise RuntimeError('Login não concluído. Confira as permissões e se a conta Instagram é profissional.')
            if status.get('status') == 'select_page' and provider == 'facebook':
                pages = status.get('pages')
                if (not isinstance(pages, list) or not 1 <= len(pages) <= 2000 or
                        any(not isinstance(p, dict) or not isinstance(p.get('id'), str) or
                            not re.fullmatch(r'[0-9]{1,30}', p['id']) or not isinstance(p.get('name'), str) or
                            not p['name'].strip() or len(p['name']) > 200 for p in pages) or
                        len({p['id'] for p in pages}) != len(pages)):
                    raise RuntimeError('O servidor retornou uma lista de Páginas inválida.')
                if not select_page:
                    raise RuntimeError('Escolha a Página pelo aplicativo AutoPost para concluir.')
                selected = select_page(pages)
                if stop.is_set() or selected is None:
                    raise RuntimeError('Conexão cancelada.')
                if selected not in {p['id'] for p in pages}:
                    raise RuntimeError('Página não autorizada.')
                self.call('POST', '/oauth/select/' + sid, poll_secret, json={'page_id': selected})
                continue
            if status.get('status') != 'ready':
                continue
            account = status.get('account', {})
            if (account.get('provider') != provider or not isinstance(account.get('id'), str) or
                    not account['id'].isdigit() or not isinstance(account.get('name'), str) or
                    not account['name'].strip() or len(account['name']) > 200):
                raise RuntimeError('O servidor não confirmou a identidade da conta.')
            opaque(account.get('grant_id'))
            opaque(account.get('grant_secret'))
            # Confirm and activate the short-lived ticket before persisting it.
            access = self.call('POST', '/grants/' + account['grant_id'] + '/access', account['grant_secret'])
            if access.get('account_id') != account['id'] or access.get('provider') != provider or not access.get('access_token'):
                raise RuntimeError('A autorização retornou uma conta diferente da selecionada.')
            if stop.is_set():
                self.call('DELETE', '/grants/' + account['grant_id'], account['grant_secret'])
                raise RuntimeError('Conexão cancelada.')
            self.save(provider, {k: account[k] for k in ('id', 'name', 'grant_id', 'grant_secret')})
            return {'id': account['id'], 'name': account['name']}
        raise RuntimeError('Conexão cancelada ou expirada. Você pode tentar novamente.')

    def access(self, provider, expected_id):
        if provider != self.provider:
            raise ValueError('Integração desconhecida.')
        # The public accounts() view intentionally never exposes the grant secret.
        account = super().accounts().get(provider)
        if not account or account['id'] != expected_id:
            raise RuntimeError('Reconecte a conta original deste pedido para continuar.')
        response = self.call('POST', '/grants/' + opaque(account['grant_id']) + '/access', opaque(account['grant_secret']))
        if response.get('account_id') != expected_id or response.get('provider') != provider or not response.get('access_token'):
            raise RuntimeError('O servidor retornou uma conta diferente da selecionada.')
        return response['access_token']

    def media_credentials(self, expected_id, job_id):
        if not re.fullmatch(r'[a-f0-9-]{36}', job_id):
            raise ValueError('Identificador de pedido inválido.')
        account = super().accounts().get(self.provider)
        if not account or account['id'] != expected_id:
            raise RuntimeError('Reconecte a conta Instagram original deste pedido.')
        return '/grants/' + opaque(account['grant_id']) + '/media/' + job_id, opaque(account['grant_secret'])

    def check_publication(self):
        if self.call('GET', '/capabilities').get('instagram', {}).get('publish') is not True:
            raise RuntimeError('Sua conta Instagram está conectada, mas falta ativar o armazenamento temporário dos Reels no serviço do AutoPost. Não é necessário refazer o login.')

    def stage_media(self, expected_id, job_id, source, fingerprint):
        self.check_publication()
        path, secret = self.media_credentials(expected_id, job_id)
        size = source.stat().st_size
        result = self.call('POST', path, secret, json={'size': size, 'sha256': fingerprint})
        if result.get('status') == 'pending':
            try:
                with source.open('rb') as stream:
                    reply = self.http.request('PUT', self.url + path, data=stream,
                        headers={'Authorization': 'Bearer ' + secret, 'Content-Type': 'video/mp4', 'Content-Length': str(size)},
                        timeout=(10, 300), allow_redirects=False)
                if reply.status_code != 200:
                    raise RuntimeError('O armazenamento temporário recusou o vídeo (HTTP %s). Original preservado.' % reply.status_code)
                result = reply.json()
            except requests.RequestException:
                raise RuntimeError('O envio temporário foi interrompido. Inicie novamente para continuar o mesmo pedido.') from None
        if (result.get('status') != 'ready' or result.get('size') != size or result.get('sha256') != fingerprint
                or not isinstance(result.get('video_url'), str)
                or not re.fullmatch(re.escape(self.url) + r'/media/[A-Za-z0-9_-]{43}', result['video_url'])
                or not isinstance(result.get('expires_at'), (int, float)) or result['expires_at'] < time.time() + 360):
            raise RuntimeError('O serviço não confirmou um vídeo temporário válido. Original preservado.')
        return result

    def release_media(self, expected_id, job_id):
        path, secret = self.media_credentials(expected_id, job_id)
        self.call('DELETE', path, secret)


class FacebookConnections(InstagramConnections):
    provider = 'facebook'
    label = 'Facebook'

    def check_publication(self):
        if self.call('GET', '/capabilities').get('facebook', {}).get('publish') is not True:
            raise RuntimeError('Página conectada. A publicação pelo Facebook ainda está em preparação nesta edição.')
