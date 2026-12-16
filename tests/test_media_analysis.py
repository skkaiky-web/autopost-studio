import csv
from datetime import datetime, timezone, timedelta
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

import numpy as np
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from media_analysis import Sounds, scene_times, owned_segments, analyze, sound_summary
from local_pipeline import Cache
from local_planner import frames, frame_times, distinct_shortlist, plan
from trends import imported_references, collect_trends
from clips import run_ffmpeg, Cancelled


class MediaTests(unittest.TestCase):
    def test_static_picture_does_not_veto_complete_speech_and_result_resumes(self):
        config = {'minimum':5,'maximum':10,'count':1,'ollama_model':'local','vision':True}
        response = {'selections':[{'id':0,'score':80,'title':'Mensagem','caption':'Ideia completa','reason':'Fala completa'}]}
        with tempfile.TemporaryDirectory() as temp:
            cache = Cache(Path(temp))
            with patch('local_planner.visual_context', return_value={'description':'Imagem estática'}), patch(
                    'local_planner.infer', side_effect=[response, {'selections':[]}, response]) as infer:
                result = plan(Path('unused'),10,[{'start':0,'end':8,'text':'Esta é uma mensagem completa.'}],config,{},cache,threading.Event(),lambda _:None)
                self.assertEqual(len(result[0]['clips']),1)
                self.assertIn('baseada na fala',result[0]['clips'][0]['reason'])
                again = plan(Path('unused'),10,[{'start':0,'end':8,'text':'Esta é uma mensagem completa.'}],config,{},cache,threading.Event(),lambda _:None)
                self.assertEqual(result,again)
                self.assertEqual(infer.call_count,3)

    def test_final_review_not_exhausted_by_overlapping_variations(self):
        candidates = [{'start':0, 'end':20+i, 'score':95} for i in range(12)]
        candidates += [{'start':100, 'end':120, 'score':90}, {'start':200, 'end':220, 'score':85}]
        self.assertEqual([c['start'] for c in distinct_shortlist(candidates,3)], [0,100,200])

    def test_real_sound_model_silence_and_tone(self):
        model = Sounds()
        silence = model.classify(np.zeros(32000, np.float32))
        self.assertEqual(silence[0]['label'], 'Silence')
        self.assertGreater(silence[0]['score'], .9)
        tone = model.classify(.3 * np.sin(2*np.pi*1000*np.arange(32000)/16000))
        self.assertIn('Beep, bleep', [x['label'] for x in tone])

    def test_overlap_word_ownership_and_absolute_subtitle_times(self):
        rows = [{'start': 3, 'end': 8, 'text': 'antes depois', 'words': [
            {'start': 3, 'end': 4, 'word': 'antes'}, {'start': 6, 'end': 8, 'word': ' depois'}]}]
        first = owned_segments(rows, 295, 0, 300, 610)
        second = owned_segments(rows, 295, 300, 600, 610)
        self.assertEqual(first[0]['text'], 'antes')
        self.assertEqual(second[0]['text'], 'depois')
        self.assertEqual(second[0]['start'], 301)
        self.assertEqual(second[0]['end'], 303)

    def test_scene_detection_and_denser_storyboard(self):
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder); stop = threading.Event()
            source = folder / 'cuts.mp4'
            run_ffmpeg(['-y','-f','lavfi','-i','color=red:s=160x90:r=6:d=3',
                '-f','lavfi','-i','color=blue:s=160x90:r=6:d=3',
                '-filter_complex','[0:v][1:v]concat=n=2:v=1:a=0[v]', '-map','[v]',str(source)], stop)
            cuts = scene_times(source, stop)
            self.assertTrue(any(abs(t-3)<.2 for t in cuts), cuts)
            paths, times = frames(source, 0, 6, folder, stop, cuts, True)
            self.assertTrue(paths[0].is_file())
            self.assertTrue(any(3<=t<3.5 for t in times))
        self.assertGreater(len(frame_times(0,60,[],True)), 3)
        self.assertTrue(all(0 <= t < 60 for t in frame_times(0,60,[],True)))

    def test_audio_signal_summary_preserves_uncertainty_and_times(self):
        events = [{'start':10,'end':15,'predictions':[{'label':'Music','score':.2}]},
                  {'start':20,'end':25,'predictions':[{'label':'Music','score':.8}]}]
        self.assertEqual(sound_summary(events,0,18), [{'label':'Music','score':.2,'at':10}])

    def test_checkpoint_resume_and_cancel_without_touching_original(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder); source = root/'silent.mp4'; stop = threading.Event()
            run_ffmpeg(['-y','-f','lavfi','-i','color=blue:s=160x90:r=6:d=6', str(source)], stop)
            before = source.read_bytes()
            cache = Cache(root/'cache')
            first = analyze(source, 6, {}, cache, stop, lambda _: None)
            with patch('clips.run_ffmpeg', side_effect=AssertionError('resume should use checkpoint')):
                self.assertEqual(analyze(source,6,{},cache,stop,lambda _: None), first)
            stop.set()
            with self.assertRaises(Cancelled): analyze(source,6,{},cache,stop,lambda _: None)
            self.assertEqual(before, source.read_bytes())


class ReferenceTests(unittest.TestCase):
    def test_references_age_provenance_offline_and_bad_hosts(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/'refs.csv'
            today = datetime.now(timezone.utc).date()
            def write(url):
                with path.open('w',encoding='utf-8',newline='') as stream:
                    writer=csv.writer(stream)
                    writer.writerow(['title','url','observed_at','genre','editing_notes'])
                    writer.writerow(['Exemplo',url,today.isoformat(),'games','Pausa antes da conclusão'])
                    writer.writerow(['Antigo',url,(today-timedelta(days=31)).isoformat(),'games',''])
            write('https://www.tiktok.com/@creator/video/123')
            feed=imported_references(path)
            self.assertEqual(len(feed['items']),1)
            self.assertIn('1 referência',feed['limitations'])
            with patch('trends.requests.get') as get:
                result=collect_trends({'trend_source':'Critérios gerais','trend_references':str(path)})
                get.assert_not_called()
                self.assertIn('Pausa antes', json.dumps(result))
            for url in ['https://tiktok.com.evil.test/v','http://instagram.com/p/1','https://secret@instagram.com/p/1']:
                write(url)
                with self.assertRaises(ValueError): imported_references(path)


if __name__ == '__main__': unittest.main()
