"""Editor page for AutoPost Studio. Network/rendering run off the Tk thread."""
import json
import os
import sys
import re
from pathlib import Path
import threading
import tkinter as tk
from tkinter import filedialog, messagebox
import webbrowser
import customtkinter as ctk
from clips import create_clips, load_project, promote, Cancelled
from subtitles import MODES
from trends import CATEGORIES, SOURCES, collect_trends, AccountYouTube
from highlights import STYLES

class Editor:
    def __init__(self, app, page, data):
        self.app, self.data = app, data
        self.stop = threading.Event()
        self.running = False
        self.project = None
        saved = {}
        try:
            saved = json.loads((data / 'editor-settings.json').read_text(encoding='utf-8'))
        except (OSError, ValueError):
            pass
        defaults = {'video': '', 'output': str(data / 'Cortes'), 'provider': 'Imagem e fala (local)',
                    'ollama_model': 'qwen3-vl:4b-instruct', 'whisper_model': 'base',
                    'trend_query': '', 'trend_references': '', 'youtube_key': '', 'region': 'BR', 'category': 'Seleção do YouTube',
                    'trend_source': 'Google Trends (RSS)', 'layout': 'Vertical sem recortar', 'subtitles': 'Idioma original',
                    'target_language': 'Português (Brasil)', 'caption_style': 'Clássica', 'count': '12', 'quantity_mode': 'Automática',
                    'selection_style': 'Gameplay: ação e reações', 'minimum': '20', 'maximum': '60', 'brief': ''}
        if saved.get('provider') not in ('Imagem e fala (local)', 'Somente fala (local)'):
            saved['provider'] = 'Imagem e fala (local)'
            saved['ollama_model'] = 'qwen3-vl:4b-instruct'
        if saved.get('trend_source') not in SOURCES:
            saved['trend_source'] = 'Google Trends (RSS)'
        self.v = {k: tk.StringVar(value=saved.get(k, default) if 'key' not in k else '') for k, default in defaults.items()}
        self.burn = tk.BooleanVar(value=saved.get('burn_subtitles', True))
        tabs = ctk.CTkTabview(page, fg_color='#141e30')
        tabs.pack(fill='both', expand=True)
        self.tabs = tabs
        tabs.add('Criar cortes')
        tabs.add('Revisar e publicar')
        form = ctk.CTkScrollableFrame(tabs.tab('Criar cortes'), fg_color='transparent')
        form.pack(fill='both', expand=True)
        form.grid_columnconfigure(1, weight=1)
        row = 0
        def field(label, key, choices=None, browse=None, secret=False):
            nonlocal row
            app.label(form, label, 12, '#91a0b8').grid(row=row, column=0, sticky='w', padx=10, pady=6)
            if choices:
                widget = ctk.CTkOptionMenu(form, values=choices, variable=self.v[key], width=260)
            else:
                widget = ctk.CTkEntry(form, textvariable=self.v[key], height=32, show='•' if secret else '')
            widget.grid(row=row, column=1, sticky='ew', padx=10, pady=6)
            if browse:
                app.button(form, 'Escolher', lambda: self.pick(key, browse), True, width=85).grid(row=row, column=2, padx=8)
            row += 1
        field('Vídeo original', 'video', browse='file')
        field('Pasta dos projetos', 'output', browse='folder')
        field('Análise do conteúdo', 'provider', ['Imagem e fala (local)', 'Somente fala (local)'])
        field('Modelo instalado no Ollama', 'ollama_model')
        field('Whisper local • baixa no primeiro uso', 'whisper_model', ['tiny', 'base', 'small', 'medium', 'large-v3'])
        field('Fonte de tendências', 'trend_source', SOURCES)
        field('Tema para buscar no YouTube (opcional)', 'trend_query')
        field('Chave YouTube • opcional com conta conectada', 'youtube_key', secret=True)
        field('País do ranking (BR, PT, US…)', 'region')
        field('Categoria do ranking', 'category', list(CATEGORIES))
        app.label(form, 'YouTube: ranking limitado a música, filmes e games; não mede estilos de edição.\nGoogle Trends: assuntos em buscas, sem login. Fontes e datas ficam salvas no projeto.', 11, '#91a0b8', justify='left', wraplength=620).grid(row=row, column=0, columnspan=3, sticky='w', padx=10, pady=8)
        row += 1
        field('O que procurar nos cortes', 'selection_style', STYLES)
        field('Quantidade de cortes', 'quantity_mode', ['Automática', 'Limite manual'])
        field('Limite manual (1–50)', 'count')
        app.label(form, 'Automática: até 1 corte por 10 minutos do original, no máximo 30.\nSomente momentos aprovados são exportados; a meta não é preenchida com cenas fracas.', 11, '#91a0b8', justify='left').grid(row=row, column=0, columnspan=3, sticky='w', padx=10, pady=8)
        row += 1
        field('Duração mínima (segundos)', 'minimum')
        field('Duração máxima (segundos)', 'maximum')
        field('Enquadramento', 'layout', ['Vertical sem recortar', 'Original', 'Vertical recorte central',
                                          'Vertical seguindo rosto', 'Quadrado sem recortar'])
        field('Legendas automáticas', 'subtitles', MODES)
        field('Idioma da tradução', 'target_language')
        field('Estilo da legenda no vídeo', 'caption_style', ['Clássica', 'Palavra em destaque', 'Alto contraste'])
        ctk.CTkCheckBox(form, text='Gravar legendas no vídeo (além dos arquivos SRT)', variable=self.burn).grid(row=row, column=0, columnspan=3, sticky='w', padx=10, pady=8)
        row += 1
        field('Orientação editorial (opcional)', 'brief')
        app.label(form, 'Imagem, fala, sons e tradução são analisados no PC. Seu vídeo não é enviado à IA online.\nCenas orientam a amostragem visual; os sons classificados são previsões. Revise os cortes.\nVídeos longos: processamento em blocos de 5 minutos, com retomada automática.\nTendências consultam fontes públicas e referências importadas na aba Tendências.', 11, '#91a0b8', justify='left', wraplength=760).grid(row=row, column=0, columnspan=3, sticky='w', padx=10, pady=8)
        row += 1
        actions = ctk.CTkFrame(form, fg_color='transparent')
        actions.grid(row=row, column=0, columnspan=3, sticky='ew', padx=10, pady=15)
        self.start_button = app.button(actions, 'Analisar e gerar cortes', self.start, width=190)
        self.start_button.pack(side='left')
        app.button(actions, 'Cancelar', self.stop.set, True, width=85).pack(side='left', padx=8)
        app.button(actions, 'Preparar IA • 3,3 GB', self.prepare_local, True, width=150).pack(side='right', padx=5)
        app.button(actions, 'Ajuda IA local', self.local_help, True, width=120).pack(side='right')
        tabs.add('Tendências')
        panel = tabs.tab('Tendências')
        app.label(panel, 'Fontes de tendências', 22).pack(anchor='w', padx=12, pady=12)
        app.label(panel, 'Use a fonte, país e tema definidos em Criar cortes. A coleta não envia seu vídeo.\nTikTok e Instagram ainda não têm coleta automática nesta edição.', 12, '#91a0b8', justify='left').pack(anchor='w', padx=12)
        app.button(panel, 'Atualizar fontes', self.refresh_trends, width=160).pack(anchor='w', padx=12, pady=12)
        app.button(panel, 'Abrir TikTok Creative Center', lambda: webbrowser.open('https://ads.tiktok.com/creative/creativeCenter/trends'), True, width=225).pack(anchor='w', padx=12)
        references = ctk.CTkFrame(panel, fg_color='transparent')
        references.pack(fill='x', padx=12, pady=8)
        app.button(references, 'Importar referências CSV', self.import_references, True, width=190).pack(side='left')
        app.button(references, 'Salvar modelo CSV', self.reference_template, True, width=160).pack(side='left', padx=6)
        app.button(references, 'Remover referências', lambda: self.v['trend_references'].set(''), True, width=160).pack(side='left')
        ctk.CTkLabel(panel, textvariable=self.v['trend_references'], wraplength=700).pack(anchor='w', padx=12)
        self.trend_details = ctk.CTkTextbox(panel, fg_color='#0b1120')
        self.trend_details.pack(fill='both', expand=True, padx=12, pady=12)
        review = tabs.tab('Revisar e publicar')
        self.tree = app.table(review, ('Corte', 'Trecho original', 'Duração'), (410, 200, 100))
        self.tree.master.pack(fill='both', expand=True, pady=(0, 10))
        self.tree.bind('<<TreeviewSelect>>', self.detail)
        self.details = ctk.CTkTextbox(review, height=150, fg_color='#0b1120')
        self.details.pack(fill='x', pady=8)
        controls = ctk.CTkFrame(review, fg_color='transparent')
        controls.pack(fill='x', pady=10)
        app.button(controls, 'Abrir vídeo', self.preview, True, width=95).pack(side='left')
        app.button(controls, 'Abrir projeto', self.open_project, True, width=100).pack(side='left', padx=6)
        app.button(controls, 'Importar SupoClip', self.import_supoclip, True, width=128).pack(side='left', padx=4)
        app.button(controls, 'Ver fontes', self.sources, True, width=90).pack(side='left')
        app.button(controls, 'Adicionar seleção à fila', self.enqueue, width=190).pack(side='right')
        title_controls = ctk.CTkFrame(review, fg_color='transparent')
        title_controls.pack(fill='x', pady=(0, 8))
        app.button(title_controls, 'Gerar títulos com IA', self.retitle, True, width=165).pack(side='left')
        app.button(title_controls, 'Editar título e descrição', self.edit_text, True, width=190).pack(side='left', padx=6)
        app.button(title_controls, 'Cancelar geração', self.stop.set, True, width=140).pack(side='left')
        app.label(review, 'Selecione os cortes com Ctrl ou Shift. Confira vídeo, contexto e tradução antes de aprovar.\nAs publicações só começam pelo botão Iniciar automação na fila.', 11, '#91a0b8', justify='left').pack(anchor='w')

    def pick(self, key, kind):
        if self.running:
            return
        value = filedialog.askdirectory() if kind == 'folder' else filedialog.askopenfilename(filetypes=[('Vídeos', '*.mp4 *.mov *.mkv *.webm *.avi *.m4v')])
        if value:
            self.v[key].set(value)

    def import_references(self):
        if self.app.busy:
            return
        path = filedialog.askopenfilename(title='Referências observadas no TikTok ou Instagram', filetypes=[('Referências CSV', '*.csv')])
        if path:
            try:
                from trends import imported_references
                imported_references(path)
                self.v['trend_references'].set(path)
                self.refresh_trends()
            except (ValueError, OSError) as exc:
                messagebox.showerror('Referências inválidas', str(exc))

    def reference_template(self):
        path = filedialog.asksaveasfilename(title='Modelo de referências', defaultextension='.csv', initialfile='referencias.csv')
        if path:
            Path(path).write_text('title,url,observed_at,genre,editing_notes\n', encoding='utf-8-sig')
            messagebox.showinfo('Modelo salvo', 'Preencha uma linha por referência: título, link HTTPS do TikTok ou Instagram, data AAAA-MM-DD, gênero e notas sobre a edição.\nSão observações suas, não um ranking automático. Apenas os últimos 30 dias serão usados.')

    def local_help(self):
        messagebox.showinfo('IA local', 'Modelo recomendado: qwen3-vl:4b-instruct, cerca de 3,3 GB.\nUse Preparar IA para baixar ou verificar. Ollama deve estar instalado.\nWhisper transcreve no CPU para deixar a GPU livre para a visão.\nDepois de baixar os modelos, a edição funciona sem internet. Tendências exigem internet.\nImagens são amostradas e não garantem detectar ações rápidas; traduções precisam de revisão.')

    def prepare_local(self):
        if self.app.busy:
            return
        from local_inference import install_model
        self.stop.clear()
        self.running = True
        self.app.set_busy(True)
        self.start_button.configure(state='disabled')
        def worker():
            try:
                install_model(self.stop, lambda text: self.app.events.put(('status', text)))
                self.app.events.put(('status', 'Qwen3-VL 4B pronto para análise local.'))
            except Exception as exc:
                self.app.events.put(('error', str(exc)))
            finally:
                self.app.events.put(('clips_done', None))
        threading.Thread(target=worker, daemon=True).start()

    def refresh_trends(self):
        if self.app.busy:
            return
        config = {k: v.get().strip() for k, v in self.v.items()}
        config['category'] = CATEGORIES[config['category']]
        self.running = True
        self.app.set_busy(True)
        def worker():
            try:
                if 'YouTube' in config['trend_source'] and not config['youtube_key']:
                    config['youtube_http'] = AccountYouTube(self.app.make_connection())
                data = collect_trends(config, lambda text: self.app.events.put(('status', text)))
                self.app.events.put(('trends_ready', data))
            except Exception as exc:
                self.app.events.put(('error', str(exc)))
            finally:
                self.app.events.put(('clips_done', None))
        threading.Thread(target=worker, daemon=True).start()

    def trends_ready(self, data):
        self.trend_details.delete('1.0', 'end')
        lines = [data['mode'], data['summary'], *data.get('warnings', [])]
        for feed in data.get('feeds', []):
            lines.extend(['', feed['mode'], 'Consultado em: ' + feed.get('checked_at', ''), feed['limitations']])
            for item in feed.get('items', []) + feed.get('videos', []):
                lines.append('• ' + item['title'] + ' | ' + str(item.get('published_at', '')))
                if item.get('url'):
                    lines.append(item['url'])
            for source in feed.get('sources', []):
                lines.append(source['uri'])
        self.trend_details.insert('end', '\n'.join(lines))
        self.app.status.configure(text='Fontes atualizadas. Confira a cobertura e a data de cada resultado.')

    def start(self):
        if self.app.busy:
            messagebox.showinfo('Aguarde', 'Pause a automação atual antes de gerar cortes.')
            return
        config = {k: v.get().strip() for k, v in self.v.items()}
        try:
            for key in ['count', 'minimum', 'maximum']:
                config[key] = int(config[key])
            if not 1 <= config['count'] <= 50 or not 5 <= config['minimum'] <= config['maximum'] <= 180:
                raise ValueError('Use de 1 a 50 cortes e duração de 5 a 180 segundos.')
            if not Path(config['video']).is_file() or not config['output']:
                raise ValueError('Selecione o vídeo original e a pasta dos projetos.')
            config.update(vision=config['provider'] == 'Imagem e fala (local)', burn_subtitles=self.burn.get(),
                          model_cache=str(self.data / 'models'), category=CATEGORIES[config['category']], region=config['region'].upper())
            if config['selection_style'] != 'Falas e explicações' and not config['vision']:
                raise ValueError('Para procurar acontecimentos visuais, escolha Imagem e fala (local). Para analisar só a fala, use Falas e explicações.')
            if config['subtitles'] in {'Original + tradução', 'Somente tradução'} and not config['target_language']:
                raise ValueError('Informe o idioma da tradução.')
        except (ValueError, KeyError) as exc:
            messagebox.showerror('Verifique a configuração', str(exc))
            return
        safe = {k: v.get() for k, v in self.v.items() if 'key' not in k}
        safe['burn_subtitles'] = self.burn.get()
        (self.data / 'editor-settings.json').write_text(json.dumps(safe, ensure_ascii=False, indent=2), encoding='utf-8')
        self.running = True
        self.stop.clear()
        self.app.set_busy(True)
        self.start_button.configure(state='disabled')
        self.app.status.configure(text='Preparando análise do vídeo…')
        def worker():
            try:
                if 'YouTube' in config['trend_source'] and not config['youtube_key']:
                    config['youtube_http'] = AccountYouTube(self.app.make_connection())
                result = create_clips(config, self.stop, lambda text: self.app.events.put(('status', text)))
                self.app.events.put(('clips_ready', result))
            except Cancelled as exc:
                self.app.events.put(('status', str(exc)))
            except Exception as exc:
                text = str(exc)
                for secret in (config['youtube_key'],):
                    if secret:
                        text = text.replace(secret, '[chave protegida]')
                self.app.events.put(('error', text))
            finally:
                self.app.events.put(('clips_done', None))
        threading.Thread(target=worker, daemon=True).start()

    def done(self):
        self.running = False
        self.start_button.configure(state='normal')
        self.app.set_busy(False)

    def ready(self, result):
        self.project = result
        self.tree.delete(*self.tree.get_children())
        for index, c in enumerate(result[1]['clips']):
            source_time = 'Exportado do SupoClip' if result[1].get('origin') == 'supoclip' else f"{c['start']:.1f}s — {c['end']:.1f}s"
            self.tree.insert('', 'end', iid=str(index), values=(c['title'], source_time, f"{c['end']-c['start']:.1f}s"))
        self.tabs.set('Revisar e publicar')
        self.app.status.configure(text='Cortes prontos para revisão. Nenhum vídeo foi adicionado à publicação automaticamente.')
        if result[1].get('warnings'):
            messagebox.showinfo('Observações da análise', '\n'.join(result[1]['warnings']))

    def detail(self, _=None):
        if self.project and self.tree.selection():
            clip = self.project[1]['clips'][int(self.tree.selection()[0])]
            text = clip['reason'] + '\n\nTexto sugerido: ' + clip['caption']
            if clip.get('title_notice'):
                text = clip['title_notice'] + '\n\n' + text
            evidence = clip.get('highlight_evidence')
            if evidence:
                relative = max(0, evidence['event_at'] - clip['start'])
                text = f"Momento indicado pela IA: {relative:.1f}s do corte. Pontuação: {clip.get('score', 0)}/100. Confira a evidência no vídeo.\n\n" + text
            for cue in clip.get('subtitles', []):
                text += '\n' + cue['text'] + ('\n↳ ' + cue['translated'] if 'translated' in cue else '')
            self.details.delete('1.0', 'end')
            self.details.insert('end', text)

    def preview(self):
        if self.project and self.tree.selection():
            os.startfile(self.project[1]['clips'][int(self.tree.selection()[0])]['file'])

    def edit_text(self):
        if self.app.busy or not self.project or not self.tree.selection():
            return
        index = int(self.tree.selection()[0])
        folder, manifest = self.project
        clip = manifest['clips'][index]
        dialog = ctk.CTkToplevel(self.app)
        dialog.title('Título e descrição do corte')
        dialog.geometry('640x350')
        dialog.transient(self.app)
        dialog.grab_set()
        self.app.label(dialog, 'Título • até 100 caracteres', 14).pack(anchor='w', padx=20, pady=(20, 6))
        title = ctk.CTkEntry(dialog)
        title.pack(fill='x', padx=20)
        title.insert(0, clip['title'])
        self.app.label(dialog, 'Descrição da publicação', 14).pack(anchor='w', padx=20, pady=(14, 6))
        caption = ctk.CTkTextbox(dialog, height=130)
        caption.pack(fill='both', expand=True, padx=20)
        caption.insert('1.0', clip['caption'])
        def save():
            try:
                from clip_titles import save_text
                save_text(folder, manifest, index, title.get(), caption.get('1.0', 'end').strip())
                self.tree.set(str(index), 'Corte', manifest['clips'][index]['title'])
                self.detail()
                dialog.destroy()
            except (ValueError, OSError) as exc:
                messagebox.showerror('Não foi possível salvar', str(exc), parent=dialog)
        self.app.button(dialog, 'Salvar', save, width=120).pack(pady=14)

    def retitle(self):
        if self.app.busy or not self.project:
            return
        indices = [int(i) for i in self.tree.selection()]
        if not indices:
            messagebox.showinfo('Selecione os cortes', 'Selecione os cortes para gerar novos títulos. Use Ctrl ou Shift para escolher vários.')
            return
        folder, manifest = self.project
        model = self.v['ollama_model'].get().strip()
        self.stop.clear()
        self.running = True
        self.app.set_busy(True)
        self.start_button.configure(state='disabled')
        def worker():
            try:
                from clip_titles import retitle_project
                retitle_project(folder, manifest, indices, model, self.stop,
                                lambda text: self.app.events.put(('status', text)))
            except Cancelled as exc:
                self.app.events.put(('status', str(exc)))
            except Exception as exc:
                self.app.events.put(('error', str(exc)))
            finally:
                # Includes completed titles after partial cancellation/failure.
                self.app.events.put(('clips_ready', (folder, manifest)))
                self.app.events.put(('clips_done', None))
        threading.Thread(target=worker, daemon=True).start()

    def open_project(self):
        if self.app.busy:
            return
        path = filedialog.askopenfilename(title='Abrir projeto de cortes', filetypes=[('Projeto AutoPost', 'project.json')])
        if not path:
            return
        try:
            self.ready(load_project(path))
        except (ValueError, OSError, KeyError, TypeError) as exc:
            messagebox.showerror('Projeto inválido', str(exc))

    def import_supoclip(self):
        if self.app.busy:
            return
        output = self.v['output'].get().strip()
        if not output:
            messagebox.showinfo('Pasta dos projetos', 'Escolha a pasta dos projetos em Criar cortes.')
            return
        archive = filedialog.askopenfilename(title='Importar cortes exportados do SupoClip',
                                             filetypes=[('Cortes do SupoClip', '*.zip')])
        if not archive:
            return
        self.running = True
        self.stop.clear()
        self.app.set_busy(True)
        self.start_button.configure(state='disabled')
        def worker():
            from supoclip import import_archive
            try:
                result = import_archive(archive, output, self.stop, lambda msg: self.app.events.put(('status', msg)))
                self.app.events.put(('clips_ready', result))
            except Cancelled as exc:
                self.app.events.put(('status', str(exc)))
            except Exception as exc:
                self.app.events.put(('error', f'Não foi possível importar o ZIP: {exc}'))
            finally:
                self.app.events.put(('clips_done', None))
        threading.Thread(target=worker, daemon=True).start()

    def sources(self):
        if not self.project:
            return
        trends = self.project[1].get('trends', {})
        self.details.delete('1.0', 'end')
        self.details.insert('end', json.dumps(trends, ensure_ascii=False, indent=2))

    def enqueue(self):
        if self.app.busy:
            messagebox.showinfo('Pause antes de aprovar', 'Pause a automação para adicionar os cortes revisados à fila.')
            return
        if not self.project or not self.tree.selection():
            messagebox.showinfo('Selecione os cortes', 'Escolha os cortes que deseja adicionar à fila.')
            return
        destination = self.app.vars['source'].get().strip()
        if not destination:
            messagebox.showinfo('Configure a fila', 'Escolha a pasta de origem na página Fila de publicação.')
            return
        try:
            outputs = promote(*self.project, [int(i) for i in self.tree.selection()], destination)
            self.app.status.configure(text=f'{len(outputs)} corte(s) adicionado(s). Use Iniciar automação na fila para publicar.')
        except Exception as exc:
            messagebox.showerror('Não foi possível adicionar', str(exc))

