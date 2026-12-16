"""Carry reviewed text into the queue without deriving it from technical filenames."""
import json
from pathlib import Path
import uuid


def write_text(video, fingerprint, title, caption):
    from clip_titles import validate_text
    title, caption = validate_text(title, caption)
    path = Path(video).with_suffix('.autopost.json')
    temp = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        temp.write_text(json.dumps({'version': 1, 'sha256': fingerprint, 'title': title,
                                    'caption': caption}, ensure_ascii=False), encoding='utf-8')
        temp.replace(path)
    finally:
        if temp.exists():
            temp.unlink()


def read_text(video, fingerprint):
    from clip_titles import validate_text
    path = Path(video).with_suffix('.autopost.json')
    if not path.exists():
        return None
    if path.stat().st_size > 32000:
        raise ValueError('O arquivo de título da fila é inválido.')
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        if data['version'] != 1 or data['sha256'] != fingerprint:
            raise ValueError('O título da fila pertence a outro vídeo. Adicione o corte revisado novamente.')
        title, caption = validate_text(data['title'], data['caption'])
        return {'title': title, 'caption': caption}
    except (KeyError, TypeError, json.JSONDecodeError) as exc:
        raise ValueError('O arquivo de título da fila é inválido.') from exc
