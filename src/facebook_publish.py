"""Facebook Page Reels: durable upload and explicit publication confirmation."""
import json
from pathlib import Path
import re
import time
import requests
from core import digest
from vault import Vault

API = 'https://graph.facebook.com/v26.0'
UPLOAD = 'https://rupload.facebook.com/video-upload/v26.0/'
MAX_BYTES = 95 * 1024 * 1024


class FacebookProvider:
    def __init__(self, folder, connections, account_id, session=None):
        if not re.fullmatch(r'[0-9]{1,30}', account_id):
            raise ValueError('Página Facebook inválida.')
        self.folder, self.connections, self.account_id = Path(folder), connections, account_id
        self.http = session or requests.Session()

    def journal(self, job_id):
        if not re.fullmatch(r'[a-f0-9-]{36}', job_id):
            raise ValueError('Identificador de pedido inválido.')
        return Vault(self.folder / 'facebook-uploads' / (job_id + '.bin'))

    @staticmethod
    def result(status, success=False, detail='', video_id=None):
        return {'status': status, 'results': [{'platform': 'facebook', 'success': success,
                'detail': detail, 'video_id': video_id}]}

    def submit(self, job):
        if json.loads(job['platforms']) != ['facebook']:
            raise ValueError('Pedido para outra plataforma.')
        source = Path(job['source'])
        if source.suffix.lower() != '.mp4' or not 0 < source.stat().st_size <= MAX_BYTES:
            raise ValueError('Para Facebook Reels nesta edição, use MP4 de até 95 MiB.')
        if json.loads(job.get('extras', '{}')).get('synthetic') is True:
            raise ValueError('A marcação de conteúdo sintético no Facebook ainda não é suportada nesta edição. Publique esse vídeo manualmente com a divulgação necessária.')
        caption = job['caption'].strip()
        if not caption or len(caption) > 2200:
            raise ValueError('Use uma legenda entre 1 e 2200 caracteres.')
        vault = self.journal(job['id'])
        if vault.read():
            raise RuntimeError('Pedido Facebook já registrado. Consulte o mesmo envio.')
        vault.write({'stage': 'prepared', 'account_id': self.account_id, 'source': str(source),
                     'fingerprint': job['fingerprint'], 'size': source.stat().st_size, 'caption': caption})
        return self.result('processing', detail='Facebook: preparando Reel')

    def request(self, method, path, token, **kwargs):
        try:
            reply = self.http.request(method, API + path, headers={'Authorization': 'Bearer ' + token},
                                      timeout=(10, 60), allow_redirects=False, **kwargs)
        except requests.RequestException:
            raise RuntimeError('Conexão com o Facebook interrompida. Retome o mesmo pedido para consultar o resultado, sem duplicar o vídeo.') from None
        return self.decode(reply)

    @staticmethod
    def decode(reply):
        if not 200 <= reply.status_code < 300:
            raise RuntimeError(f'O Facebook recusou a operação (HTTP {reply.status_code}). Original preservado; confira a conexão e o formato do Reel.')
        try:
            data = reply.json()
        except ValueError:
            raise RuntimeError('Resposta incompleta do Facebook. Retome o mesmo pedido.') from None
        if not isinstance(data, dict) or data.get('error'):
            raise RuntimeError('O Facebook não confirmou a operação. Original preservado.')
        return data

    def terminal(self, vault, record, success=False, detail=''):
        record.update(stage='complete' if success else 'failed', error=detail)
        vault.write(record)
        return self.result('completed' if success else 'failed', success, detail, record.get('video_id'))

    def upload(self, vault, record, token, offset=0):
        source = Path(record['source'])
        if not source.is_file() or source.stat().st_size != record['size'] or digest(source) != record['fingerprint']:
            raise RuntimeError('O vídeo original foi alterado ou removido. Restaure-o para retomar o envio.')
        if type(offset) is not int or not 0 <= offset < record['size']:
            raise RuntimeError('O Facebook retornou uma posição de envio inválida.')
        record.update(stage='uploading', upload_attempts=record.get('upload_attempts', 0) + 1)
        vault.write(record)
        try:
            with source.open('rb') as stream:
                stream.seek(offset)
                response = self.http.request('POST', UPLOAD + record['video_id'], data=stream,
                    headers={'Authorization': 'OAuth ' + token, 'offset': str(offset), 'file_size': str(record['size']),
                             'Content-Type': 'application/octet-stream', 'Content-Length': str(record['size'] - offset)},
                    timeout=(10, 300), allow_redirects=False)
            if self.decode(response).get('success') is not True:
                raise RuntimeError('O Facebook ainda não confirmou o carregamento.')
        except requests.RequestException:
            raise RuntimeError('Envio interrompido. Retome o mesmo pedido; o AutoPost consultará quanto o Facebook recebeu.') from None
        record.update(stage='uploaded', next_check=0)
        vault.write(record)
        return self.result('processing', detail='Facebook: vídeo enviado; aguardando processamento')

    def published(self, record, token):
        # The exact ID must appear among this Page's published Reels. An upload
        # receipt or a ready-to-publish processing status is not publication.
        after, seen = None, set()
        for _ in range(5):
            params = {'fields': 'id', 'limit': 100, 'since': int(record['started']) - 60}
            if after:
                params['after'] = after
            response = self.request('GET', '/' + self.account_id + '/video_reels', token, params=params)
            if not isinstance(response.get('data'), list):
                raise RuntimeError('Não foi possível conferir os Reels publicados na Página.')
            if any(str(row.get('id', '')) == record['video_id'] for row in response['data'] if isinstance(row, dict)):
                return True
            if not response.get('paging', {}).get('next'):
                return False
            after = response.get('paging', {}).get('cursors', {}).get('after')
            if not isinstance(after, str) or not after or len(after) > 2048 or after in seen:
                raise RuntimeError('Resposta de paginação inválida do Facebook.')
            seen.add(after)
        return False

    def status(self, job_id):
        vault = self.journal(job_id)
        record = vault.read()
        if not record:
            return self.result('failed', detail='Pedido Facebook sem registro local. Nenhum reenvio foi feito.')
        if record['account_id'] != self.account_id:
            raise RuntimeError('Reconecte a Página Facebook original deste pedido.')
        stage = record['stage']
        if stage in ('complete', 'failed'):
            return self.result('completed' if stage == 'complete' else 'failed', stage == 'complete', record.get('error', ''), record.get('video_id'))
        if stage == 'creating':
            return self.terminal(vault, record, detail='A resposta de criação do Reel foi perdida. Original preservado; nenhum novo envio foi iniciado.')
        if time.time() < record.get('next_check', 0):
            return self.result('processing', detail='Facebook: aguardando confirmação')
        token = self.connections.access('facebook', self.account_id)
        if stage == 'prepared':
            source = Path(record['source'])
            if not source.is_file() or digest(source) != record['fingerprint']:
                raise RuntimeError('O vídeo original foi removido ou alterado.')
            record.update(stage='creating', started=time.time(), checks=0)
            vault.write(record)
            data = self.request('POST', '/' + self.account_id + '/video_reels', token, json={'upload_phase': 'start'})
            video_id = str(data.get('video_id', ''))
            if not re.fullmatch(r'[0-9]{1,30}', video_id) or data.get('upload_url') != UPLOAD + video_id:
                return self.terminal(vault, record, detail='Endereço de envio inesperado. Original preservado.')
            record.update(stage='created', video_id=video_id)
            vault.write(record)
            return self.result('processing', detail='Facebook: iniciando envio do Reel')
        if stage == 'created':
            return self.upload(vault, record, token)
        if stage in ('posting', 'verifying') and self.published(record, token):
            return self.terminal(vault, record, True, 'Facebook confirmou o Reel publicado na Página.')
        data = self.request('GET', '/' + record['video_id'], token, params={'fields': 'id,status'})
        if str(data.get('id', '')) != record['video_id'] or not isinstance(data.get('status'), dict):
            return self.terminal(vault, record, detail='O Facebook não confirmou a identidade do vídeo. Original preservado.')
        status = data['status']
        phases = [status.get(k, {}) for k in ('uploading_phase', 'processing_phase', 'publishing_phase')]
        if status.get('video_status') == 'error' or any(p.get('error') or p.get('status') in ('error', 'failed') for p in phases):
            return self.terminal(vault, record, detail='O Facebook recusou o processamento do Reel. Confira formato, duração e permissões. Original preservado.')
        uploaded = status.get('uploading_phase', {}).get('status') == 'complete'
        if stage == 'uploading' and not uploaded:
            upload_phase = status.get('uploading_phase', {})
            # Live Graph responses use bytes_transferred; older examples omit an r.
            offset = upload_phase.get('bytes_transferred', upload_phase.get('bytes_transfered'))
            if type(offset) is int and 0 <= offset < record['size'] and record.get('upload_attempts', 0) < 3:
                return self.upload(vault, record, token, offset)
        if uploaded and stage in ('uploading', 'uploaded'):
            record.update(stage='posting', checks=0)
            vault.write(record)  # Never repeat finish after an ambiguous response.
            result = self.request('POST', '/' + self.account_id + '/video_reels', token,
                json={'upload_phase': 'finish', 'video_id': record['video_id'], 'video_state': 'PUBLISHED', 'description': record['caption']})
            if result.get('success') is not True:
                raise RuntimeError('Publicação sem confirmação. Retome o mesmo pedido para verificar.')
            record.update(stage='verifying', next_check=time.time() + 30)
            vault.write(record)
            return self.result('processing', detail='Facebook: verificando publicação na Página')
        record.update(checks=record.get('checks', 0) + 1, next_check=time.time() + 30)
        vault.write(record)
        if record['checks'] >= 20:
            return self.terminal(vault, record, detail='O Facebook não confirmou a publicação. Confira a Página antes de tentar outro envio. Original preservado.')
        return self.result('processing', detail='Facebook: aguardando processamento e confirmação')
