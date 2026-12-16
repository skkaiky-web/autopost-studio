import unittest,sys,json,threading
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from long_video import transcript_windows,plan_long_video
class LongVideoTests(unittest.TestCase):
    def test_large_transcript_all_rows_covered_and_bounded(self):
        rows=[{'start':i*10,'end':i*10+10,'text':str(i)+'x'*350} for i in range(600)]
        windows=list(transcript_windows(rows,60))
        self.assertGreater(len(windows),3)
        self.assertEqual({r['start'] for w in windows for r in w},{r['start'] for r in rows})
        self.assertTrue(all(len(json.dumps(w,ensure_ascii=False))<=20000 for w in windows))
        self.assertTrue(all(b[0]['start']<a[-1]['end'] for a,b in zip(windows,windows[1:])))
    def test_absolute_times_and_no_overlap(self):
        windows=[[{'start':0,'end':60,'text':'Primeiro'}],[{'start':40,'end':100,'text':'Segundo'}]]
        a={'start':10,'end':40,'title':'A','reason':'Completo'}
        b={'start':50,'end':80,'title':'B','reason':'Completo'}
        config={'count':1,'minimum':20,'maximum':60,'ollama_model':'qwen3:8b'}
        with patch('long_video.transcript_windows',return_value=iter(windows)),patch('clips.ollama',side_effect=[{}, {'clips':[a]}, {'ids':[0]}, {}, {'clips':[b]}, {'ids':[1,0]}]):
            result=plan_long_video([],100,config,{},threading.Event(),lambda _:None)
        self.assertEqual(result['clips'][0]['start'],50)
    def test_rejects_time_outside_window(self):
        config={'count':1,'minimum':20,'maximum':60,'ollama_model':'qwen3:8b'}
        with patch('clips.ollama',side_effect=[{}, {'clips':[{'start':0,'end':30,'title':'A','reason':'Completo'}]}]):
            with self.assertRaisesRegex(ValueError,'fora da parte'):
                plan_long_video([{'start':60,'end':100,'text':'Fim'}],100,config,{},threading.Event(),lambda _:None)
