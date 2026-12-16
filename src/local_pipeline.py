"""Resumable editor using local models only."""
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import uuid
import av
from local_inference import infer, release, check_vision
from local_planner import plan


class Cache:
    def __init__(self, root, shared=None):
        self.root = root
        self.shared = shared or root
        root.mkdir(parents=True, exist_ok=True)

    def get(self, key):
        try:
            base = self.shared if key.startswith('vision_') else self.root
            return json.loads((base / (key + '.json')).read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return None

    def put(self, key, data):
        base = self.shared if key.startswith('vision_') else self.root
        path = base / (key + '.json')
        temp = path.with_suffix('.tmp')
        temp.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
        temp.replace(path)


def create(config, stop, report):
    from clips import check, duration, digest, validate_plan, write_manifest, render_clip, Cancelled
    from media_analysis import analyze
    from local_ai import ensure_local_model
    from trends import collect_trends
    source = Path(config['video']).resolve()
    if not source.is_file():
        raise ValueError('Escolha um vídeo existente.')
    if config.get('provider', '').startswith('Gemini'):
        raise ValueError('Esta edição usa IA local. Selecione Imagem e fala ou Somente fala.')
    if config.get('selection_style') in ('Momentos marcantes', 'Gameplay: ação e reações', 'Humor e reações') and not config.get('vision', True):
        raise ValueError('Ative Imagem e fala para confirmar acontecimentos visuais; ou selecione Falas e explicações.')
    if not 1 <= config['count'] <= 50 or not 5 <= config['minimum'] <= config['maximum'] <= 180:
        raise ValueError('Use 1–50 cortes, com duração entre 5 e 180 segundos.')
    total = duration(source)
    if total is None or total < config['minimum']:
        raise ValueError('O vídeo é inválido ou menor que a duração mínima.')
    from highlights import limit_for_video
    config = dict(config, count=limit_for_video(config, total))
    report(f"Meta: até {config['count']} cortes; só serão exportados os trechos aprovados.")
    check(stop)
    model = config.get('ollama_model', 'qwen3-vl:4b-instruct')
    installed = ensure_local_model(model, stop, report) or ()
    config['title_model'] = 'qwen3:8b' if 'qwen3:8b' in installed else model
    if config.get('vision', True):
        check_vision(model)
    report('Verificando integridade do original…')
    original_hash = digest(source)
    # No credentials in cache identity, manifests or saved settings.
    identity = {k: config.get(k) for k in ('ollama_model', 'whisper_model', 'minimum', 'maximum', 'count', 'vision', 'brief', 'selection_style', 'quantity_mode')}
    identity.update(source=original_hash, revision=4)
    token = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    output = Path(config['output']).resolve()
    cache = Cache(output / '.analysis-cache' / token)
    folder = output / ('cortes_' + datetime.now().strftime('%Y%m%d_%H%M%S') + '_' + uuid.uuid4().hex[:8])
    folder.mkdir(parents=True, exist_ok=False)
    manifest = {'version': 2, 'source': str(source), 'source_sha256': original_hash,
                'created_at': datetime.now(timezone.utc).isoformat(), 'provider': 'IA local',
                'model': model, 'title_model': config['title_model'], 'vision': config.get('vision', True), 'status': 'analyzing',
                'selection_style': config.get('selection_style', 'Falas e explicações'), 'requested_count': config['count'],
                'layout': config['layout'], 'caption_style': config.get('caption_style', 'Clássica'), 'clips': [], 'warnings': [],
                'analysis_limits': 'Cenas detectadas a 6 quadros/s. Visão em painéis de imagens com tempos; '
                                   'ações entre amostras podem não ser detectadas. Sons são previsões YAMNet, '
                                   'não confirmação de eventos. Revisão humana necessária.'}
    write_manifest(folder, manifest)
    try:
        speech_cache = Cache(output / '.analysis-cache' / original_hash)
        media = analyze(source, total, config, speech_cache, stop, report)
        segments = media.pop('transcription')
        config = dict(config, media=media)
        if not segments and not config.get('vision', True):
            raise ValueError('Não há fala reconhecida. Escolha Imagem e fala para analisar este vídeo.')
        if not segments:
            manifest['warnings'].append('Sem fala reconhecida: seleção visual; não serão inventadas legendas.')
        trends = collect_trends(config, report)
        manifest.update(transcription=segments, trends=trends, media_analysis=media)
        # Selection cache must change when the online evidence changes.
        stable_trends = json.loads(json.dumps(trends))
        for feed in stable_trends.get('feeds', []):
            feed.pop('checked_at', None)
        trend_hash = hashlib.sha256(json.dumps(stable_trends, sort_keys=True).encode()).hexdigest()[:16]
        selection_cache = Cache(cache.root / trend_hash, cache.root)
        data, observations = plan(source, total, segments, config, trends, selection_cache, stop, report)
        if not data['clips']:
            diagnostics = selection_diagnostics(observations)
            manifest.update(status='no_suitable_clips', analysis_parts=observations, selection_diagnostics=diagnostics)
            write_manifest(folder, manifest)
            raise ValueError('A análise terminou sem cortes aprovados pela IA. '
                             + diagnostics['summary'] + '\nIsso não comprova ausência de momentos interessantes no vídeo. '
                             'A transcrição e as avaliações foram preservadas.\nRelatório: ' + str(folder / 'project.json'))
        selected = validate_plan(data, total, config['minimum'], config['maximum'], config['count'])
        by_time = {(c['start'], c['end']): c for c in data['clips']}
        for clip in selected:
            original = by_time[(clip['start'],clip['end'])]
            for key in ('highlight_evidence','score','origin'):
                if key in original:
                    clip[key] = original[key]
        if len(selected) < config['count']:
            manifest['warnings'].append(f"Foram aprovados {len(selected)} de até {config['count']} cortes. A quantidade não foi preenchida com trechos reprovados.")
        from clip_titles import generate
        used_titles = []
        for index, clip in enumerate(selected, 1):
            check(stop)
            report(f'Criando título com base no corte • {index}/{len(selected)}')
            try:
                clip.update(generate(source, clip, segments, config, selection_cache, stop, report, used_titles))
            except Cancelled:
                raise
            except (RuntimeError, ValueError) as exc:
                # A title failure must not discard an already approved edit.
                clip['title_notice'] = 'Título provisório: não foi possível gerar uma sugestão contextual. Revise ou use Gerar títulos com IA.'
                manifest['warnings'].append(f'Corte {index}: {clip["title_notice"]}')
            used_titles.append(clip['title'])
        mode = config.get('subtitles', 'Sem legendas')
        manifest.update(status='rendering', clips=selected, analysis_parts=observations,
                        subtitle_mode=mode, target_language=config.get('target_language', ''),
                        detected_language=segments[0].get('language') if segments else None)
        write_manifest(folder, manifest)
        for index, clip in enumerate(selected, 1):
            check(stop)
            target = folder / f'corte_{index:02d}.mp4'
            subtitle_file = None
            if mode != 'Sem legendas':
                from subtitles import make_cues, translation_prompt, validate_translations, srt, ass
                cues = make_cues(segments, clip['start'], clip['end'])
                if cues and mode in {'Original + tradução', 'Somente tradução'}:
                    language = config.get('target_language', '').strip()
                    if not language:
                        raise ValueError('Escolha o idioma da tradução.')
                    translated = []
                    for offset in range(0, len(cues), 20):
                        batch = cues[offset:offset+20]
                        report(f'Traduzindo legendas localmente • corte {index}…')
                        schema = {'type': 'object', 'properties': {'translations': {'type': 'array',
                            'minItems': len(batch), 'maxItems': len(batch), 'items': {'type': 'object',
                            'properties': {'id': {'type': 'integer', 'enum': [c['id'] for c in batch]}, 'text': {'type': 'string'}},
                            'required': ['id', 'text'], 'additionalProperties': False}}}, 'required': ['translations']}
                        for attempt in range(2):
                            response = infer(translation_prompt(batch, language), model, stop, schema, report=report)
                            try:
                                translated.extend(validate_translations(batch, response))
                                break
                            except ValueError:
                                if attempt:
                                    raise
                    cues = translated
                if cues:
                    target.with_suffix('.srt').write_text(srt(cues, mode), encoding='utf-8')
                    target.with_suffix('.original.srt').write_text(srt(cues, 'Idioma original'), encoding='utf-8')
                    if mode in {'Original + tradução', 'Somente tradução'}:
                        target.with_suffix('.traduzido.srt').write_text(srt(cues, 'Somente tradução'), encoding='utf-8')
                    ass_file = target.with_suffix('.ass')
                    ass_file.write_text(ass(cues, mode, config.get('caption_style', 'Clássica')), encoding='utf-8-sig')
                    subtitle_file = ass_file if config.get('burn_subtitles', True) else None
                    clip['subtitles'] = cues
                else:
                    clip['subtitle_notice'] = 'Sem fala neste trecho; exportado sem legendas.'
            report(f'Renderizando corte {index}/{len(selected)}: {clip["title"]}')
            render_clip(source, target, clip, config['layout'], stop, subtitle_file)
            clip.update(file=str(target), sha256=digest(target))
            target.with_suffix('.txt').write_text(clip['caption'], encoding='utf-8')
            write_manifest(folder, manifest)
        if digest(source) != original_hash:
            raise RuntimeError('O original mudou durante a análise. Os cortes não foram aprovados.')
        manifest['status'] = 'ready_for_review'
        write_manifest(folder, manifest)
        return folder, manifest
    except Exception as exc:
        if manifest['status'] != 'no_suitable_clips':
            manifest['status'] = 'cancelled' if isinstance(exc, Cancelled) else 'failed'
        write_manifest(folder, manifest)
        raise
    finally:
        release(model)
        if config['title_model'] != model:
            release(config['title_model'])


def selection_diagnostics(observations):
    """Distinguish a quality rejection from an absence of valid-duration candidates."""
    initial = [r for r in observations if 'accepted' in r and r.get('stage') != 'confirmation']
    confirmations = [r for r in observations if r.get('stage') == 'confirmation']
    if initial:
        approved = sum(r['accepted'] is True for r in initial)
        confirmed = sum(r['accepted'] is True for r in confirmations)
        return {'candidates': len(initial), 'initial_approved': approved,
                'confirmation_reviewed': len(confirmations), 'confirmation_approved': confirmed,
                'summary': f'{len(initial)} candidatos avaliados; {approved} aprovados na seleção inicial. '
                           + (f'{confirmed} de {len(confirmations)} passaram pela confirmação visual.' if confirmations else '')}
    count = sum(r.get('candidates', 0) for r in observations)
    return {'candidates': count, 'summary': (f'{count} candidatos avaliados no perfil de falas.' if count else
            'Não foram formados candidatos com as durações e o modo selecionados. Confira essas opções.')}
