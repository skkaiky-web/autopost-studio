"""Local, video-grounded TikTok copy. Never chooses permissions or publishes."""
import math
import re
from pathlib import Path

from clip_titles import generate, validate_text
from clips import check, digest, transcribe
from local_ai import ensure_local_model
from local_inference import check_vision, release
from local_pipeline import Cache


def has_audio(source):
    import av
    with av.open(str(source)) as container:
        return bool(container.streams.audio)


def generate_caption(record, seconds, folder, config, stop, report):
    check(stop)
    source = Path(record['source'])
    fingerprint = record.get('fingerprint', '')
    if not re.fullmatch(r'[a-f0-9]{64}', fingerprint) or not source.is_file() or digest(source) != fingerprint:
        raise ValueError('O vídeo mudou ou não está disponível. A legenda atual foi preservada.')
    if not isinstance(seconds, (int, float)) or not math.isfinite(seconds) or seconds <= 0:
        raise ValueError('Não foi possível verificar a duração do vídeo.')
    model = config.get('ollama_model', 'qwen3-vl:4b-instruct')
    speech_model = config.get('whisper_model', 'base')
    if speech_model not in ('tiny','base','small','medium','large-v3','large-v3-turbo'):
        raise ValueError('Escolha um modelo Whisper válido em Cortes com IA.')
    installed = ensure_local_model(model, stop, report) or ()
    writer = 'qwen3:8b' if 'qwen3:8b' in installed else model
    cache = Cache(Path(folder) / 'tiktok-ai' / fingerprint)
    try:
        check_vision(model)
        segments = cache.get('speech_' + speech_model)
        if segments is None:
            report('Ouvindo a fala do vídeo para preparar a legenda…')
            segments = transcribe(source, speech_model, Path(folder) / 'models', stop, report, allow_empty=True) if has_audio(source) else []
            check(stop)
            cache.put('speech_' + speech_model, segments)
        report('Analisando imagens e fala para escrever a publicação…')
        result = generate(source, {'start':0, 'end':seconds}, segments,
            {'ollama_model':model, 'title_model':writer, 'vision':True}, cache, stop, report,
            used=record.get('ai_used_titles', ()))
        check(stop)
        if digest(source) != fingerprint:
            raise ValueError('O vídeo mudou durante a análise. A legenda atual foi preservada.')
        title, caption = validate_text(result['title'], result['caption'])
        text = title if title.casefold() == caption.casefold() else title + '\n\n' + caption
        if len(text.encode('utf-16-le')) // 2 > 2200:
            raise ValueError('A sugestão excedeu o limite de texto do TikTok. A legenda atual foi preservada.')
        return {'title':title, 'text':text}
    finally:
        release(model)
        if writer != model:
            release(writer)
