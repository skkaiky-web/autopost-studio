import threading, unittest, sys
from pathlib import Path
from unittest.mock import patch, Mock
import requests
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from local_ai import ensure_local_model
class LocalAITests(unittest.TestCase):
    def test_starts_installed_service_and_retries(self):
        response=Mock(); response.json.return_value={'models':[{'name':'qwen3:8b'}]}
        with patch('local_ai.requests.get',side_effect=[requests.ConnectionError(),requests.Timeout(),response]), patch('local_ai.Path.is_file',return_value=True), patch('local_ai.subprocess.Popen') as launch:
            ensure_local_model('qwen3:8b',threading.Event(),lambda _:None)
            self.assertEqual(launch.call_args.args[0][-1],'serve')
            self.assertEqual(launch.call_args.kwargs['env']['OLLAMA_HOST'],'127.0.0.1:11434')
    def test_missing_installation_has_actionable_error(self):
        with patch('local_ai.requests.get',side_effect=requests.ConnectionError()), patch('local_ai.Path.is_file',return_value=False), patch('local_ai.shutil.which',return_value=None):
            with self.assertRaisesRegex(RuntimeError,'Instale'):
                ensure_local_model('qwen3:8b',threading.Event(),lambda _:None)
    def test_rejects_cloud_before_connecting(self):
        with patch('local_ai.requests.get') as get:
            with self.assertRaises(ValueError):
                ensure_local_model('qwen3:cloud',threading.Event(),lambda _:None)
            get.assert_not_called()
