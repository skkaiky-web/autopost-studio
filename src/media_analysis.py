"""Bounded, checkpointed scene, sound and speech analysis; original is read-only."""
import csv
import hashlib
import math
from pathlib import Path
import sys
import tempfile

import av
import numpy as np

PART_SECONDS = 300
REVISION = 'media3'


def model_root():
    return Path(getattr(sys, '_MEIPASS', Path(__file__).resolve().parents[1])) / 'vendor' / 'yamnet'


class Sounds:
    def __init__(self):
        import onnxruntime as ort
        root = model_root()
        expected = {'yamnet.onnx': 'd3835ffbbd4a1bb3e777f0ca217b5007907f5171dd5d17c4236b95b2af8f908e',
                    'yamnet_class_map.csv': 'cdf24d193e196d9e95912a2667051ae203e92a2ba09449218ccb40ef787c6df2'}
        for name, digest in expected.items():
            if hashlib.sha256((root / name).read_bytes()).hexdigest() != digest:
                raise ValueError('Modelo de sons inválido. Reinstale esta edição do AutoPost.')
        with (root / 'yamnet_class_map.csv').open(encoding='utf-8', newline='') as stream:
            self.labels = [row['display_name'] for row in csv.DictReader(stream)]
        options = ort.SessionOptions()
        options.intra_op_num_threads = 2
        options.inter_op_num_threads = 1
        self.session = ort.InferenceSession(str(root / 'yamnet.onnx'), options, providers=['CPUExecutionProvider'])

    def classify(self, waveform):
        scores = self.session.run(['output_0'], {'waveform': np.asarray(waveform, dtype=np.float32)})[0].mean(axis=0)
        return [{'label': self.labels[i], 'score': round(float(scores[i]), 4)}
                for i in np.argsort(scores)[-3:][::-1] if scores[i] >= .1]


def scene_times(proxy, stop):
    from scenedetect import ContentDetector, FrameTimecode
    from clips import check
    detector = ContentDetector(threshold=27, min_scene_len=3)
    cuts = []
    with av.open(str(proxy)) as container:
        for index, frame in enumerate(container.decode(video=0)):
            check(stop)
            cuts.extend(detector.process_frame(FrameTimecode(index, fps=6.0), frame.to_ndarray(format='bgr24')))
    return [x.seconds for x in cuts]


def owned_segments(segments, offset, start, end, total):
    """Overlap gives ASR context; word midpoints give each word exactly one owner."""
    result = []
    for segment in segments:
        words = []
        for word in segment.get('words', []):
            a, b = word['start'] + offset, word['end'] + offset
            if start <= (a + b) / 2 < end and 0 <= a < b <= total:
                words.append({**word, 'start': a, 'end': b})
        if segment.get('words'):
            if words:
                result.append({**segment, 'start': words[0]['start'], 'end': words[-1]['end'],
                               'words': words, 'text': ''.join(w['word'] for w in words).strip()})
        else:
            a, b = segment['start'] + offset, segment['end'] + offset
            if start <= (a+b)/2 < end and 0 <= a < b <= total:
                result.append({**segment, 'start': a, 'end': b})
    return result


def analyze(source, total, config, cache, stop, report):
    from clips import check, run_ffmpeg, transcribe
    with av.open(str(source)) as container:
        has_audio = bool(container.streams.audio)
    sounds = None
    speech, events, scenes = [], [], [0.0]
    count = math.ceil(total / PART_SECONDS)
    speech_model = config.get('whisper_model', 'base')
    tag = hashlib.sha256(speech_model.encode()).hexdigest()[:12]
    for part in range(count):
        check(stop)
        start, end = part * PART_SECONDS, min(total, (part+1)*PART_SECONDS)
        report(f'Análise de cenas, sons e fala • parte {part+1}/{count} ({start/total:.0%} concluído)')
        key = f'{REVISION}_{part}'
        signals = cache.get(key)
        words = cache.get(f'{key}_speech_{tag}') if has_audio else []
        with tempfile.TemporaryDirectory(prefix='autopost_analysis_') as temp:
            temp = Path(temp)
            if signals is None:
                proxy = temp / 'scenes.mp4'
                run_ffmpeg(['-y', '-ss', str(max(0, start-1)), '-i', str(source), '-t', str(end-max(0, start-1)),
                            '-an', '-vf', 'fps=6,scale=320:-2', '-c:v', 'libx264', '-preset', 'ultrafast', str(proxy)], stop)
                cuts = [t + max(0, start-1) for t in scene_times(proxy, stop)]
                signals = {'scenes': [t for t in cuts if start <= t < end], 'sounds': []}
                if has_audio:
                    if sounds is None:
                        sounds = Sounds()
                    audio = temp / 'sounds.f32'
                    run_ffmpeg(['-y', '-ss', str(start), '-i', str(source), '-t', str(end-start),
                                '-vn', '-ac', '1', '-ar', '16000', '-f', 'f32le', str(audio)], stop)
                    samples = np.fromfile(audio, dtype='<f4')
                    for offset in range(0, len(samples), 72000):
                        check(stop)
                        labels = sounds.classify(samples[offset:offset+80000])
                        signals['sounds'].append({'start': start + offset / 16000,
                            'end': min(end, start+(offset+80000)/16000), 'predictions': labels})
                cache.put(key, signals)
            if words is None:
                report(f'Transcrevendo parte {part+1}/{count} • progresso salvo a cada 5 minutos de vídeo…')
                a, b = max(0, start-5), min(total, end+5)
                wav = temp / 'speech.wav'
                run_ffmpeg(['-y', '-ss', str(a), '-i', str(source), '-t', str(b-a), '-vn',
                            '-ac', '1', '-ar', '16000', str(wav)], stop)
                rows = transcribe(wav, speech_model, Path(config['model_cache']), stop, report, allow_empty=True)
                words = owned_segments(rows, a, start, end, total)
                cache.put(f'{key}_speech_{tag}', words)
        speech.extend(words)
        events.extend(signals['sounds'])
        scenes.extend(signals['scenes'])
    return {'transcription': speech, 'scenes': sorted(set(scenes + [total])), 'sounds': events,
            'scene_sampling_fps': 6, 'audio_model': 'YAMNet (ONNX)', 'parts': count}


def sound_summary(events, start, end):
    values = {}
    for event in events:
        if event['start'] < end and event['end'] > start:
            for item in event['predictions']:
                label = item['label']
                if label not in values or values[label]['score'] < item['score']:
                    values[label] = {'label': label, 'score': item['score'], 'at': round(max(start, event['start']), 1)}
    return sorted(values.values(), key=lambda x: -x['score'])[:5]
