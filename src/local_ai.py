"""Start an already installed local Ollama without opening a console."""
import os
from pathlib import Path
import shutil
import subprocess
import time
import requests

URL = 'http://127.0.0.1:11434'

def ensure_local_model(model, stop, report):
    if not model.strip() or 'cloud' in model.lower():
        raise ValueError('Selecione um modelo local do Ollama, sem sufixo cloud.')
    def models():
        response = requests.get(URL + '/api/tags', timeout=(3, 10))
        response.raise_for_status()
        return {item['name'] for item in response.json().get('models', [])}
    try:
        names = models()
    except requests.ConnectionError:
        installed = Path(os.environ.get('LOCALAPPDATA', '')) / 'Programs/Ollama/ollama.exe'
        executable = str(installed) if installed.is_file() else shutil.which('ollama')
        if not executable:
            raise RuntimeError('Ollama não encontrado. Instale pelo site ollama.com e baixe o modelo ' + model + '.') from None
        report('Iniciando a IA local…')
        env = dict(os.environ, OLLAMA_HOST='127.0.0.1:11434')
        subprocess.Popen([executable, 'serve'], env=env, stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
        deadline = time.monotonic() + 30
        while True:
            if stop.wait(.5):
                from clips import Cancelled
                raise Cancelled('Preparação cancelada.')
            try:
                names = models()
                break
            except (requests.ConnectionError, requests.Timeout):
                if time.monotonic() >= deadline:
                    raise RuntimeError('Não foi possível iniciar o Ollama. Abra o Ollama e tente novamente.') from None
    except requests.RequestException:
        raise RuntimeError('O Ollama não respondeu. Abra o Ollama e tente novamente.') from None
    if model not in names and model + ':latest' not in names:
        raise ValueError('Falta baixar o modelo local. No terminal, execute: ollama pull ' + model)
    return names
