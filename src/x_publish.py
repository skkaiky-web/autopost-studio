"""X API v2 video publishing, with a recoverable upload journal."""
import json
from pathlib import Path
import re
import time

import requests
from core import digest
from vault import Vault

API = 'https://api.x.com/2'
CHUNK = 4 * 1024 * 1024


class XProvider:
    def __init__(self, folder, connections, account_id, session=None):
        self.folder, self.connections, self.account_id = Path(folder), connections, account_id
        self.http = session or requests.Session()

    def journal(self, job_id):
        if not re.fullmatch(r'[a-f0-9-]{36}', job_id):
            raise ValueError('Identificador de pedido inválido')
        return Vault(self.folder / 'x-uploads' / (job_id + '.bin'))

    def submit(self, job):
        if json.loads(job['platforms']) != ['twitter']:
            raise ValueError('Pedido para uma rede diferente de X.')
        source = Path(job['source'])
        if source.suffix.lower() != '.mp4':
            raise ValueError('Para o X, use um vídeo MP4. O arquivo original será preservado.')
        if not job['caption'].strip():
            raise ValueError('Informe o texto da publicação no X.')
        vault = self.journal(job['id'])
        if vault.read():
            raise RuntimeError('Pedido X já registrado; consulte o mesmo envio.')
        vault.write({'stage': 'prepared', 'account_id': self.account_id, 'source': str(source),
                     'fingerprint': job['fingerprint'], 'caption': job['caption'], 'offset': 0, 'segment': 0})
        return self.result('processing')

    @staticmethod
    def result(status, success=False, detail='', video_id=None):
        return {'status': status, 'results': [{'platform': 'twitter', 'success': success,
                                              'detail': detail, 'video_id': video_id}]}

    def fail(self, vault, record, detail):
        record.update(stage='failed', error=detail)
        vault.write(record)
        return self.result('failed', detail=detail)

    def request(self, method, path, token, **kwargs):
        try:
            reply = self.http.request(method, API + path, headers={'Authorization': 'Bearer ' + token},
                                      timeout=(10, 120), allow_redirects=False, **kwargs)
        except requests.RequestException:
            raise RuntimeError('A conexão com o X foi interrompida. O pedido foi preservado para consulta, sem criar outra publicação.') from None
        if not 200 <= reply.status_code < 300:
            raise RuntimeError('O X recusou a operação (HTTP %s). Confira o acesso à API, as permissões e os limites da conta; o vídeo permanece na origem.' % reply.status_code)
        return reply

    @staticmethod
    def data(reply):
        try:
            result = reply.json()
        except ValueError:
            raise RuntimeError('Resposta incompleta do X. Consulte o mesmo pedido novamente.') from None
        if result.get('errors') or not isinstance(result.get('data'), dict):
            raise RuntimeError('O X não confirmou a operação. Consulte o histórico antes de outro envio.')
        return result['data']

    def status(self, job_id):
        vault = self.journal(job_id)
        record = vault.read()
        if not record:
            return self.result('failed', detail='Pedido X sem registro local; nenhum reenvio foi feito.')
        if record['account_id'] != self.account_id:
            raise RuntimeError('Reconecte a conta X original deste pedido.')
        stage = record['stage']
        if stage == 'complete':
            return self.result('completed', True, video_id=record['post_id'])
        if stage == 'failed':
            return self.result('failed', detail=record['error'])
        if stage in ('initializing', 'posting'):
            return self.fail(vault, record, 'A resposta do X foi perdida. Confira sua conta antes de outro envio; não será criada uma publicação duplicada automaticamente.')
        token = self.connections.access('twitter', self.account_id)
        if stage in ('prepared', 'uploading'):
            source = Path(record['source'])
            if not source.is_file() or digest(source) != record['fingerprint']:
                raise RuntimeError('O vídeo foi removido ou alterado. Restaure o original para continuar.')
            size = source.stat().st_size
            if not size:
                raise ValueError('O vídeo está vazio.')
            if stage == 'prepared':
                record['stage'] = 'initializing'
                vault.write(record)
                data = self.data(self.request('POST', '/media/upload/initialize', token,
                                             json={'media_type': 'video/mp4', 'total_bytes': size, 'media_category': 'tweet_video'}))
                if not re.fullmatch(r'[0-9]{1,19}', str(data.get('id', ''))):
                    return self.fail(vault, record, 'Identificador de mídia inesperado do X.')
                record.update(stage='uploading', media_id=str(data['id']), media_key=data.get('media_key'),
                              expires=time.time() + int(data.get('expires_after_secs', 86400)))
                vault.write(record)
            if time.time() >= record['expires']:
                return self.fail(vault, record, 'O upload X expirou. O original foi preservado; revise o pedido.')
            if record['offset'] < size:
                with source.open('rb') as stream:
                    stream.seek(record['offset'])
                    chunk = stream.read(CHUNK)
                # Repeating an interrupted segment uses the same media ID and segment index.
                self.request('POST', '/media/upload/' + record['media_id'] + '/append', token,
                             data={'segment_index': str(record['segment'])}, files={'media': ('chunk.mp4', chunk, 'video/mp4')})
                record.update(offset=record['offset'] + len(chunk), segment=record['segment'] + 1)
                vault.write(record)
                if record['offset'] < size:
                    return self.result('processing', detail=f"X: enviando vídeo ({record['offset'] * 100 // size}%)")
            record['stage'] = 'finalizing'
            vault.write(record)
            data = self.data(self.request('POST', '/media/upload/' + record['media_id'] + '/finalize', token))
            info = data.get('processing_info')
            record.update(stage='processing' if info else 'ready', next_check=time.time() + (info or {}).get('check_after_secs', 0))
            if info and info.get('state') == 'failed':
                return self.fail(vault, record, 'O X recusou o processamento do vídeo.')
            vault.write(record)
        if record['stage'] in ('processing', 'finalizing'):
            if time.time() >= record['expires']:
                return self.fail(vault, record, 'A mídia X expirou antes da publicação. Original preservado.')
            if time.time() < record.get('next_check', 0):
                return self.result('processing', detail='X processando o vídeo')
            data = self.data(self.request('GET', '/media/upload', token,
                                         params={'command': 'STATUS', 'media_id': record['media_id']}))
            info = data.get('processing_info', {})
            if info.get('state') == 'failed':
                return self.fail(vault, record, 'O X recusou o processamento do vídeo.')
            if info.get('state') != 'succeeded':
                record['next_check'] = time.time() + max(1, info.get('check_after_secs', 10))
                vault.write(record)
                return self.result('processing', detail='Aguardando confirmação de processamento do X')
            record['stage'] = 'ready'
            vault.write(record)
        if record['stage'] == 'ready':
            if time.time() >= record['expires']:
                return self.fail(vault, record, 'A mídia X expirou antes da publicação. Original preservado.')
            record['stage'] = 'posting'
            vault.write(record)
            data = self.data(self.request('POST', '/tweets', token,
                                         json={'text': record['caption'], 'media': {'media_ids': [record['media_id']]}}))
            if not re.fullmatch(r'[0-9]{1,19}', str(data.get('id', ''))):
                return self.fail(vault, record, 'O X não retornou o identificador da publicação. Confira sua conta.')
            record.update(stage='verifying', post_id=str(data['id']))
            vault.write(record)
        data = self.data(self.request('GET', '/tweets/' + record['post_id'], token,
                                     params={'tweet.fields': 'author_id,attachments'}))
        if str(data.get('author_id')) != self.account_id or str(data.get('id')) != record['post_id']:
            return self.fail(vault, record, 'O X não confirmou a publicação na conta selecionada.')
        media_keys = data.get('attachments', {}).get('media_keys', [])
        if not media_keys or (record.get('media_key') and record['media_key'] not in media_keys):
            return self.fail(vault, record, 'O X não confirmou o vídeo anexado à publicação. Original preservado.')
        record['stage'] = 'complete'
        vault.write(record)
        return self.result('completed', True, video_id=record['post_id'])
