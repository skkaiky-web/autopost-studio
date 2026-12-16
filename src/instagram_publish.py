"""Instagram Login Reels publishing with durable, at-most-once publication."""
import json
from pathlib import Path
import re
import time

import requests
from core import digest
from vault import Vault

API = 'https://graph.instagram.com/v26.0'
MAX_BYTES = 95 * 1024 * 1024


class InstagramAuthorizationError(RuntimeError):
    """An explicit Graph OAuth rejection, not an ambiguous transport failure."""


class InstagramProvider:
    def __init__(self, folder, connections, account_id, session=None):
        if not re.fullmatch(r'[0-9]{1,30}', account_id):
            raise ValueError('Conta Instagram inválida.')
        self.folder, self.connections, self.account_id = Path(folder), connections, account_id
        self.http = session or requests.Session()

    def journal(self, job_id):
        if not re.fullmatch(r'[a-f0-9-]{36}', job_id):
            raise ValueError('Identificador de pedido inválido.')
        return Vault(self.folder / 'instagram-uploads' / (job_id + '.bin'))

    @staticmethod
    def result(status, success=False, detail='', video_id=None):
        return {'status': status, 'results': [{'platform': 'instagram', 'success': success,
                                              'detail': detail, 'video_id': video_id}]}

    def submit(self, job):
        if json.loads(job['platforms']) != ['instagram']:
            raise ValueError('Pedido para uma rede diferente do Instagram.')
        source = Path(job['source'])
        if source.suffix.lower() != '.mp4' or not 0 < source.stat().st_size <= MAX_BYTES:
            raise ValueError('Para Reels, use um MP4 de até 95 MiB. O original será preservado.')
        caption = job['caption'].strip()
        if not caption or len(caption) > 2200:
            raise ValueError('A legenda do Instagram deve ter entre 1 e 2200 caracteres.')
        vault = self.journal(job['id'])
        if vault.read():
            raise RuntimeError('Pedido Instagram já registrado; consulte o mesmo envio.')
        extras = json.loads(job.get('extras', '{}'))
        vault.write({'stage': 'prepared', 'account_id': self.account_id, 'source': str(source),
                     'fingerprint': job['fingerprint'], 'caption': caption,
                     'synthetic': extras.get('synthetic') is True})
        return self.result('processing', detail='Instagram: preparando Reel')

    def request(self, method, path, token, **kwargs):
        try:
            reply = self.http.request(method, API + path, headers={'Authorization': 'Bearer ' + token},
                                      timeout=(10, 60), allow_redirects=False, **kwargs)
        except requests.RequestException:
            raise RuntimeError('A conexão com o Instagram foi interrompida. Inicie novamente para consultar o mesmo pedido, sem duplicar a publicação.') from None
        try:
            data = reply.json()
        except ValueError:
            raise RuntimeError('Resposta incompleta do Instagram. Consulte o mesmo pedido novamente.') from None
        error = data.get('error') if isinstance(data, dict) else None
        if (isinstance(error, dict) and error.get('type') == 'OAuthException'
                and error.get('code') == 190):
            raise InstagramAuthorizationError('A autorização do Instagram expirou ou foi invalidada. Em Contas e conexão, clique em Conectar conta no Instagram e autorize novamente. Depois retome a fila. O vídeo original foi preservado.')
        if reply.status_code == 401:
            raise RuntimeError('O Instagram recusou a autenticação (HTTP 401). Reconecte a conta em Contas e conexão. O pedido permanece salvo para verificação, sem reenvio automático.')
        if not 200 <= reply.status_code < 300:
            raise RuntimeError(f'O Instagram recusou a operação (HTTP {reply.status_code}). O original permanece na origem; confira permissões, formato e limites da conta.')
        if not isinstance(data, dict) or data.get('error'):
            raise RuntimeError('O Instagram não confirmou a operação. Original preservado.')
        return data

    @staticmethod
    def identifier(data):
        value = str(data.get('id', ''))
        if not re.fullmatch(r'[0-9]{1,30}', value):
            raise RuntimeError('Identificador inesperado do Instagram. Confira o pedido no histórico.')
        return value

    def terminal(self, vault, record, job_id, *, success=False, detail=''):
        record.update(stage='complete' if success else 'failed', error=detail)
        vault.write(record)  # Commit confirmation before optional staging cleanup.
        try:
            self.connections.release_media(self.account_id, job_id)
        except (RuntimeError, requests.RequestException):
            pass  # URL expires independently; scheduled cleanup removes temporary bytes.
        return self.result('completed' if success else 'failed', success, detail,
                           record.get('post_id') or ('container:' + record['container_id'] if success else None))

    def status(self, job_id):
        vault = self.journal(job_id)
        record = vault.read()
        if not record:
            return self.result('failed', detail='Pedido Instagram sem registro local. Nenhum reenvio foi feito.')
        if record['account_id'] != self.account_id:
            raise RuntimeError('Reconecte a conta Instagram original deste pedido.')
        stage = record['stage']
        if stage == 'complete':
            return self.result('completed', True, video_id=record.get('post_id') or 'container:' + record['container_id'])
        if stage == 'failed':
            return self.result('failed', detail=record['error'])
        if stage == 'creating':
            return self.terminal(vault, record, job_id, detail='A resposta de criação do Reel foi perdida. O original foi preservado; nenhum novo contêiner foi criado automaticamente.')
        if stage == 'prepared':
            source = Path(record['source'])
            if not source.is_file() or digest(source) != record['fingerprint']:
                raise RuntimeError('O vídeo foi removido ou alterado. Restaure o original para continuar.')
            token = self.connections.access('instagram', self.account_id)
            profile = self.request('GET', '/me', token, params={'fields': 'user_id'})
            if str(profile.get('user_id', '')) != self.account_id:
                raise RuntimeError('O Instagram não confirmou a conta original. Reconecte a conta antes de enviar o vídeo.')
            media = self.connections.stage_media(self.account_id, job_id, source, record['fingerprint'])
            if media.get('status') != 'ready':
                raise RuntimeError('O envio temporário ainda não foi confirmado.')
            record.update(stage='creating', started=time.time(), checks=0, next_check=0)
            vault.write(record)
            body = {'media_type': 'REELS', 'video_url': media['video_url'], 'caption': record['caption']}
            if record['synthetic']:
                body['is_ai_generated'] = True
            try:
                data = self.request('POST', '/' + self.account_id + '/media', token, json=body)
            except InstagramAuthorizationError:
                # Graph explicitly rejected authentication: no container was created.
                # A timeout, malformed response or generic 401 must never take this path.
                record.update(stage='prepared')
                vault.write(record)
                raise
            record.update(stage='processing', container_id=self.identifier(data))
            vault.write(record)
            return self.result('processing', detail='Instagram: vídeo recebido; preparando Reel')
        if time.time() < record.get('next_check', 0):
            return self.result('processing', detail='Instagram: aguardando processamento e confirmação')
        token = self.connections.access('instagram', self.account_id)
        data = self.request('GET', '/' + record['container_id'], token, params={'fields': 'id,status_code'})
        if self.identifier(data) != record['container_id']:
            return self.terminal(vault, record, job_id, detail='O Instagram retornou outro contêiner. Original preservado.')
        status = data.get('status_code')
        # PUBLISHED is Meta's documented confirmation after a lost media_publish response.
        if status == 'PUBLISHED':
            return self.terminal(vault, record, job_id, success=True, detail='Instagram confirmou o Reel publicado.')
        if status in ('ERROR', 'EXPIRED'):
            return self.terminal(vault, record, job_id, detail='O Instagram não processou o Reel ou o contêiner expirou. Original preservado.')
        if status == 'FINISHED' and record['stage'] == 'processing':
            record.update(stage='posting', checks=0)
            vault.write(record)  # Never POST media_publish twice, even after a timeout/crash.
            try:
                data = self.request('POST', '/' + self.account_id + '/media_publish', token,
                                    json={'creation_id': record['container_id']})
            except InstagramAuthorizationError:
                record.update(stage='processing')
                vault.write(record)
                raise
            record.update(stage='verifying', post_id=self.identifier(data), next_check=time.time() + 60)
            vault.write(record)
            return self.result('processing', detail='Instagram: verificando publicação do Reel')
        record.update(checks=record.get('checks', 0) + 1, next_check=time.time() + 60)
        vault.write(record)
        if record['checks'] >= 5:
            return self.terminal(vault, record, job_id, detail='O Instagram não confirmou a publicação após cinco consultas. Confira a conta antes de outro envio; o original foi preservado.')
        return self.result('processing', detail='Instagram: aguardando processamento e confirmação')
