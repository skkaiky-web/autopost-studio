import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from clip_titles import choose_text, generate, save_text, retitle_project
from core import digest
from publishing_text import read_text
from clips import promote, Cancelled


class TitleTests(unittest.TestCase):
    def response(self):
        return {'facts': [{'id': 1, 'detail': 'Disparos atravessam uma nuvem de fumaça.', 'confidence': 4}],
                'suggestions': [{'title': 'A fumaça fechou tudo… e os tiros continuaram',
                                 'caption': 'Disparos com a visão bloqueada pela fumaça.', 'fact_ids': [1]},
                                {'title': 'Tiros no meio da fumaça: cadê a visão?',
                                 'caption': 'A fumaça encobre o confronto.', 'fact_ids': [1]}]}

    def test_unknown_or_uncertain_evidence_cannot_support_title(self):
        for change in ('unknown', 'uncertain'):
            data = self.response()
            if change == 'unknown':
                for suggestion in data['suggestions']: suggestion['fact_ids'] = [99]
            else: data['facts'][0]['confidence'] = 2
            with self.assertRaises(ValueError): choose_text(data, [])

    def test_duplicate_title_uses_different_content_specific_alternative(self):
        data = self.response()
        result = choose_text(data, [data['suggestions'][0]['title'].upper()])
        self.assertEqual(result['title'], data['suggestions'][1]['title'])
        with self.assertRaises(ValueError): choose_text(data, [c['title'] for c in data['suggestions']])

    def test_generation_uses_only_selected_interval_and_reuses_cache(self):
        from local_pipeline import Cache
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); video = root/'video.mp4'; video.write_bytes(b'fixture')
            cache = Cache(root/'cache')
            clip = {'start': 30, 'end': 60}
            segments = [{'start': 0, 'end': 5, 'text': 'FORA DO CORTE'},
                        {'start': 35, 'end': 40, 'text': 'Assunto do corte'},
                        {'start': 59, 'end': 65, 'text': 'FALA INCOMPLETA'}]
            config = {'ollama_model': 'local', 'vision': False}
            with patch('local_inference.infer', return_value=self.response()) as inference:
                first = generate(video, clip, segments, config, cache, threading.Event(), lambda _: None)
                second = generate(video, clip, segments, config, cache, threading.Event(), lambda _: None)
                self.assertEqual(first, second)
                self.assertEqual(inference.call_count, 2)
                prompt = inference.call_args_list[0].args[0]
                self.assertIn('Assunto do corte', prompt)
                self.assertNotIn('FORA DO CORTE', prompt)
                self.assertNotIn('FALA INCOMPLETA', prompt)

    def test_manual_text_survives_save_and_promotion_without_technical_suffix(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); project = root/'project'; queue = root/'queue'
            project.mkdir(); queue.mkdir()
            video = project/'corte_01.mp4'; video.write_bytes(b'unchanged video')
            manifest = {'status': 'ready_for_review', 'clips': [{'file': str(video), 'sha256': digest(video),
                        'title': 'Título antigo', 'caption': 'Texto antigo'}]}
            save_text(project, manifest, 0, 'Tiros na fumaça: sem visão!', 'O confronto continua na fumaça.')
            loaded = json.loads((project/'project.json').read_text(encoding='utf-8'))
            self.assertEqual(loaded, manifest)
            output = promote(project, loaded, [0], queue)[0]
            data = read_text(output, digest(output))
            self.assertEqual(data['title'], 'Tiros na fumaça: sem visão!')
            self.assertNotIn('project', data['title'])
            with self.assertRaises(ValueError): read_text(output, 'wrong video fingerprint')
            self.assertEqual(video.read_bytes(), b'unchanged video')

    def test_cancel_after_first_title_keeps_completed_text_and_original_videos(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); clips = []
            for i in range(2):
                p = root/f'corte_{i}.mp4'; p.write_bytes(str(i).encode())
                clips.append({'file': str(p), 'sha256': digest(p), 'title': 'Antigo',
                              'caption': 'Antigo', 'start': i*30, 'end': (i+1)*30})
            m = {'status': 'ready_for_review', 'vision': False, 'clips': clips}
            answer = choose_text(self.response(), [])
            with patch('local_ai.ensure_local_model'), patch('local_inference.release'), \
                 patch('clip_titles.generate', side_effect=[answer, Cancelled('cancelled')]):
                with self.assertRaises(Cancelled):
                    retitle_project(root, m, [0, 1], 'local', threading.Event(), lambda _: None)
            saved = json.loads((root/'project.json').read_text(encoding='utf-8'))
            self.assertEqual(saved['clips'][0]['title'], answer['title'])
            self.assertEqual(saved['clips'][1]['title'], 'Antigo')
            self.assertTrue(all(digest(c['file']) == c['sha256'] for c in clips))
