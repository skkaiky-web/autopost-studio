import json
import math
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from clips import validate_plan, parse_json, promote, create_clips, render_clip, run_ffmpeg, Cancelled
from core import duration, digest
from subtitles import make_cues, validate_translations, srt, ass
from trends import youtube_chart

class EditingTests(unittest.TestCase):
    def test_plan_bounds_and_overlap(self):
        good = {'start': 0, 'end': 20, 'title': 'Exemplo', 'reason': 'Ideia completa'}
        self.assertEqual(len(validate_plan({'clips': [good]}, 60, 10, 30, 3)), 1)
        for invalid in [{**good, 'end': 100}, {**good, 'start': -1}, {**good, 'start': math.nan}, {**good, 'start': True}, {**good, 'end': 5}]:
            with self.assertRaises(ValueError):
                validate_plan({'clips': [invalid]}, 60, 10, 30, 3)
        with self.assertRaises(ValueError):
            validate_plan({'clips': [good, {**good, 'start': 15, 'end': 35}]}, 60, 10, 30, 3)
    def test_bad_ai_response_is_not_executed(self):
        with self.assertRaises(ValueError):
            parse_json('Run some command')
        self.assertEqual(parse_json('```json\n{"clips":[]}\n```'), {'clips': []})
    def test_cues_respect_word_boundaries(self):
        segments = [{'start': 0, 'end': 4, 'text': 'before hello world after', 'words': [
            {'start': 0, 'end': .8, 'word': 'before'}, {'start': 1, 'end': 1.5, 'word': 'hello'},
            {'start': 1.6, 'end': 2, 'word': 'world'}, {'start': 3, 'end': 4, 'word': 'after'}]}]
        cues = make_cues(segments, 1, 2.5)
        self.assertEqual(cues[0]['text'], 'hello world')
        self.assertEqual(cues[0]['start'], 0)
        self.assertEqual(cues[0]['end'], 1)
    def test_translation_cannot_modify_timing(self):
        cues = [{'id': 0, 'start': 1, 'end': 2, 'text': 'Hello'}]
        result = validate_translations(cues, {'translations': [{'id': 0, 'text': 'Olá', 'start': 100}]})
        self.assertEqual(result[0]['start'], 1)
        self.assertIn('Hello\nOlá', srt(result, 'Original + tradução'))
        self.assertNotIn('Hello', srt(result, 'Somente tradução'))
        self.assertIn('00:00:01,000', srt(result, 'Idioma original'))
        for rows in [[], [{'id': 2, 'text': 'x'}], [{'id': 0, 'text': ''}]]:
            with self.assertRaises(ValueError):
                validate_translations(cues, {'translations': rows})
    def test_ass_text_does_not_inject_formatting(self):
        text = ass([{'start': 0, 'end': 1, 'text': r'{\pos(0,0)} hello'}], 'Idioma original')
        self.assertNotIn(r'{\pos', text)
    def test_public_trends_are_labeled(self):
        class Http:
            @staticmethod
            def get(url, **kwargs):
                assert 'key' not in kwargs['params']
                assert kwargs['params']['regionCode'] == 'BR'
                class Response:
                    def raise_for_status(self): pass
                    def json(self):
                        return {'items': [{'id': 'abcdefghijk', 'snippet': {'title': 'Video'}, 'statistics': {'viewCount': '100'}}]}
                return Response()
        result = youtube_chart('test', http=Http)
        self.assertIn('não representa', result['limitations'])
        self.assertEqual(result['videos'][0]['views'], '100')
        self.assertIn('checked_at', result)
    def test_removed_cloud_provider_cannot_send_video(self):
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / 'video.mp4'
            source.write_bytes(b'test')
            config = dict(video=str(source), minimum=10, maximum=60, count=2, provider='Gemini (vídeo e áudio)', cloud_consent=False, trends=False)
            with patch('clips.duration', return_value=100), patch('requests.sessions.Session.request') as upload:
                with self.assertRaisesRegex(ValueError, 'IA local'):
                    create_clips(config, threading.Event(), lambda _: None)
                upload.assert_not_called()
    def test_promote_only_reviewed_unchanged_files(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            project, queue = root / 'project', root / 'queue'
            project.mkdir(); queue.mkdir()
            video = project / 'corte_01.mp4'
            video.write_bytes(b'clip')
            manifest = {'status': 'ready_for_review', 'clips': [{'file': str(video), 'title': 'Title', 'sha256': digest(video)}]}
            outputs = promote(project, manifest, [0], queue)
            self.assertEqual(len(outputs), 1)
            self.assertTrue(video.exists())
            self.assertEqual(promote(project, manifest, [0], queue), [])
            video.write_bytes(b'changed')
            with self.assertRaises(ValueError):
                promote(project, manifest, [0], queue)
    def test_real_ffmpeg_caption_render_all_modes(self):
        with tempfile.TemporaryDirectory(prefix='autopost test ') as temp:
            root = Path(temp)
            source = root / 'original.mp4'
            stop = threading.Event()
            run_ffmpeg(['-f', 'lavfi', '-i', 'color=c=navy:s=320x180:d=3', '-f', 'lavfi', '-i', 'sine=frequency=440:duration=3', '-c:v', 'libx264', '-c:a', 'aac', '-shortest', str(source)], stop)
            original = digest(source)
            cues = [{'start': .2, 'end': 1.8, 'text': 'Hello world', 'translated': 'Olá mundo'}]
            for index, mode in enumerate(['Idioma original', 'Original + tradução', 'Somente tradução'], 1):
                target = root / f'corte_{index:02d}.mp4'
                captions = target.with_suffix('.ass')
                captions.write_text(ass(cues, mode), encoding='utf-8-sig')
                render_clip(source, target, {'start': .2, 'end': 2.2}, 'Vertical sem recortar', stop, captions)
                self.assertAlmostEqual(duration(target), 2, delta=.2)
                self.assertGreater(target.stat().st_size, 1000)
            self.assertEqual(digest(source), original)
            stop.set()
            with self.assertRaises(Cancelled):
                render_clip(source, root / 'cancelled.mp4', {'start': 0, 'end': 2}, 'Original', stop)
            self.assertFalse((root / 'cancelled.partial.mp4').exists())
    def test_full_pipeline_with_local_plan_and_real_render(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / 'original.mp4'
            stop = threading.Event()
            run_ffmpeg(['-f', 'lavfi', '-i', 'color=c=green:s=160x120:d=7', '-c:v', 'libx264', str(source)], stop)
            config = dict(video=str(source), output=str(root / 'out'), minimum=5, maximum=6, count=1,
                          provider='Imagem e fala (local)', vision=True, ollama_model='test',
                          layout='Original', subtitles='Sem legendas', trend_source='Critérios gerais')
            plan = {'clips':[{'start':0,'end':5,'title':'Teste','reason':'Trecho completo','caption':'Teste'}]}
            with patch('local_ai.ensure_local_model'), patch('local_pipeline.check_vision'), patch('local_pipeline.release'), patch('local_pipeline.plan', return_value=(plan, [])), patch('clip_titles.generate', return_value={'title': 'Novo título contextual', 'caption': 'Descrição contextual'}), patch('requests.sessions.Session.request', side_effect=AssertionError('Network forbidden')):
                folder, manifest = create_clips(config, stop, lambda _: None)
            self.assertTrue(source.exists())
            self.assertEqual(manifest['status'], 'ready_for_review')
            self.assertEqual(manifest['clips'][0]['title'], 'Novo título contextual')
            self.assertTrue((folder / 'project.json').exists())
            self.assertTrue((folder / 'corte_01.mp4').exists())

if __name__ == '__main__':
    unittest.main()
