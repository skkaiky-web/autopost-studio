"""Direct Post with per-video consent, durable chunk upload and confirmed status."""
import json
from pathlib import Path
import re
from urllib.parse import urlsplit
import requests
from core import digest, duration
from vault import Vault

API = 'https://open.tiktokapis.com/v2'
MAX_BYTES = 500 * 1024 * 1024
CHUNK = 10 * 1024 * 1024
WHOLE_UPLOAD_LIMIT = 64_000_000
UPLOAD_HOSTS = frozenset({'open-upload.tiktokapis.com', 'upload.us.tiktokapis.com',
                          'open-upload-sg.tiktokapis.com'})
PRIVACY = {'PUBLIC_TO_EVERYONE':'Todos', 'MUTUAL_FOLLOW_FRIENDS':'Amigos', 'FOLLOWER_OF_CREATOR':'Seguidores', 'SELF_ONLY':'Somente eu'}

ERRORS = {
    'access_token_invalid':'Reconecte sua conta TikTok.',
    'scope_not_authorized':'Autorize a publicação no login TikTok.',
    'unaudited_client_can_only_post_to_private_accounts':'O TikTok ainda não aprovou o aplicativo. Testes exigem uma conta privada e a opção Somente eu. O AutoPost não altera a privacidade da sua conta.',
    'spam_risk_too_many_posts':'O limite diário de publicações TikTok foi atingido. Tente mais tarde.',
    'spam_risk_user_banned_from_posting':'O TikTok restringiu publicações desta conta. Confira os avisos no próprio TikTok.',
    'reached_active_user_cap':'O limite de usuários de teste do aplicativo TikTok foi atingido.',
    'privacy_level_option_mismatch':'As opções de privacidade mudaram. Revise o vídeo novamente.',
    'invalid_param':'O TikTok rejeitou um parâmetro do envio. Confira as opções e informe o código abaixo ao suporte.',
    'invalid_params':'O TikTok rejeitou um parâmetro do envio. Revise o vídeo novamente; não é necessário reconectar a conta.',
    'rate_limit_exceeded':'O TikTok recebeu muitas solicitações. Aguarde antes de tentar novamente.',
    'internal_error':'O TikTok apresentou uma falha temporária. A confirmação do pedido precisa ser consultada.',
    'url_ownership_unverified':'O TikTok não reconheceu o domínio de origem do vídeo.',
}

PARAMETER_FIELDS = ('total_chunk_count', 'chunk_size', 'video_size', 'privacy_level',
                    'disable_comment', 'disable_duet', 'disable_stitch', 'brand_content_toggle',
                    'brand_organic_toggle', 'is_aigc', 'title', 'source')


def upload_plan(size):
    if type(size) is not int or not 0 < size <= MAX_BYTES:
        raise ValueError('Nesta edição, selecione um MP4 de até 500 MiB para o TikTok.')
    # Whole uploads declare the exact byte size. Larger files retain sequential
    # chunks with trailing bytes merged into the final chunk, as TikTok documents.
    chunk = size if size <= WHOLE_UPLOAD_LIMIT else CHUNK
    return chunk, size // chunk


def parameter_fields(message):
    """Extract only known field names; never persist arbitrary provider text."""
    if not isinstance(message, str): return []
    normalized = message[:4096].lower()
    return [field for field in PARAMETER_FIELDS if re.search(
        r'(?<![a-z0-9_])' + field.replace('_', r'[\s_-]+') + r'(?![a-z0-9_])', normalized)]


class TikTokAPIError(RuntimeError):
    def __init__(self, status, code, log_id='', has_publish_id=False, message=''):
        self.code = code if isinstance(code,str) and re.fullmatch(r'[a-z][a-z0-9_]{0,95}',code) else 'unknown_error'
        self.http_status = status
        self.log_id = log_id if isinstance(log_id,str) and re.fullmatch(r'[A-Za-z0-9_-]{1,100}',log_id) else ''
        self.fields = parameter_fields(message) if self.code in ('invalid_param','invalid_params') else []
        self.retry_review = status in (200,400,401,403,422,429) and self.code in ERRORS and self.code != 'internal_error' and not has_publish_id
        detail = ERRORS.get(self.code,'O TikTok recusou ou não confirmou a operação.')
        if self.fields: detail += ' Campos indicados: ' + ', '.join(self.fields) + '.'
        super().__init__(detail + f' Código: {self.code} (HTTP {status}). O vídeo original foi preservado.')

    def diagnostic(self):
        # Never store a free-form provider message, request payload or token.
        result = {'code':self.code,'http_status':self.http_status,'log_id':self.log_id}
        if self.fields: result['fields'] = self.fields
        return result


def validate_options(options, creator, seconds):
    if not isinstance(options,dict) or options.get('consent') is not True:
        raise ValueError('Revise e autorize o envio deste vídeo ao TikTok.')
    if options.get('privacy_level') not in creator.get('privacy_level_options',[]):
        raise ValueError('Escolha uma privacidade disponível para esta conta TikTok.')
    title = options.get('title')
    if not isinstance(title,str) or len(title.encode('utf-16-le')) // 2 > 2200:
        raise ValueError('A legenda TikTok deve ter no máximo 2200 caracteres UTF-16.')
    for field in ('disable_comment','disable_duet','disable_stitch','brand_content_toggle','brand_organic_toggle','is_aigc'):
        if not isinstance(options.get(field),bool): raise ValueError('Opções TikTok incompletas.')
    for field in ('comment','duet','stitch'):
        if creator.get(field + '_disabled') is not False and not options['disable_' + field]:
            raise ValueError('A conta TikTok não permite esta interação: ' + field)
    if options['brand_content_toggle'] and options['privacy_level'] == 'SELF_ONLY':
        raise ValueError('Parceria paga não pode ter visibilidade Somente eu.')
    if not isinstance(seconds,(int,float)) or not 0 < seconds <= creator.get('max_video_post_duration_sec',0):
        raise ValueError('A duração excede o limite atual desta conta TikTok ou não pôde ser verificada.')
    return {k:options[k] for k in ('title','privacy_level','disable_comment','disable_duet','disable_stitch',
                                  'brand_content_toggle','brand_organic_toggle','is_aigc')}


def upload_url(value):
    message = 'O TikTok retornou um destino de upload não reconhecido. Nenhum vídeo foi enviado.'
    # Exact official hosts: documentation plus the regional SG host returned by
    # the authenticated init endpoint. Preserve its signed URL, including query.
    if not isinstance(value, str) or any(ord(c) <= 32 or ord(c) == 127 for c in value):
        raise RuntimeError(message)
    try:
        url = urlsplit(value)
    except ValueError:
        raise RuntimeError(message) from None
    if (url.scheme != 'https' or url.netloc not in UPLOAD_HOSTS
            or url.path not in ('/upload', '/upload/', '/video', '/video/')
            or not url.query or url.fragment):
        raise RuntimeError(message)
    return value


def prepare_tiktok_review(folder, parent_job_id):
    """Recover only this platform's untransferred child; retain all other receipts."""
    if not re.fullmatch(r'[a-f0-9-]{36}', parent_job_id):
        raise ValueError('Pedido inválido.')
    parent = Vault(Path(folder) / 'multi-uploads' / (parent_job_id + '.bin')).read()
    entry = parent.get('entries',{}).get('tiktok')
    if not entry or entry.get('result',{}).get('status') in ('completed','failed'):
        raise RuntimeError('Este pedido não tem um envio TikTok pendente de revisão.')
    TikTokProvider(folder,None,entry['account_id']).prepare_review_before_upload(entry['job']['id'])


class TikTokProvider:
    def __init__(self, folder, connections, account_id, session=None, review=None):
        self.folder, self.connections, self.account_id = Path(folder), connections, account_id
        self.http, self.review = session or requests.Session(), review

    def journal(self, job_id):
        if not re.fullmatch(r'[a-f0-9-]{36}',job_id): raise ValueError('Pedido TikTok inválido.')
        return Vault(self.folder / 'tiktok-uploads' / (job_id + '.bin'))

    @staticmethod
    def result(status='processing', success=False, detail='', video_id=None):
        return {'status':status,'results':[{'platform':'tiktok','success':success,'detail':detail,'video_id':video_id}]}

    def request(self, path, body, token=None):
        if token is None:
            token = self.connections.access('tiktok',self.account_id)
        try:
            reply = self.http.request('POST',API + path, headers={'Authorization':'Bearer ' + token,
                                      'Content-Type':'application/json; charset=UTF-8'}, json=body,
                                      timeout=(10,60), allow_redirects=False)
            data = reply.json()
        except (requests.RequestException,ValueError):
            raise RuntimeError('Não foi possível confirmar a resposta do TikTok. Retome o mesmo pedido; o original foi preservado.') from None
        error = data.get('error',{}) if isinstance(data,dict) else {}
        code = error.get('code') if isinstance(error,dict) else None
        if reply.status_code != 200 or code != 'ok' or not isinstance(data.get('data'),dict):
            payload = data.get('data',{}) if isinstance(data,dict) else {}
            raise TikTokAPIError(reply.status_code, code,
                error.get('log_id',error.get('logid','')) if isinstance(error,dict) else '',
                isinstance(payload,dict) and bool(payload.get('publish_id')),
                error.get('message','') if isinstance(error,dict) else '')
        return data['data']

    def creator_info(self):
        data = self.request('/post/publish/creator_info/query/',{})
        if (not isinstance(data.get('creator_nickname'),str) or not isinstance(data.get('privacy_level_options'),list)
                or not data['privacy_level_options'] or any(v not in PRIVACY for v in data['privacy_level_options'])
                or not isinstance(data.get('max_video_post_duration_sec'),int) or data['max_video_post_duration_sec'] <= 0):
            raise RuntimeError('O TikTok não disponibilizou opções válidas para publicar agora.')
        data['public_posting_allowed'] = self.connections.public_posting_allowed()
        return data

    def prepare_review_before_upload(self, job_id):
        """Explicit local recovery only; never invoked by the automatic status loop."""
        vault = self.journal(job_id)
        record = vault.read()
        if (record.get('account_id') != self.account_id or record.get('stage') != 'initializing'
                or record.get('publish_id') or record.get('upload_url') or record.get('offset') != 0
                or record.get('pending_end') is not None):
            raise RuntimeError('Só é possível revisar pedidos TikTok cuja transferência ainda não começou.')
        source = Path(record['source'])
        if not source.is_file() or digest(source) != record['fingerprint']:
            raise RuntimeError('O vídeo original mudou ou não está disponível. O pedido foi preservado.')
        # This provider exclusively uses FILE_UPLOAD: initialization alone cannot publish
        # without a subsequent PUT, which is only possible after persisting publish_id.
        backup = Vault(self.folder / 'tiktok-recovery' / (job_id + '.bin'))
        if backup.path.exists():
            import uuid
            backup = Vault(self.folder / 'tiktok-recovery' / (job_id + '-' + uuid.uuid4().hex + '.bin'))
        backup.write(record)
        record.update(stage='prepared',recovery='explicit_review_before_upload')
        vault.write(record)

    def submit(self, job):
        if json.loads(job['platforms']) != ['tiktok']: raise ValueError('Pedido para outra plataforma.')
        source = Path(job['source'])
        if source.suffix.lower() != '.mp4' or not 0 < source.stat().st_size <= MAX_BYTES:
            raise ValueError('Nesta edição, selecione um MP4 de até 500 MiB para o TikTok.')
        vault = self.journal(job['id'])
        if vault.read(): raise RuntimeError('Pedido TikTok já registrado. Consulte o mesmo envio.')
        vault.write({'stage':'prepared','account_id':self.account_id,'source':str(source),'fingerprint':job['fingerprint'],
                     'caption':job['caption'],'size':source.stat().st_size})
        return self.result(detail='TikTok: aguardando revisão do vídeo')

    def status(self, job_id):
        vault = self.journal(job_id)
        record = vault.read()
        if not record: return self.result('failed',detail='Pedido TikTok sem registro local. Nenhum reenvio foi feito.')
        if record['account_id'] != self.account_id: raise RuntimeError('Reconecte a conta TikTok original.')
        if record['stage'] == 'complete': return self.result('completed',True,video_id=record['publish_id'])
        if record['stage'] == 'failed': return self.result('failed',detail=record['error'])
        if record['stage'] == 'destination_blocked':
            # Revalidate a retained initialization after an app update. Never
            # create a second remote post or send bytes to an unrecognized host.
            upload_url(record.get('upload_url'))
            record['stage'] = 'uploading'
            vault.write(record)
        if record['stage'] == 'initializing':
            raise RuntimeError('O TikTok não confirmou a abertura do envio. No Histórico, selecione este pedido e clique em Revisar envio TikTok. Nenhum reenvio automático foi feito.')
        if record['stage'] == 'prepared':
            source = Path(record['source'])
            if not source.is_file() or digest(source) != record['fingerprint']: raise RuntimeError('Vídeo alterado. Original esperado preservado no histórico.')
            seconds, creator = duration(source), self.creator_info()
            if not self.review: raise RuntimeError('A publicação TikTok exige revisão de cada vídeo no AutoPost.')
            chosen = self.review(record, creator, seconds)
            if chosen is None: raise RuntimeError('Envio TikTok cancelado antes de transferir o vídeo.')
            options = validate_options(chosen,creator,seconds)
            validate_options(chosen,self.creator_info(),seconds)  # Permissions may change while the review is open.
            chunk, count = upload_plan(record['size'])
            # A broker refusal/cancel is not an uncertain TikTok initialization.
            token = self.connections.access('tiktok',self.account_id)
            record.update(stage='initializing',post_info=options,chunk_size=chunk,chunk_count=count,offset=0)
            vault.write(record)
            try:
                data = self.request('/post/publish/video/init/',{'post_info':options,'source_info':{
                    'source':'FILE_UPLOAD','video_size':record['size'],'chunk_size':chunk,'total_chunk_count':count}}, token=token)
            except TikTokAPIError as exc:
                record['last_error'] = exc.diagnostic()
                if exc.retry_review: record['stage'] = 'prepared'
                vault.write(record)
                raise
            pid = data.get('publish_id')
            if not isinstance(pid,str) or not re.fullmatch(r'[A-Za-z0-9_.~:-]{1,64}',pid):
                raise RuntimeError('O TikTok não confirmou o identificador do envio.')
            # Retain the receipt encrypted before validating the destination, so
            # an unsupported regional URL does not lose the remote post identity.
            target = data.get('upload_url')
            record.update(stage='destination_blocked', publish_id=pid,
                          upload_url=target if isinstance(target, str) else '')
            vault.write(record)
            upload_url(record['upload_url'])
            record['stage'] = 'uploading'
            vault.write(record)
            return self.result(detail='TikTok: envio autorizado; preparando transferência')
        data = self.request('/post/publish/status/fetch/',{'publish_id':record['publish_id']})
        status = data.get('status')
        if status == 'PUBLISH_COMPLETE':
            record.update(stage='complete'); vault.write(record)
            return self.result('completed',True,'TikTok confirmou a publicação. A exibição no perfil pode levar alguns minutos.',record['publish_id'])
        if status == 'FAILED':
            record.update(stage='failed',error='O TikTok não publicou este vídeo. Confira formato, duração e limites da conta. Original preservado.')
            vault.write(record)
            return self.result('failed',detail=record['error'])
        if status != 'PROCESSING_UPLOAD' or record['stage'] != 'uploading':
            return self.result(detail='TikTok: processando vídeo; aguardando confirmação de publicação')
        offset = data.get('uploaded_bytes')
        if not isinstance(offset,int) or isinstance(offset,bool) or not 0 <= offset <= record['size']:
            raise RuntimeError('O TikTok não confirmou quantos bytes recebeu. Nenhum trecho foi reenviado.')
        allowed = {record['offset'], record.get('pending_end',record['offset'])}
        if offset not in allowed: raise RuntimeError('Progresso TikTok inesperado. Consulte o mesmo pedido antes de continuar.')
        record['offset'] = offset
        if offset == record['size']:
            record['stage'] = 'processing'; vault.write(record)
            return self.result(detail='TikTok: upload concluído; aguardando publicação')
        source = Path(record['source'])
        if not source.is_file() or digest(source) != record['fingerprint']: raise RuntimeError('Vídeo alterado durante o envio. Restaure o original.')
        end = min(offset + record['chunk_size'],record['size'])
        if record['size'] - end < record['chunk_size']: end = record['size']
        record['pending_end'] = end; vault.write(record)
        with source.open('rb') as stream:
            stream.seek(offset); chunk = stream.read(end-offset)
        try:
            response = self.http.request('PUT',upload_url(record['upload_url']), data=chunk,
                headers={'Content-Type':'video/mp4','Content-Length':str(len(chunk)), 'Content-Range':f'bytes {offset}-{end-1}/{record["size"]}'},
                timeout=(10,180),allow_redirects=False)
        except requests.RequestException:
            raise RuntimeError('Transferência TikTok interrompida. Retome o mesmo pedido para consultar os bytes recebidos.') from None
        if response.status_code not in (201,206):
            raise RuntimeError('O TikTok não confirmou este bloco do vídeo. Retome o mesmo pedido; o original foi preservado.')
        record.update(offset=end)
        vault.write(record)
        return self.result(detail='TikTok: %d%% enviado; aguardando confirmação' % (end * 100 // record['size']))
