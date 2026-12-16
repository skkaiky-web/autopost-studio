# AutoPost Studio

Aplicativo para Windows que transforma vídeos longos em cortes para redes sociais. A interface em Python reúne edição, legendas e uma fila de publicação com revisão manual.

## Um exemplo de uso

Imagine que você preparou dez cortes, corrigiu os títulos e mudou a ordem de publicação. Ao abrir o mesmo ZIP novamente, você quer manter esse trabalho. O AutoPost Studio identifica duplicatas e preserva os títulos editados e a ordem da fila.

1. Abra um vídeo local ou importe cortes em MP4 ou em um ZIP compatível com [SupoClip](https://github.com/FujiwaraChoki/supoclip/tree/8aef4bc108d45bb01fe866db5a2cedccc30d1578).
2. Revise os trechos sugeridos, o enquadramento e as legendas.
3. Ajuste os títulos e organize a fila. Para publicar, configure as integrações e autorize as contas de destino.

## Como o projeto funciona

| Componente | Implementação |
| --- | --- |
| [Interface](src/app.py) e [editor](src/editor_ui.py) | Python e Tkinter para revisar os cortes antes da publicação |
| [Análise de mídia](src/media_analysis.py) e [enquadramento](src/reframe.py) | YAMNet para eventos de áudio e YuNet para detectar rostos |
| [Legendas](src/subtitles.py) | Transcrição com Whisper e preparação das legendas |
| [Fila](src/core.py) e [importação](src/supoclip.py) | Persistência local em SQLite e controle de duplicatas |
| [Credenciais](src/vault.py) e [integrações](server/cloudflare) | Proteção local com DPAPI do Windows e serviço auxiliar para OAuth |

## Executar no Windows

Use Python 3.12 de 64 bits com Tcl/Tk. Na raiz do projeto, execute no PowerShell

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-lock.txt
.\setup-yamnet.ps1
.\.venv\Scripts\python.exe src\app.py
```

O [script de instalação do YAMNet](setup-yamnet.ps1) baixa os arquivos do modelo e confere os hashes SHA-256. Consulte a [origem dos arquivos](yamnet-provenance.json) e a [licença do YuNet](third_party/yunet/LICENSE-yunet). Recursos de transcrição podem baixar modelos no primeiro uso. A inferência opcional via Ollama requer um servidor local e modelos instalados.

Esta versão de portfólio contém o código-fonte. Credenciais, sessões, vídeos pessoais e configurações de produção ficam fora do repositório. As integrações externas dependem de credenciais próprias e das permissões de cada plataforma. O serviço Cloudflare inclui um [exemplo de configuração](server/cloudflare/wrangler.example.jsonc).

## Testes

Para executar a [suíte Python](tests) e os [testes do Worker](server/cloudflare/test), use o ambiente acima e Node.js 24 com npm.

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
Push-Location server\cloudflare
npm.cmd ci --ignore-scripts
npm.cmd test
Pop-Location
```

Os testes usam dados de exemplo e simulações das integrações. Eles permitem verificar a lógica sem publicar conteúdo em contas reais.
