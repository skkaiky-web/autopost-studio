import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from local_planner import candidates, choose, plan
from local_pipeline import Cache, selection_diagnostics
from local_inference import infer
from clips import Cancelled
from trends import google_trends, collect_trends, AccountYouTube, youtube_chart


class LocalPipelineTests(unittest.TestCase):
    def test_no_clips_diagnostic_distinguishes_rejection_from_missing_candidates(self):
        rejected = selection_diagnostics([{'accepted': False} for _ in range(73)])
        self.assertEqual(rejected['candidates'], 73)
        self.assertEqual(rejected['initial_approved'], 0)
        self.assertNotIn('durações', rejected['summary'])
        confirmed = selection_diagnostics([{'accepted': True}, {'stage': 'confirmation', 'accepted': False}])
        self.assertEqual(confirmed['initial_approved'], 1)
        self.assertEqual(confirmed['confirmation_reviewed'], 1)
        self.assertEqual(confirmed['confirmation_approved'], 0)
        empty = selection_diagnostics([{'candidates': 0}])
        self.assertIn('durações', empty['summary'])

    def test_candidates_group_complete_sentences(self):
        segments = [{'start':0,'end':3,'text':'Primeira.'}, {'start':4,'end':8,'text':'Segunda.'}]
        result = candidates(segments,0,9,5,9)
        self.assertEqual(len(result),1)
        self.assertEqual((result[0]['start'],result[0]['end']),(0,8))
        self.assertIn('Segunda',result[0]['text'])

    def test_visual_candidates_bounded_for_long_input(self):
        rows = candidates([], 120, 421, 20, 60)
        self.assertTrue(rows)
        self.assertTrue(all(120 <= r['start'] < r['end'] <= 421 and 20 <= r['end']-r['start'] <= 60 for r in rows))

    def test_sparse_speech_does_not_disable_visual_selection(self):
        rows = candidates([{'start':17.4,'end':19.3,'text':'Fala curta.'}],0,35,10,30,True)
        self.assertTrue(rows)
        self.assertTrue(any(r['start']<=17.4 and r['end']>=19.3 and r['text'] for r in rows))
        self.assertTrue(all(10<=r['end']-r['start']<=30 for r in rows))

    def test_ids_define_times_and_reject_unknown_duplicate(self):
        pool = [{'id':0,'start':10,'end':30,'kind':'fala'}]
        selection = {'id':0,'score':80,'title':'Título','caption':'Legenda','reason':'Completo','start':999}
        self.assertEqual(choose({'selections':[selection]},pool,2)[0]['start'],10)
        for rows in [[{**selection,'id':10}], [selection,selection], [{**selection,'score':float('nan')}]]:
            with self.assertRaises(ValueError): choose({'selections':rows},pool,2)

    def test_resume_avoids_repeating_model_inference(self):
        config = {'minimum':5,'maximum':10,'count':1,'ollama_model':'test','vision':False}
        response = {'selections':[{'id':0,'score':80,'title':'T','caption':'C','reason':'R'}]}
        with tempfile.TemporaryDirectory() as temp:
            cache=Cache(Path(temp))
            with patch('local_planner.infer',return_value=response) as model:
                first=plan(Path('unused'),10,[],config,{},cache,threading.Event(),lambda _:None)
                self.assertEqual(model.call_count,1)
                second=plan(Path('unused'),10,[],config,{},cache,threading.Event(),lambda _:None)
                self.assertEqual(model.call_count,1)
                self.assertEqual(first,second)

    def test_local_inference_stream_and_schema(self):
        response=Mock()
        response.iter_lines.return_value=[json.dumps({'message':{'content':'{"ok":true}'}}).encode(), b'{"done":true}']
        response.__enter__=Mock(return_value=response); response.__exit__=Mock()
        with patch('local_inference.requests.post',return_value=response) as post:
            self.assertEqual(infer('test','local',threading.Event(),{'type':'object'}),{'ok':True})
            self.assertEqual(post.call_args.args[0],'http://127.0.0.1:11434/api/chat')
            self.assertEqual(post.call_args.kwargs['json']['options']['num_ctx'],8192)

    def test_cancel_and_cloud_name_rejected_before_network(self):
        stop=threading.Event(); stop.set()
        with patch('local_inference.requests.post') as post:
            with self.assertRaises(Cancelled): infer('x','local',stop)
            with self.assertRaises(ValueError): infer('x','local-cloud',threading.Event())
            post.assert_not_called()

    def test_google_feed_and_failure_isolation(self):
        http=Mock(); http.get.return_value.content=b'<rss><channel><item><title>Assunto</title><pubDate>date</pubDate></item></channel></rss>'
        data=google_trends('BR',http)
        self.assertEqual(data['items'][0]['title'],'Assunto')
        with patch('trends.google_trends',side_effect=ValueError('secret')), patch('trends.youtube_chart',return_value={'sources':[], 'mode':'YT'}):
            result=collect_trends({'trend_source':'Google Trends + YouTube','youtube_key':'secret'})
            self.assertEqual(len(result['feeds']),1)
            self.assertEqual(len(result['warnings']),1)
            self.assertNotIn('secret',json.dumps(result))

    def test_no_source_no_network(self):
        with patch('trends.requests.get') as get:
            result=collect_trends({'trend_source':'Critérios gerais'})
            get.assert_not_called()
            self.assertEqual(result['feeds'],[])

    def test_reject_xml_entities_and_invalid_region(self):
        http=Mock(); http.get.return_value.content=b'<!DOCTYPE x><rss />'
        with self.assertRaises(ValueError): google_trends('BR',http)
        with self.assertRaises(ValueError): google_trends('../',http)

    def test_account_token_only_goes_to_youtube_without_redirects(self):
        connection=Mock()
        connection.accounts.return_value={'youtube':{'id':'channel'}}
        connection.access.return_value='test-token'
        http=AccountYouTube(connection)
        with patch('trends.requests.get') as get:
            with self.assertRaises(ValueError): http.get('https://example.com/youtube/v3/videos')
            get.assert_not_called()
            http.get('https://www.googleapis.com/youtube/v3/videos',timeout=1)
            self.assertEqual(get.call_args.kwargs['headers']['Authorization'],'Bearer test-token')
            self.assertFalse(get.call_args.kwargs['allow_redirects'])

    def test_active_source_has_no_cloud_model_endpoints_or_imports(self):
        root=Path(__file__).resolve().parents[1]/'src'
        source='\n'.join(p.read_text(encoding='utf-8') for p in root.glob('*.py'))
        for blocked in ['generativelanguage.googleapis.com','from gemini_oauth import','from cloud_video import','class Gemini:']:
            self.assertNotIn(blocked,source)

if __name__=='__main__': unittest.main()
