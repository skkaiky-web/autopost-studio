"""Bounded local inference. No cloud fallback, arbitrary endpoints or model tools."""
import base64
import json
import time
import requests

URL = 'http://127.0.0.1:11434'


def infer(prompt, model, stop, schema=None, images=(), report=lambda _: None, options=None):
    from clips import check, parse_json
    check(stop)
    if not model.strip() or 'cloud' in model.lower():
        raise ValueError('Escolha um modelo instalado localmente, sem sufixo cloud.')
    message = {'role': 'user', 'content': prompt}
    if images:
        message['images'] = [base64.b64encode(p.read_bytes()).decode('ascii') for p in images]
    payload = {'model': model, 'stream': True, 'think': False, 'format': schema or 'json',
               'messages': [message], 'keep_alive': '2m',
               'options': {'temperature': 0, 'num_ctx': 8192, 'num_predict': 2048,
                           'num_gpu': 99, 'num_batch': 128, **(options or {})}}
    for attempt in range(2):
        check(stop)
        try:
            started, last_report, content = time.monotonic(), time.monotonic(), ''
            with requests.post(URL + '/api/chat', json=payload, stream=True, timeout=(5, 90)) as response:
                response.raise_for_status()
                done = False
                for line in response.iter_lines(chunk_size=1):
                    check(stop)
                    if time.monotonic() - started > 600:
                        raise requests.Timeout('Limite de 10 minutos da análise local.')
                    if not line:
                        continue
                    event = json.loads(line)
                    if event.get('error'):
                        raise RuntimeError('Falha na IA local: ' + str(event['error'])[:400])
                    content += event.get('message', {}).get('content', '')
                    if len(content) > 100000:
                        raise ValueError('Resposta local excedeu o limite de segurança.')
                    if time.monotonic() - last_report > 10:
                        report('IA local processando • resposta em andamento…')
                        last_report = time.monotonic()
                    if event.get('done'):
                        done = True
                        if event.get('done_reason') == 'length':
                            raise ValueError('Resposta local incompleta. Reduza a quantidade de cortes.')
                if not done:
                    raise ValueError('A resposta da IA local foi interrompida.')
            return parse_json(content)
        except (requests.RequestException, ValueError) as exc:
            if attempt:
                raise RuntimeError('A IA local não concluiu a resposta. A análise concluída foi salva; tente novamente. ' + str(exc)[:200]) from exc
            report('Repetindo etapa local após resposta incompleta…')
            check(stop)


def check_vision(model):
    r = requests.post(URL + '/api/show', json={'model': model}, timeout=(5, 15))
    r.raise_for_status()
    if 'vision' not in r.json().get('capabilities', []):
        raise ValueError('Este modelo não analisa imagens. Use qwen3-vl:4b-instruct ou escolha Somente fala.')


def release(model):
    try:
        requests.post(URL + '/api/generate', json={'model': model, 'keep_alive': 0}, timeout=(3, 10)).raise_for_status()
    except requests.RequestException:
        pass


def install_model(stop, report):
    from clips import check
    from local_ai import ensure_local_model
    try:
        ensure_local_model('qwen3-vl:4b-instruct', stop, report)
        report('Qwen3-VL 4B já está instalado.')
        return
    except ValueError:
        pass  # Service is ready but this specific model is not installed.
    with requests.post(URL + '/api/pull', json={'model': 'qwen3-vl:4b-instruct', 'stream': True}, stream=True, timeout=(5, 60)) as r:
        r.raise_for_status()
        for line in r.iter_lines():
            check(stop)
            if not line:
                continue
            item = json.loads(line)
            if item.get('error'):
                raise RuntimeError(str(item['error']))
            total = item.get('total', 0)
            progress = f" {100 * item.get('completed', 0) / total:.0f}%" if total else ''
            report('Preparando Qwen3-VL 4B • ' + item.get('status', '') + progress)
    ensure_local_model('qwen3-vl:4b-instruct', stop, report)
