"""Read the MP4 ZIP exported by SupoClip into an ordinary review project."""
import hashlib
import os
from pathlib import Path
import re
import shutil
import tempfile
import zipfile

from clips import check, load_project, write_manifest
from core import digest


def import_archive(archive, output, stop, report):
    import av

    root = Path(output).resolve()
    root.mkdir(parents=True, exist_ok=True)
    clips = {}
    with zipfile.ZipFile(archive) as bundle, tempfile.TemporaryDirectory(dir=root) as temp:
        staging = Path(temp) / 'project'
        staging.mkdir()
        entries = [e for e in bundle.infolist() if not e.is_dir() and e.filename.lower().endswith('.mp4')]
        if not entries or len(entries) > 1000:
            raise ValueError('Escolha um ZIP do SupoClip com 1 a 1000 cortes MP4.')
        if sum(e.file_size for e in entries) > shutil.disk_usage(root).free:
            raise ValueError('Espaço insuficiente na pasta dos projetos para abrir este ZIP.')
        for number, entry in enumerate(entries, 1):
            check(stop)
            if any(c in entry.filename for c in '/\\:') or entry.flag_bits & 1:
                raise ValueError('O ZIP deve conter MP4s na raiz, sem senha.')
            report(f'Importando cortes do SupoClip • {number}/{len(entries)}')
            key = hashlib.sha256()
            pending = staging / 'entrada.partial'
            with bundle.open(entry) as stream, pending.open('xb') as dest:
                while block := stream.read(1024 * 1024):
                    check(stop)
                    key.update(block)
                    dest.write(block)
            fingerprint = key.hexdigest()
            if fingerprint in clips:
                pending.unlink()
                continue
            file = staging / (fingerprint + '.mp4')
            pending.rename(file)
            with av.open(str(file), format='mov', options={'enable_drefs': '0', 'protocol_whitelist': 'file'}) as media:
                if not media.streams.video or not media.duration or media.duration <= 0:
                    raise ValueError(f'O item {number} não contém um vídeo com duração válida.')
                seconds = media.duration / av.time_base
            title = re.sub(r'^\d+-', '', Path(entry.filename).stem).replace('-', ' ')
            title = ' '.join(title.replace('<', '').replace('>', '').split())[:100]
            if len(title) < 5:
                title = f'Corte {number}: {title}'.rstrip(': ')
            clips[fingerprint] = dict(file=file.name, sha256=fingerprint, title=title, caption=title,
                                      start=0., end=seconds, reason='Corte exportado pelo SupoClip.')
        identity = hashlib.sha256(''.join(clips).encode('ascii')).hexdigest()
        folder = root / ('supoclip_' + identity[:24])
        check(stop)
        if not folder.exists():
            # Overlapping exports can share media blocks on NTFS. Keep each
            # project's ordinary local file paths for preview and title editing.
            for clip in clips.values():
                check(stop)
                staged = staging / clip['file']
                for previous in root.glob('supoclip_*/' + staged.name):
                    if previous.is_symlink() or previous.parent.is_symlink() or digest(previous) != clip['sha256']:
                        continue
                    link = staging / 'existing.link'
                    try:
                        os.link(previous, link)
                    except OSError:
                        break  # The project folder may be on a filesystem without hard links.
                    link.replace(staged)
                    break
            write_manifest(staging, dict(version=2, status='ready_for_review', origin='supoclip', clips=list(clips.values())))
            try:
                staging.rename(folder)
            except OSError:
                if not folder.is_dir():
                    raise
        result = load_project(folder / 'project.json')
        if [clip['sha256'] for clip in result[1]['clips']] != list(clips):
            raise ValueError('O projeto existente diverge do ZIP. Confira a pasta dos projetos.')
        for clip in result[1]['clips']:
            check(stop)
            if digest(clip['file']) != clip['sha256']:
                raise ValueError('Um corte foi modificado na pasta do projeto. A cópia existente foi preservada.')
        return result
