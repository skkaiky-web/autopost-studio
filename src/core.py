"""Durable publishing queue. No network or filesystem mutation at import time."""
from __future__ import annotations
import hashlib
import json
import os
from pathlib import Path
import random
import re
import shutil
import sqlite3
import subprocess
import time
import uuid
from dataclasses import dataclass

EXTENSIONS = {'.mp4', '.mov', '.mkv', '.webm', '.avi', '.m4v'}
PLATFORMS = {'Instagram': 'instagram', 'TikTok': 'tiktok', 'YouTube': 'youtube',
             'Facebook': 'facebook', 'LinkedIn': 'linkedin', 'X / Twitter': 'twitter', 'Threads': 'threads'}
ORDERS = ['Nome A → Z', 'Nome Z → A', 'Menor tamanho', 'Maior tamanho', 'Menor duração', 'Maior duração', 'Aleatório']

@dataclass
class Video:
    path: Path
    size: int
    duration: float | None


def digest(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for block in iter(lambda: f.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def duration(path):
    import imageio_ffmpeg
    result = subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), '-hide_banner', '-i', str(path)],
                            capture_output=True, timeout=20, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    match = re.search(rb'Duration: (\d+):(\d+):(\d+(?:\.\d+)?)', result.stderr)
    return sum(float(v) * m for v, m in zip(match.groups(), [3600, 60, 1])) if match else None


def scan(folder, order, probe=duration, cache=None):
    root = Path(folder)
    if not root.is_dir():
        raise ValueError('Selecione uma pasta de origem existente.')
    cache = cache if cache is not None else {}
    videos = []
    for p in root.iterdir():
        if not p.is_file() or p.is_symlink() or p.suffix.lower() not in EXTENSIONS:
            continue
        stat = p.stat()
        key = (str(p), stat.st_size, stat.st_mtime_ns)
        if key not in cache:
            try:
                cache[key] = probe(p)
            except (OSError, subprocess.SubprocessError):
                cache[key] = None
        videos.append(Video(p, stat.st_size, cache[key]))
    if order == 'Aleatório':
        random.shuffle(videos)
    elif 'tamanho' in order:
        videos.sort(key=lambda v: (v.size, v.path.name.casefold()), reverse=order.startswith('Maior'))
    elif 'duração' in order:
        known = [v for v in videos if v.duration is not None]
        known.sort(key=lambda v: (v.duration, v.path.name.casefold()), reverse=order.startswith('Maior'))
        videos = known + [v for v in videos if v.duration is None]
    else:
        videos.sort(key=lambda v: v.path.name.casefold(), reverse=order == 'Nome Z → A')
    return videos


def validate_folders(source, destination):
    if not str(source).strip() or not str(destination).strip():
        raise ValueError('Escolha as pastas de origem e de vídeos publicados.')
    src, dst = Path(source).resolve(), Path(destination).resolve()
    if not src.is_dir():
        raise ValueError('A pasta de origem não existe.')
    if src == dst or src in dst.parents or dst in src.parents:
        raise ValueError('Use pastas separadas, sem uma dentro da outra.')
    return src, dst


class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path, timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, fingerprint TEXT, profile TEXT, source TEXT, destination TEXT, platforms TEXT, caption TEXT, extras TEXT, state TEXT, response TEXT, updated REAL)')
        self.db.commit()

    def save(self, job):
        job['updated'] = time.time()
        self.db.execute('INSERT OR REPLACE INTO jobs VALUES (:id,:fingerprint,:profile,:source,:destination,:platforms,:caption,:extras,:state,:response,:updated)', job)
        self.db.commit()

    def find(self, fingerprint, profile, platforms):
        row = self.db.execute('SELECT * FROM jobs WHERE fingerprint=? AND profile=? AND platforms=? ORDER BY updated DESC LIMIT 1',
                              (fingerprint, profile, json.dumps(sorted(platforms)))).fetchone()
        return dict(row) if row else None

    def history(self):
        return [dict(r) for r in self.db.execute('SELECT * FROM jobs ORDER BY updated DESC LIMIT 200')]

    def overlaps(self, fingerprint, profile, platforms):
        rows = self.db.execute('SELECT platforms FROM jobs WHERE fingerprint=? AND profile=?', (fingerprint, profile))
        return any(set(json.loads(r['platforms'])) & set(platforms) for r in rows)

    def awaiting_archive(self):
        return [dict(r) for r in self.db.execute("SELECT * FROM jobs WHERE state='confirmed'")]

    def pending(self, profile, platforms):
        return [dict(r) for r in self.db.execute(
            "SELECT * FROM jobs WHERE profile=? AND platforms=? AND state IN ('prepared','submitted') ORDER BY updated,id",
            (profile, json.dumps(sorted(platforms))))]

    def close(self):
        self.db.close()


class UploadPost:
    def __init__(self, key):
        import requests
        self.session = requests.Session()
        self.session.headers['Authorization'] = 'Apikey ' + key
        self.base = 'https://api.upload-post.com/api'

    def submit(self, job):
        from requests_toolbelt.multipart.encoder import MultipartEncoder
        path = Path(job['source'])
        extras = json.loads(job['extras'])
        fields = [('user', job['profile']), ('title', job['caption']), ('description', job['caption']),
                  ('youtube_title', extras.get('youtube_title', path.stem[:100])), ('async_upload', 'true'), ('request_id', job['id']),
                  ('disable_inbox_fallback', 'true')]
        fields += [('platform[]', p) for p in json.loads(job['platforms'])]
        fields += [(k, v) for k, v in extras.items() if k != 'youtube_title']
        with path.open('rb') as f:
            import mimetypes
            fields.append(('video', (path.name, f, mimetypes.guess_type(path.name)[0] or 'application/octet-stream')))
            encoder = MultipartEncoder(fields=fields)
            r = self.session.post(self.base + '/upload', data=encoder,
                                  headers={'Content-Type': encoder.content_type, 'Idempotency-Key': job['id']}, timeout=(30, 600))
        r.raise_for_status()
        return r.json()

    def status(self, request_id):
        r = self.session.get(self.base + '/uploadposts/status', params={'request_id': request_id}, timeout=(15, 60))
        r.raise_for_status()
        return r.json()


def published(data, platforms):
    if data.get('status') != 'completed':
        return False
    results = data.get('results', {})
    if isinstance(results, list):
        results = {r.get('platform'): r for r in results}
    for platform in platforms:
        result = results.get(platform, results.get('x', {}) if platform == 'twitter' else {})
        if (result.get('success') is not True or result.get('skipped') or result.get('fallback_to_inbox')
                or result.get('status') in {'queued', 'processing', 'retryable', 'failed'}
                or result.get('message', '').lower() == 'queued'):
            return False
    return True


def archive(job, store):
    """Copy with exclusive destination, verify bytes, then unlink source; recover after interruption."""
    src, dst = Path(job['source']), Path(job['destination'])
    dst.parent.mkdir(parents=True, exist_ok=True)
    expected = job['fingerprint']
    if not src.exists():
        if dst.exists() and digest(dst) == expected:
            job['state'] = 'archived'
            store.save(job)
            return
        raise RuntimeError('Arquivo de origem ausente; confirme a localização no histórico.')
    if digest(src) != expected:
        raise RuntimeError('O vídeo foi alterado após o envio. Arquivo preservado na origem.')
    if dst.exists():
        if digest(dst) != expected:
            raise RuntimeError('Conflito no destino. Nenhum arquivo foi sobrescrito.')
    else:
        partial = dst.with_name(dst.name + '.' + uuid.uuid4().hex + '.partial')
        try:
            with src.open('rb') as r, partial.open('xb') as w:
                shutil.copyfileobj(r, w, 1024 * 1024)
                w.flush()
                os.fsync(w.fileno())
            if digest(partial) != expected or digest(src) != expected:
                raise RuntimeError('Falha na verificação da cópia. Origem preservada.')
            # On Windows rename does not overwrite an existing destination.
            if dst.exists():
                raise FileExistsError(str(dst))
            partial.rename(dst)
        finally:
            if partial.exists():
                partial.unlink()
    src.unlink()
    job['state'] = 'archived'
    store.save(job)


class Engine:
    def __init__(self, store, provider, stop, report, poll_seconds=10):
        self.store, self.provider, self.stop, self.report = store, provider, stop, report
        self.poll_seconds = poll_seconds

    def order_pending(self, videos, config):
        """Resume durable work before choosing new videos, including random queues."""
        getattr(self.provider, 'validate_pending', lambda _: None)(config)
        source = Path(config['source']).resolve()
        available = {v.path.resolve(): v for v in videos}
        pending = []
        seen = set()
        for job in self.store.pending(config['profile'], config['platforms']):
            path = Path(job['source']).resolve()
            if path.parent != source or path in seen:
                continue
            if path not in available or digest(path) != job['fingerprint']:
                raise RuntimeError('Há um pedido pendente cujo vídeo foi removido ou alterado: ' + path.name + '. Restaure o original para retomar; nenhum vídeo novo foi enviado.')
            priority = getattr(self.provider, 'resume_priority', lambda _: 1)(job)
            pending.append((priority, job['updated'], available[path]))
            seen.add(path)
        pending.sort(key=lambda item: (item[0], item[1]))
        return [item[2] for item in pending] + [v for v in videos if v.path.resolve() not in seen]

    def process(self, video, config):
        src, dst = validate_folders(config['source'], config['destination'])
        fingerprint = digest(video.path)
        platforms = config['platforms']
        job = self.store.find(fingerprint, config['profile'], platforms)
        if job and job['state'] == 'archived':
            self.report('Já publicado: ' + video.path.name + ' — ignorado.')
            return False
        if not job:
            if self.store.overlaps(fingerprint, config['profile'], platforms):
                raise RuntimeError('Este vídeo tem um pedido para algumas dessas redes. Restaure a seleção original para consultar o pedido ou selecione apenas redes ainda não usadas. Consulte o histórico.')
            request_id = str(uuid.uuid4())
            target = dst / (video.path.stem + '__' + request_id[:8] + video.path.suffix)
            from publishing_text import read_text
            reviewed = read_text(video.path, fingerprint)
            extras = dict(config.get('extras', {}))
            display_name = reviewed['title'] if reviewed else video.path.stem
            caption = config['caption'].replace('{nome}', display_name)
            if reviewed:
                extras['youtube_title'] = reviewed['title']
                if config['caption'].strip() == '{nome}':
                    caption = reviewed['caption']
            job = dict(id=request_id, fingerprint=fingerprint, profile=config['profile'], source=str(video.path),
                       destination=str(target), platforms=json.dumps(sorted(platforms)),
                       caption=caption, extras=json.dumps(extras),
                       state='prepared', response='{}', updated=time.time())
            self.store.save(job)
        if job['state'] in {'confirmed', 'archived'}:
            archive(job, self.store)
            return True
        if self.stop.is_set():
            return False
        if job['state'] == 'submitted':
            self.report('Retomando pedido pendente: ' + video.path.name)
        if job['state'] == 'prepared':
            job['state'] = 'submitted'  # Commit BEFORE network: never blindly resend after a crash/timeout.
            self.store.save(job)
            self.report('Enviando ' + video.path.name)
            try:
                response = self.provider.submit(job)
                job['response'] = json.dumps(response, ensure_ascii=False)
                # Provider accepts our request ID; retain it for lost-response recovery.
                self.store.save(job)
            except Exception as exc:
                raise RuntimeError('Não foi possível confirmar o envio. O pedido foi salvo; ao iniciar novamente, apenas seu status será consultado. ' + str(exc)) from exc
        for _ in range(180):
            if self.stop.is_set():
                self.report('Pausado. O envio em andamento será consultado na próxima execução.')
                return False
            response = self.provider.status(job['id'])
            job['response'] = json.dumps(response, ensure_ascii=False)
            self.store.save(job)
            if published(response, platforms):
                job['state'] = 'confirmed'
                self.store.save(job)
                archive(job, self.store)
                self.report('Publicado e movido: ' + video.path.name)
                return True
            if response.get('status') in {'completed', 'failed'}:
                job['state'] = 'blocked'
                self.store.save(job)
                raise RuntimeError('Uma ou mais redes não confirmaram publicação. Vídeo mantido na origem; detalhes no histórico.')
            details = [row.get('detail') for row in response.get('results', []) if isinstance(row, dict) and row.get('detail')] if isinstance(response.get('results'), list) else []
            self.report(' • '.join(details) or ('Aguardando confirmação: ' + video.path.name))
            if self.stop.wait(self.poll_seconds):
                return False
        raise RuntimeError('Confirmação ainda pendente. Inicie novamente para consultar sem reenviar.')
