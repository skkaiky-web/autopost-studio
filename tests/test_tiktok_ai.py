import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
import tiktok_ai
from clips import Cancelled
from core import digest


class TikTokAITests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root/'video.mp4'
        self.source.write_bytes(b'fixture')
        self.record = {'source':str(self.source),'fingerprint':digest(self.source),'caption':'Original'}
        self.mocks = {}
        for name in ('ensure_local_model','check_vision','release','generate','transcribe','has_audio'):
            self.mocks[name] = self.enterContext(patch.object(tiktok_ai,name))
        self.mocks['ensure_local_model'].return_value = {'qwen3-vl:4b-instruct','qwen3:8b'}
        self.mocks['generate'].return_value = {'title':'Uma ponte estreita no caminho','caption':'O personagem atravessa uma ponte de madeira.'}
        self.mocks['has_audio'].return_value = True
        self.mocks['transcribe'].return_value = [{'start':0,'end':1,'text':'Olha essa ponte'}]

    def run_ai(self, record=None, stop=None):
        return tiktok_ai.generate_caption(record or self.record,30,self.root,{},stop or threading.Event(),lambda _:None)

    def test_uses_actual_video_speech_and_images_and_returns_only_copy(self):
        result = self.run_ai()
        self.assertEqual(set(result),{'title','text'})
        self.assertEqual(result['text'],'Uma ponte estreita no caminho\n\nO personagem atravessa uma ponte de madeira.')
        args,kwargs = self.mocks['generate'].call_args
        self.assertEqual(args[0],self.source)
        self.assertEqual(args[2],self.mocks['transcribe'].return_value)
        self.assertTrue(args[3]['vision'])
        self.assertEqual(args[3]['title_model'],'qwen3:8b')
        self.assertEqual(self.record['caption'],'Original')
        self.assertEqual(self.source.read_bytes(),b'fixture')
        self.assertEqual(self.mocks['release'].call_count,2)

    def test_cached_transcript_avoids_retranscribing_and_retry_avoids_titles(self):
        self.run_ai()
        self.run_ai({**self.record,'ai_used_titles':['Uma ponte estreita no caminho']})
        self.assertEqual(self.mocks['transcribe'].call_count,1)
        self.assertEqual(self.mocks['generate'].call_args.kwargs['used'],['Uma ponte estreita no caminho'])

    def test_silent_video_uses_images_without_failing_transcription(self):
        self.mocks['has_audio'].return_value = False
        self.run_ai()
        self.mocks['transcribe'].assert_not_called()
        self.assertEqual(self.mocks['generate'].call_args.args[2],[])

    def test_changed_source_or_cancel_never_start_inference(self):
        self.source.write_bytes(b'changed')
        with self.assertRaises(ValueError): self.run_ai()
        stop = threading.Event(); stop.set()
        with self.assertRaises(Cancelled): self.run_ai(stop=stop)
        self.mocks['generate'].assert_not_called()
        self.mocks['ensure_local_model'].assert_not_called()

    def test_failure_releases_models_and_preserves_copy(self):
        self.mocks['generate'].side_effect = RuntimeError('offline')
        with self.assertRaises(RuntimeError): self.run_ai()
        self.assertEqual(self.mocks['release'].call_count,2)
        self.assertEqual(self.record['caption'],'Original')

    def test_output_limit_is_measured_in_utf16(self):
        self.mocks['generate'].return_value = {'title':'Uma ponte estreita no caminho','caption':'😀'*1100}
        with self.assertRaisesRegex(ValueError,'limite'): self.run_ai()
