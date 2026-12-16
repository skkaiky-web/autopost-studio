"""Direct YouTube resumable uploads with a durable, encrypted journal."""
import json
from pathlib import Path
import re
from urllib.parse import urlsplit
import requests
from core import digest
from vault import Vault


class DirectProvider:
    def __init__(self, folder, connections, account_id, session=None):
        self.folder, self.connections, self.account_id = Path(folder), connections, account_id
        self.http = session or requests.Session()

    def journal(self, job_id):
        if not re.fullmatch(r'[a-f0-9-]{36}', job_id):
            raise ValueError('Identificador de pedido inválido')
        return Vault(self.folder / 'uploads' / (job_id + '.bin'))

    def submit(self, job):
        if json.loads(job['platforms']) != ['youtube']:
            raise RuntimeError('Esta versão da integração direta publica somente no YouTube.')
        vault = self.journal(job['id'])
        if vault.read():
            raise RuntimeError('Pedido já registrado. Consulte o histórico.')
        options = json.loads(job['extras'])
        if options.get('privacy') not in ('public', 'unlisted', 'private') or not isinstance(options.get('made_for_kids'), bool):
            raise ValueError('Defina a visibilidade e o público do vídeo.')
        vault.write({'stage': 'prepared', 'account_id': self.account_id, 'source': job['source'],
                     'fingerprint': job['fingerprint'], 'caption': job['caption'], 'options': options})
        return {'status': 'processing'}

    def request(self, method, url, token, **kw):
        headers = kw.pop('headers', {})
        headers['Authorization'] = 'Bearer ' + token
        try:
            return self.http.request(method, url, headers=headers, timeout=(10, 120), allow_redirects=False, **kw)
        except requests.RequestException:
            raise RuntimeError('Conexão interrompida. Inicie novamente para consultar o mesmo upload.') from None

    @staticmethod
    def result(state, success=False, detail='', video_id=None):
        return {'status': state, 'results': [{'platform': 'youtube', 'success': success,
                 'detail': detail, 'video_id': video_id}]}

    def status(self, job_id):
        vault = self.journal(job_id)
        record = vault.read()
        if not record:
            return self.result('failed', detail='Pedido sem registro local. Nenhum reenvio automático foi realizado.')
        if record['account_id'] != self.account_id:
            raise RuntimeError('Selecione o canal original do pedido.')
        if record['stage'] == 'initializing':
            return self.result('failed', detail='Resposta de início perdida. Revise o YouTube Studio; não será criado outro upload automaticamente.')
        if record['stage'] == 'failed':
            return self.result('failed', detail=record['error'])
        if record['stage'] == 'complete':
            return self.result('completed', True, video_id=record['video_id'])
        token = self.connections.access('youtube', self.account_id)
        if record['stage'] in ('prepared', 'uploading'):
            source = Path(record['source'])
            if not source.is_file() or digest(source) != record['fingerprint']:
                raise RuntimeError('O vídeo original foi removido ou alterado. Restaure-o para continuar o pedido.')
            size = source.stat().st_size
            if not size:
                raise ValueError('Vídeo vazio.')
            if record['stage'] == 'prepared':
                options = record['options']
                title = str(options.get('youtube_title', source.stem)).replace('<', '').replace('>', '')[:100] or 'Vídeo'
                description = record['caption'].replace('<', '').replace('>', '')
                if len(description.encode('utf-8')) > 5000:
                    raise ValueError('A legenda excede o limite de 5000 bytes do YouTube.')
                body = {'snippet': {'title': title, 'description': description, 'categoryId': '22'},
                        'status': {'privacyStatus': options['privacy'], 'selfDeclaredMadeForKids': options['made_for_kids'],
                                   'containsSyntheticMedia': options.get('synthetic', False)}}
                record['stage'] = 'initializing'
                vault.write(record)
                reply = self.request('POST', 'https://www.googleapis.com/upload/youtube/v3/videos', token,
                                     params={'uploadType': 'resumable', 'part': 'snippet,status'}, json=body,
                                     headers={'X-Upload-Content-Length': str(size), 'X-Upload-Content-Type': 'application/octet-stream'})
                if reply.status_code not in (200, 201):
                    return self.fail(vault, record, 'O YouTube recusou o início do upload (HTTP %s). Revise permissões e quota.' % reply.status_code)
                location = reply.headers.get('Location', '')
                parsed = urlsplit(location)
                if parsed.scheme != 'https' or parsed.hostname != 'www.googleapis.com' or parsed.username or parsed.password or parsed.port not in (None, 443):
                    return self.fail(vault, record, 'O YouTube retornou um endereço de upload inesperado.')
                record.update(stage='uploading', upload_url=location)
                vault.write(record)
            # Query server offset every time, including after a timeout or application restart.
            reply = self.request('PUT', record['upload_url'], token, data=b'',
                                 headers={'Content-Length': '0', 'Content-Range': 'bytes */%d' % size})
            if reply.status_code == 308:
                match = re.fullmatch(r'bytes=0-(\d+)', reply.headers.get('Range', ''))
                if reply.headers.get('Range') and not match:
                    raise RuntimeError('O YouTube retornou uma posição de upload inválida.')
                offset = int(match.group(1)) + 1 if match else 0
                if not 0 <= offset < size:
                    raise RuntimeError('A posição de upload excede o tamanho do vídeo.')
                with source.open('rb') as file:
                    file.seek(offset)
                    chunk = file.read(32 * 1024 * 1024)
                reply = self.request('PUT', record['upload_url'], token, data=chunk,
                                     headers={'Content-Type': 'application/octet-stream', 'Content-Length': str(len(chunk)),
                                              'Content-Range': 'bytes %d-%d/%d' % (offset, offset+len(chunk)-1, size)})
                if reply.status_code == 308:
                    return self.result('processing', detail='Upload em andamento')
            if reply.status_code in (200, 201) and reply.json().get('id'):
                record.update(stage='processing', video_id=reply.json()['id'])
                record.pop('upload_url', None)
                vault.write(record)
            elif reply.status_code in (404, 410):
                return self.fail(vault, record, 'Sessão de upload expirada. Revise o YouTube Studio antes de um novo envio.')
            else:
                raise RuntimeError('Upload ainda não confirmado (HTTP %s). O mesmo pedido será consultado na próxima execução.' % reply.status_code)
        reply = self.request('GET', 'https://www.googleapis.com/youtube/v3/videos', token,
                             params={'part': 'status,processingDetails', 'id': record['video_id']})
        if reply.status_code != 200:
            raise RuntimeError('Não foi possível confirmar o processamento do vídeo no YouTube.')
        items = reply.json().get('items', [])
        if not items:
            return self.result('processing', detail='Aguardando vídeo aparecer no canal')
        status = items[0].get('status', {})
        processing = items[0].get('processingDetails', {}).get('processingStatus')
        if status.get('uploadStatus') in ('failed', 'rejected', 'deleted') or processing in ('failed', 'terminated'):
            return self.fail(vault, record, 'O YouTube recusou ou removeu o vídeo. Consulte o YouTube Studio.')
        if status.get('uploadStatus') == 'processed':
            if status.get('privacyStatus') != record['options']['privacy']:
                return self.fail(vault, record, 'A visibilidade não corresponde à escolhida. Projetos sem auditoria podem ter uploads restritos a privado. Original preservado.')
            record['stage'] = 'complete'
            vault.write(record)
            return self.result('completed', True, video_id=record['video_id'])
        return self.result('processing', detail='YouTube processando o vídeo', video_id=record['video_id'])

    def fail(self, vault, record, message):
        record.update(stage='failed', error=message)
        vault.write(record)
        return self.result('failed', detail=message)
