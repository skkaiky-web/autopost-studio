from __future__ import annotations
import json
import os
from pathlib import Path
import queue
import sys
import threading
import time
import webbrowser
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
import customtkinter as ctk
from core import Engine, Store, scan, validate_folders, PLATFORMS, ORDERS
from native_oauth import NativeConnections
from direct import DirectProvider
from social_accounts import SocialAccounts, NETWORKS, LOGIN_PROVIDERS, PUBLISH_PROVIDERS
from multipublish import MultiProvider, queue_profile
from x_publish import XProvider
from instagram_publish import InstagramProvider
from facebook_publish import FacebookProvider
from tiktok_publish import TikTokProvider, prepare_tiktok_review
from version import APP_VERSION, APP_NAME

DATA = Path(os.environ.get('AUTOPOST_DATA_DIR', str(Path(os.environ.get('LOCALAPPDATA', str(Path.home()))) / 'AutoPostStudio')))
BG, CARD, MUTED, ACCENT = '#0b1120', '#141e30', '#91a0b8', '#7367f0'
STATES = {'prepared': 'Preparado', 'submitted': 'Aguardando confirmação', 'confirmed': 'Publicado / mover pendente', 'archived': 'Publicado e movido', 'blocked': 'Revisão necessária'}

class App(ctk.CTk):
    def __init__(self):
        super().__init__()
        self.title(f'{APP_NAME} • v{APP_VERSION}')
        icon = Path(getattr(sys, '_MEIPASS', Path(__file__).resolve().parents[1])) / 'assets' / 'autopost.ico'
        if icon.is_file():
            self.after(300, lambda: self.iconbitmap(str(icon)))
        self.geometry('1200x820')
        self.minsize(1000, 730)
        self.configure(fg_color=BG)
        DATA.mkdir(parents=True, exist_ok=True)
        self.db_path = DATA / 'history.sqlite3'
        Store(self.db_path).close()
        self.events = queue.Queue()
        self.stop = threading.Event()
        self.busy = False
        self.activity_running = False
        self.activity_timer = None
        self.cache = {}
        self.videos = []
        self.settings = {}
        try:
            self.settings = json.loads((DATA / 'settings.json').read_text(encoding='utf-8'))
        except (FileNotFoundError, ValueError):
            pass
        self.vars = {name: tk.StringVar(value=self.settings.get(name, default)) for name, default in {
            'source': '', 'destination': '', 'order': ORDERS[0], 'interval': '60',
            'caption': '{nome}', 'privacy': 'Privado', 'audience': 'Selecione o público'}.items()}
        self.synthetic = tk.BooleanVar(value=self.settings.get('synthetic', False))
        self.platforms = {name: tk.BooleanVar(value=code in self.settings.get('platforms', ['youtube'])) for name, code in PLATFORMS.items()}
        self.build()
        self.protocol('WM_DELETE_WINDOW', self.close_app)
        self.after(150, self.drain)
        self.show_page('Fila de publicação')
        if '--smoke-test' in sys.argv:
            self.after(1500, self.smoke_finish)

    def label(self, parent, text, size=14, color='white', **kw):
        w = ctk.CTkLabel(parent, text=text, font=('Segoe UI', size), text_color=color, **kw)
        return w

    def button(self, parent, text, command, secondary=False, **kw):
        return ctk.CTkButton(parent, text=text, command=command, height=38,
                            fg_color='#243149' if secondary else ACCENT, hover_color='#534bc2', **kw)

    def build(self):
        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(0, weight=1)
        sidebar = ctk.CTkFrame(self, width=205, corner_radius=0, fg_color='#10192a')
        sidebar.grid(row=0, column=0, sticky='nsew')
        sidebar.grid_propagate(False)
        self.label(sidebar, '◈  AutoPost', 26).pack(anchor='w', padx=23, pady=(34, 0))
        self.label(sidebar, 'STUDIO  /  DESKTOP', 11, MUTED).pack(anchor='w', padx=26, pady=(0, 38))
        for name in ['Fila de publicação', 'Cortes com IA', 'Contas e conexão', 'Histórico']:
            self.button(sidebar, name, lambda n=name: self.show_page(n), True, width=175).pack(pady=6, padx=15)
        self.label(sidebar, 'Seu conteúdo.\nNo ritmo certo.', 17, MUTED, justify='left').pack(side='bottom', anchor='w', padx=24, pady=35)
        self.button(sidebar, 'Sobre', self.about, True, width=175).pack(side='bottom', padx=15, pady=6)
        self.label(sidebar, f'Versão {APP_VERSION}', 12, MUTED).pack(side='bottom', padx=24, pady=4)
        self.main = ctk.CTkFrame(self, fg_color='transparent')
        self.main.grid(row=0, column=1, sticky='nsew', padx=28, pady=22)
        self.main.grid_rowconfigure(2, weight=1)
        self.main.grid_columnconfigure(0, weight=1)
        top = ctk.CTkFrame(self.main, fg_color='transparent')
        top.grid(row=0, column=0, sticky='ew')
        self.heading = self.label(top, '', 29)
        self.heading.pack(side='left')
        self.badge = self.label(top, '●  Pronto para configurar', 13, '#a89fff')
        self.badge.pack(side='right')
        self.label(self.main, 'Organize seus vídeos e acompanhe cada publicação em um só lugar.', 13, MUTED).grid(row=1, column=0, sticky='w', pady=(4, 20))
        self.pages = {}
        for name in ['Fila de publicação', 'Cortes com IA', 'Contas e conexão', 'Histórico']:
            self.pages[name] = ctk.CTkFrame(self.main, fg_color='transparent')
        self.build_queue(self.pages['Fila de publicação'])
        self.build_accounts(self.pages['Contas e conexão'])
        self.build_history(self.pages['Histórico'])
        from editor_ui import Editor
        self.editor = Editor(self, self.pages['Cortes com IA'], DATA)
        self.status = self.label(self.main, 'Selecione as pastas e configure sua conexão para começar.', 12, MUTED, anchor='w', wraplength=900)
        self.status.grid(row=3, column=0, sticky='ew', pady=(12, 0))
        self.progress = ctk.CTkProgressBar(self.main, mode='indeterminate', height=7,
                                          progress_color=ACCENT, fg_color='#243149')
        self.progress.grid(row=4, column=0, sticky='ew', pady=(8, 0))
        self.progress.set(0)
        self.activity_label = self.label(self.main, 'Pronto', 11, MUTED, anchor='w')
        self.activity_label.grid(row=5, column=0, sticky='ew', pady=(5, 0))

    def about(self):
        location = str(Path(sys.executable).resolve()) if getattr(sys, 'frozen', False) else str(Path(__file__).resolve())
        messagebox.showinfo('Sobre o AutoPost', f'{APP_NAME}\nVersão {APP_VERSION}\n\nExecutável em uso:\n{location}\n\nDados do aplicativo:\n{DATA}')

    def show_page(self, name):
        for p in self.pages.values():
            p.grid_forget()
        self.pages[name].grid(row=2, column=0, sticky='nsew')
        self.heading.configure(text=name)
        if name == 'Histórico':
            self.load_history()

    def entry(self, parent, name, width=200, **kw):
        return ctk.CTkEntry(parent, textvariable=self.vars[name], height=36, width=width, fg_color=BG, border_color='#2b3950', **kw)

    def build_queue(self, page):
        page.grid_columnconfigure(0, weight=1)
        page.grid_rowconfigure(3, weight=1)
        folders = ctk.CTkFrame(page, fg_color=CARD)
        folders.grid(row=0, column=0, sticky='ew', pady=(0, 12))
        folders.grid_columnconfigure(1, weight=1)
        for row, (name, title) in enumerate([('source', '01   Vídeos para publicar'), ('destination', '02   Vídeos publicados')]):
            self.label(folders, title, 13, MUTED).grid(row=row, column=0, padx=16, pady=14, sticky='w')
            self.entry(folders, name).grid(row=row, column=1, sticky='ew', padx=8)
            self.button(folders, 'Escolher pasta', lambda n=name: self.pick(n), True, width=120).grid(row=row, column=2, padx=16)
        options = ctk.CTkFrame(page, fg_color=CARD)
        options.grid(row=1, column=0, sticky='ew', pady=(0, 12))
        self.label(options, 'DESTINOS', 11, MUTED).pack(anchor='w', padx=16, pady=(12, 10))
        networks = ctk.CTkFrame(options, fg_color='transparent')
        networks.pack(fill='x', padx=16)
        self.destination_checks = {}
        for index, (name, variable) in enumerate(self.platforms.items()):
            check = ctk.CTkCheckBox(networks, text=name, variable=variable, state='disabled', width=110, checkbox_width=18, checkbox_height=18, font=('Segoe UI', 12))
            check.grid(row=index // 4, column=index % 4, sticky='w', padx=(0, 18), pady=5)
            self.destination_checks[PLATFORMS[name]] = check
        self.button(options, 'Gerenciar contas', lambda: self.show_page('Contas e conexão'), True).pack(anchor='e', padx=16, pady=5)
        controls = ctk.CTkFrame(options, fg_color='transparent')
        controls.pack(fill='x', padx=16, pady=12)
        ctk.CTkOptionMenu(controls, values=ORDERS, variable=self.vars['order'], width=170, fg_color='#27334b').pack(side='left')
        self.label(controls, 'Intervalo (min)', 12, MUTED).pack(side='left', padx=(20, 8))
        self.entry(controls, 'interval', 70).pack(side='left')
        self.button(controls, 'Atualizar fila', self.refresh, True, width=120).pack(side='right')
        caption = ctk.CTkFrame(page, fg_color='transparent')
        caption.grid(row=2, column=0, sticky='ew', pady=(0, 12))
        self.label(caption, 'Legenda', 13, MUTED).pack(side='left', padx=(0, 12))
        self.entry(caption, 'caption').pack(side='left', fill='x', expand=True)
        self.label(caption, '  {nome} = nome do vídeo', 11, MUTED).pack(side='right')
        self.tree = self.table(page, ('Vídeo', 'Tamanho', 'Duração'), (490, 110, 100))
        self.tree.master.grid(row=3, column=0, sticky='nsew')
        bottom = ctk.CTkFrame(page, fg_color='transparent')
        bottom.grid(row=4, column=0, sticky='ew', pady=(16, 0))
        self.count = self.label(bottom, '0 vídeos na fila', 13, MUTED)
        self.count.pack(side='left')
        self.pause_button = self.button(bottom, 'Pausar', self.pause, True, width=90, state='disabled')
        self.pause_button.pack(side='right', padx=(10, 0))
        self.start_button = self.button(bottom, '▶  Iniciar automação', self.start, width=185)
        self.start_button.pack(side='right')
        self.preview_button = self.button(bottom, 'Testar fila', self.preview, True, width=110)
        self.preview_button.pack(side='right', padx=10)
        self.label(page, 'Teste não envia nem move arquivos. Para publicar, mantenha o aplicativo aberto e o PC ligado.', 11, MUTED).grid(row=5, column=0, sticky='w', pady=(10, 0))

    def table(self, parent, columns, widths):
        style = ttk.Style()
        style.theme_use('clam')
        style.configure('Treeview', background=CARD, foreground='#e5eaf4', fieldbackground=CARD, borderwidth=0, rowheight=36, font=('Segoe UI', 11))
        style.configure('Treeview.Heading', background='#202c40', foreground='#9daac0', relief='flat', font=('Segoe UI', 10))
        style.map('Treeview', background=[('selected', '#413d76')])
        frame = ctk.CTkFrame(parent, fg_color=CARD)
        tree = ttk.Treeview(frame, columns=columns, show='headings', height=5)
        for c, width in zip(columns, widths):
            tree.heading(c, text=c)
            tree.column(c, width=width, minwidth=60)
        scrollbar = ttk.Scrollbar(frame, orient='vertical', command=tree.yview)
        tree.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side='right', fill='y')
        tree.pack(fill='both', expand=True)
        return tree

    def build_accounts(self, page):
        card = ctk.CTkScrollableFrame(page, fg_color=CARD)
        card.pack(fill='both', expand=True)
        self.label(card, 'Conexão direta com suas redes', 21).pack(anchor='w', padx=24, pady=(22, 8))
        self.label(card, 'Clique em Conectar conta, entre na página oficial da rede e autorize.\nAo concluir, volte ao AutoPost. Sua senha não fica no programa.', 14, MUTED, justify='left').pack(anchor='w', padx=24, pady=(0, 18))
        self.account_labels, self.connection_buttons = {}, []
        for provider, (name, requirement) in NETWORKS.items():
            network = ctk.CTkFrame(card, fg_color='#1b263b')
            network.pack(fill='x', padx=20, pady=6)
            self.account_labels[provider] = self.label(network, name, 16, wraplength=760, justify='left')
            self.account_labels[provider].pack(anchor='w', padx=16, pady=(12, 4))
            self.label(network, requirement, 12, MUTED, wraplength=750, justify='left').pack(anchor='w', padx=16, pady=4)
            actions = ctk.CTkFrame(network, fg_color='transparent')
            actions.pack(fill='x', padx=16, pady=(8, 12))
            implemented = provider in LOGIN_PROVIDERS
            button = self.button(actions, 'Conectar conta' if implemented else 'Ver requisitos', lambda p=provider: self.connect_account(p))
            button.pack(side='left', padx=(0, 12))
            self.connection_buttons.append(button)
            if implemented:
                disconnect = self.button(actions, 'Desconectar', lambda p=provider: self.disconnect_account(p), True)
                disconnect.pack(side='left')
                self.connection_buttons.append(disconnect)
            if provider == 'youtube':
                self.connect_button = button
        self.connection_label = self.account_labels['youtube']
        self.refresh_accounts()
        self.label(card, 'Opções dos envios ao YouTube', 19).pack(anchor='w', padx=24, pady=(20, 4))
        self.label(card, 'Estas opções se aplicam somente ao YouTube. No X, vale a visibilidade da própria conta.', 12, MUTED, wraplength=750, justify='left').pack(anchor='w', padx=24, pady=4)
        self.label(card, 'Visibilidade de todos os próximos vídeos da fila', 13, MUTED).pack(anchor='w', padx=24, pady=(18, 6))
        ctk.CTkOptionMenu(card, variable=self.vars['privacy'], values=['Privado', 'Não listado', 'Público']).pack(anchor='w', padx=24)
        self.label(card, 'Público de todos os próximos vídeos da fila', 13, MUTED).pack(anchor='w', padx=24, pady=(14, 6))
        ctk.CTkOptionMenu(card, variable=self.vars['audience'], values=['Selecione o público', 'Não é feito para crianças', 'Feito para crianças'], width=250).pack(anchor='w', padx=24)
        ctk.CTkCheckBox(card, variable=self.synthetic, text='Vídeos contêm conteúdo realista alterado ou sintético').pack(anchor='w', padx=24, pady=16)
        self.label(card, 'A pasta deve conter vídeos com as mesmas opções de público e visibilidade.\nProjetos Google sem auditoria podem permitir somente uploads privados.\nDesconectar remove o acesso desta instalação; a autorização geral pode ser\nrevogada nas configurações de segurança da sua conta Google.', 12, MUTED, justify='left').pack(anchor='w', padx=24, pady=12)
        self.button(card, 'Salvar configurações', self.save).pack(anchor='e', padx=24, pady=16)

    def refresh_accounts(self):
        connections = self.make_social_connections()
        accounts = connections.accounts()
        for provider, (name, _) in NETWORKS.items():
            self.account_labels[provider].configure(text=name + ' • ' + connections.state(provider, accounts))
            enabled = provider == 'youtube' or (provider in PUBLISH_PROVIDERS and provider in accounts)
            self.destination_checks[provider].configure(state='normal' if enabled else 'disabled')
            if not enabled:
                self.platforms[name].set(False)

    def connection_task(self, action, provider='youtube'):
        if self.busy:
            return
        try:
            connection = self.make_social_connections().connector(provider)
        except (ValueError, RuntimeError) as e:
            messagebox.showerror('Conexão', str(e))
            return
        self.stop.clear()
        self.set_busy(True)
        def work():
            try:
                action(connection)
            except Exception as e:
                self.events.put(('error', str(e)))
            finally:
                self.events.put(('done', None))
        threading.Thread(target=work, daemon=True).start()

    def make_connection(self):
        distribution = Path(sys.executable).parent if getattr(sys, 'frozen', False) else Path(__file__).resolve().parent.parent
        return NativeConnections(DATA, distribution)

    def make_social_connections(self):
        distribution = Path(sys.executable).parent if getattr(sys, 'frozen', False) else Path(__file__).resolve().parent.parent
        connections = SocialAccounts(DATA, distribution)
        for connection in connections.connectors.values():
            if hasattr(connection, 'configure_retry'):
                connection.configure_retry(self.stop, lambda text: self.events.put(('status', text)))
        return connections

    def connect_account(self, provider='youtube'):
        if provider not in LOGIN_PROVIDERS:
            name, requirement = NETWORKS[provider]
            messagebox.showinfo(name, requirement + '\n\nA integração ainda está em preparação. Quando ativada nesta edição, o login será por autorização no navegador, como no YouTube.')
            return
        def action(connection):
            self.events.put(('status', 'Autorize o AutoPost no navegador oficial de ' + NETWORKS[provider][0] + '. Aguardando retorno do login…'))
            options = {'select_page': self.select_facebook_page} if provider == 'facebook' else {}
            account = connection.connect(provider, self.stop, lambda url: webbrowser.open(url, new=1), **options)
            self.events.put(('social_account', (provider, account)))
        self.connection_task(action, provider)

    def select_facebook_page(self, pages):
        """Worker waits for a choice; only the GUI thread creates widgets."""
        response = queue.Queue(maxsize=1)
        self.events.put(('select_facebook_page', (pages, response)))
        deadline = time.monotonic() + 300
        while not self.stop.is_set() and time.monotonic() < deadline:
            try:
                return response.get(timeout=0.2)
            except queue.Empty:
                pass
        return None

    def show_facebook_pages(self, pages, response):
        dialog = ctk.CTkToplevel(self)
        dialog.title('Escolha sua Página do Facebook')
        dialog.geometry('520x220')
        dialog.transient(self)
        labels = {p['name'] + ' (' + p['id'] + ')': p['id'] for p in pages}
        selected = tk.StringVar(value=next(iter(labels)))
        ctk.CTkLabel(dialog, text='Onde você quer publicar seus vídeos?', font=ctk.CTkFont(size=18)).pack(pady=24)
        ctk.CTkOptionMenu(dialog, values=list(labels), variable=selected, width=460).pack(padx=20)
        def finish(value=None):
            if dialog.winfo_exists():
                response.put_nowait(value)
                dialog.destroy()
        ctk.CTkButton(dialog, text='Conectar Página', command=lambda: finish(labels[selected.get()])).pack(pady=24)
        dialog.protocol('WM_DELETE_WINDOW', finish)
        dialog.grab_set()
        def check_cancel():
            if self.stop.is_set() or not self.busy:
                finish()
            elif dialog.winfo_exists():
                dialog.after(250, check_cancel)
        dialog.after(250, check_cancel)

    def disconnect_account(self, provider='youtube'):
        def action(connection):
            connection.disconnect(provider)
            self.events.put(('social_account', (provider, None)))
        self.connection_task(action, provider)

    def review_tiktok(self, record, creator, seconds):
        from tiktok_review import thumbnail
        preview = thumbnail(record['source'])
        response = queue.Queue(maxsize=1)
        self.events.put(('status','TikTok: aguardando sua revisão e autorização para este vídeo…'))
        self.events.put(('review_tiktok',(record,creator,seconds,preview,response)))
        while not self.stop.is_set():
            try: return response.get(timeout=0.2)
            except queue.Empty: pass
        return None

    def build_history(self, page):
        page.grid_columnconfigure(0, weight=1)
        page.grid_rowconfigure(0, weight=1)
        self.history_tree = self.table(page, ('Data', 'Vídeo', 'Estado'), (140, 350, 240))
        self.history_tree.master.grid(row=0, column=0, sticky='nsew')
        self.history_tree.bind('<<TreeviewSelect>>', self.history_detail)
        self.details = ctk.CTkTextbox(page, height=160, fg_color=CARD, font=('Consolas', 11))
        self.details.grid(row=1, column=0, sticky='ew', pady=14)
        actions = ctk.CTkFrame(page, fg_color='transparent')
        actions.grid(row=2, column=0, sticky='ew')
        self.button(actions, 'Revisar envio TikTok', self.recover_tiktok, True).pack(side='left')
        self.button(actions, 'Atualizar histórico', self.load_history, True).pack(side='right')

    def pick(self, name):
        if self.busy:
            return
        folder = filedialog.askdirectory(title='Escolher pasta')
        if folder:
            self.vars[name].set(folder)

    def config(self):
        result = {k: v.get().strip() for k, v in self.vars.items()}
        result['synthetic'] = self.synthetic.get()
        result['platforms'] = [PLATFORMS[n] for n, v in self.platforms.items() if v.get()]
        result['extras'] = {'privacy': {'Público': 'public', 'Não listado': 'unlisted', 'Privado': 'private'}.get(result['privacy']),
                            'made_for_kids': result['audience'] == 'Feito para crianças', 'synthetic': result['synthetic']}
        return result

    def save(self):
        temp = DATA / 'settings.tmp'
        temp.write_text(json.dumps(self.config(), ensure_ascii=False, indent=2), encoding='utf-8')
        temp.replace(DATA / 'settings.json')
        self.status.configure(text='Configurações salvas. Autorizações de conta protegidas pelo Windows.')

    def set_busy(self, value):
        self.busy = value
        for button in self.connection_buttons:
            button.configure(state='disabled' if value else 'normal')
        self.start_button.configure(state='disabled' if value else 'normal')
        self.preview_button.configure(state='disabled' if value else 'normal')
        self.pause_button.configure(state='normal' if value else 'disabled')
        self.badge.configure(text='●  Em execução' if value else '●  Automação parada')
        if value:
            self.activity_started = time.monotonic()
            self.activity_running = True
            self.progress.start()
            if self.activity_timer is not None:
                self.after_cancel(self.activity_timer)
            self.tick_activity()
        else:
            self.stop_activity()

    def tick_activity(self):
        self.activity_timer = None
        if not self.activity_running:
            return
        elapsed = int(time.monotonic() - self.activity_started)
        self.activity_label.configure(text=f'Operação em andamento • Tempo decorrido: {elapsed // 60:02d}:{elapsed % 60:02d} • A barra indica atividade, não porcentagem.')
        self.activity_timer = self.after(1000, self.tick_activity)

    def stop_activity(self, failed=False):
        self.activity_running = False
        self.progress.stop()
        self.progress.set(0)
        if self.activity_timer is not None:
            self.after_cancel(self.activity_timer)
            self.activity_timer = None
        if failed:
            self.activity_label.configure(text='Operação interrompida • Confira a mensagem acima.')
        elif not self.activity_label.cget('text').startswith('Operação interrompida'):
            self.activity_label.configure(text='Operação encerrada • Confira o resultado acima.')

    def refresh(self):
        if self.busy:
            return
        config = self.config()
        self.set_busy(True)
        def work():
            try:
                self.events.put(('videos', scan(config['source'], config['order'], cache=self.cache)))
            except Exception as e:
                self.events.put(('error', str(e)))
            finally:
                self.events.put(('done', None))
        threading.Thread(target=work, daemon=True).start()

    def preview(self):
        self.refresh()
        self.status.configure(text='Teste local: lendo vídeos e duração; nenhum arquivo será enviado ou movido.')

    def start(self):
        if self.busy:
            return
        config = self.config()
        try:
            validate_folders(config['source'], config['destination'])
            interval = float(config['interval'])
            if not 1 <= interval <= 10080:
                raise ValueError('Informe um intervalo entre 1 e 10080 minutos.')
            connections = self.make_social_connections()
            accounts = connections.accounts()
            if not config['platforms']:
                raise ValueError('Selecione pelo menos um destino para publicar.')
            for provider in config['platforms']:
                if provider not in PUBLISH_PROVIDERS or provider not in accounts:
                    self.show_page('Contas e conexão')
                    raise ValueError('Conecte ' + NETWORKS[provider][0] + ' em Contas e conexão antes de publicar.')
            if 'youtube' in config['platforms'] and config['audience'] not in ('Não é feito para crianças', 'Feito para crianças'):
                raise ValueError('Selecione o público dos vídeos em Contas e conexão.')
            config['profile'] = queue_profile({p: accounts[p] for p in config['platforms']})
            config['extras']['publishing_protocol'] = 'multi-v1'
            if not config['caption']:
                raise ValueError('Informe uma legenda. Use {nome} para usar o nome do vídeo.')
        except (ValueError, RuntimeError) as e:
            messagebox.showerror('Configuração incompleta', str(e))
            return
        self.save()
        self.stop.clear()
        self.set_busy(True)
        def work():
            store = Store(self.db_path)
            report = lambda text: self.events.put(('status', text))
            try:
                if 'instagram' in config['platforms']:
                    report('Verificando serviço de publicação do Instagram…')
                    connections.connector('instagram').check_publication()
                if 'facebook' in config['platforms']:
                    report('Verificando serviço de publicação do Facebook…')
                    connections.connector('facebook').check_publication()
                factories = {'youtube': DirectProvider, 'twitter': XProvider, 'instagram': InstagramProvider, 'facebook': FacebookProvider, 'tiktok': TikTokProvider}
                providers = {p: factories[p](DATA, connections.connector(p), accounts[p]['id']) for p in config['platforms']}
                if 'tiktok' in providers:
                    providers['tiktok'].review = self.review_tiktok
                engine = Engine(store, MultiProvider(DATA, providers, store), self.stop, report)
                # Recover archive operations even if the original has already been removed.
                for job in store.awaiting_archive():
                    from core import archive
                    archive(job, store)
                while not self.stop.is_set():
                    videos = scan(config['source'], config['order'], cache=self.cache)
                    videos = engine.order_pending(videos, config)
                    self.events.put(('videos', videos))
                    if not videos:
                        report('Fila vazia. Verificando novos vídeos em 30 segundos…')
                        self.stop.wait(30)
                        continue
                    worked = False
                    for video in videos:
                        if self.stop.is_set():
                            break
                        if engine.process(video, config):
                            worked = True
                            self.events.put(('remove', str(video.path)))
                            report('Publicado. Próximo envio em ' + config['interval'] + ' minuto(s).')
                            self.stop.wait(interval * 60)
                            break
                    if not worked and not self.stop.is_set():
                        report('Nenhum vídeo novo. Verificando novamente em 30 segundos…')
                        self.stop.wait(30)
            except Exception as e:
                self.events.put(('error', str(e)))
            finally:
                store.close()
                self.events.put(('done', None))
        threading.Thread(target=work, daemon=True).start()

    def pause(self):
        if self.editor.running:
            self.editor.stop.set()
            self.status.configure(text='Cancelando cortes após a operação atual. Original preservado.')
            return
        self.stop.set()
        self.status.configure(text='Pausando. Um envio já recebido pelo serviço pode continuar; o pedido fica salvo.')

    def render_videos(self):
        self.tree.delete(*self.tree.get_children())
        for v in self.videos:
            seconds = int(v.duration) if v.duration is not None else None
            self.tree.insert('', 'end', values=(v.path.name, f'{v.size / 1048576:.1f} MB', f'{seconds // 60}:{seconds % 60:02d}' if seconds is not None else 'Indisponível'))
        self.count.configure(text=f'{len(self.videos)} vídeos na pasta')

    def drain(self):
        try:
            while True:
                kind, payload = self.events.get_nowait()
                if kind == 'videos':
                    self.videos = payload
                    self.render_videos()
                elif kind == 'remove':
                    self.videos = [v for v in self.videos if str(v.path) != payload]
                    self.render_videos()
                elif kind == 'error':
                    self.status.configure(text=payload)
                    self.stop_activity(failed=True)
                    messagebox.showerror('Automação interrompida', payload)
                elif kind == 'status':
                    self.status.configure(text=payload)
                elif kind == 'done':
                    self.set_busy(False)
                elif kind == 'tiktok_recovered':
                    self.status.configure(text='Pedido TikTok pronto para uma nova revisão. Nenhum vídeo foi enviado.')
                    self.load_history()
                    messagebox.showinfo('Revisar envio TikTok', 'O pedido foi preparado para revisão. Volte à fila e inicie com os mesmos destinos e contas. Você deverá revisar e autorizar o vídeo novamente. Nenhum vídeo foi enviado agora.')
                elif kind == 'social_account':
                    provider, account = payload
                    self.refresh_accounts()
                    if not account:
                        message = ' desconectado deste computador.'
                    elif provider in PUBLISH_PROVIDERS:
                        message = ' conectado. Selecione o destino na fila.'
                    else:
                        message = ' conectado. A publicação nesta rede ainda está em preparação.'
                    self.status.configure(text=NETWORKS[provider][0] + message)
                elif kind == 'select_facebook_page':
                    self.show_facebook_pages(*payload)
                elif kind == 'review_tiktok':
                    try:
                        from tiktok_review import show_review
                        from tiktok_ai import generate_caption
                        config = {key:self.editor.v[key].get() for key in ('ollama_model','whisper_model')}
                        show_review(self,*payload,generate_caption=lambda record,seconds,stop,report,config=config:
                            generate_caption(record,seconds,DATA,config,stop,report))
                    except Exception:
                        # Unblock the publisher if the review window cannot be created.
                        try: payload[-1].put_nowait(None)
                        except queue.Full: pass
                        self.status.configure(text='Não foi possível abrir a revisão TikTok. O vídeo não foi enviado.')
                elif kind == 'clips_ready':
                    self.editor.ready(payload)
                elif kind == 'clips_done':
                    self.editor.done()
                elif kind == 'trends_ready':
                    self.editor.trends_ready(payload)
        except queue.Empty:
            pass
        self.after(150, self.drain)

    def load_history(self):
        store = Store(self.db_path)
        self.history_rows = {job['id']: job for job in store.history()}
        store.close()
        self.history_tree.delete(*self.history_tree.get_children())
        for job in self.history_rows.values():
            self.history_tree.insert('', 'end', iid=job['id'], values=(time.strftime('%d/%m %H:%M', time.localtime(job['updated'])), Path(job['source']).name, STATES.get(job['state'], job['state'])))

    def recover_tiktok(self):
        if self.busy:
            messagebox.showinfo('Revisar envio TikTok', 'Pause a fila e aguarde a operação atual terminar.')
            return
        selected = self.history_tree.selection()
        if not selected:
            messagebox.showinfo('Revisar envio TikTok', 'Selecione o pedido no histórico primeiro.')
            return
        if not messagebox.askyesno('Revisar envio TikTok', 'Preparar este pedido para uma nova revisão?\n\nSó serão aceitos pedidos cuja transferência ao TikTok ainda não começou. O registro anterior será preservado e nenhum vídeo será enviado agora.'):
            return
        job_id = selected[0]
        self.set_busy(True)
        self.status.configure(text='Conferindo o vídeo e o registro do envio TikTok…')
        def work():
            try:
                prepare_tiktok_review(DATA, job_id)
                self.events.put(('tiktok_recovered', None))
            except Exception as exc:
                self.events.put(('error', str(exc)))
            finally:
                self.events.put(('done', None))
        threading.Thread(target=work, daemon=True).start()

    def history_detail(self, _=None):
        selected = self.history_tree.selection()
        if selected:
            job = self.history_rows[selected[0]]
            self.details.delete('1.0', 'end')
            self.details.insert('end', f"Pedido: {job['id']}\nDestino: {job['destination']}\n" + json.dumps(json.loads(job['response']), indent=2, ensure_ascii=False))

    def close_app(self):
        if self.busy:
            self.pause()
            if self.editor.running:
                messagebox.showinfo('Cancelamento solicitado', 'Aguarde a operação de IA atual terminar antes de fechar. O vídeo original será preservado.')
                return
            messagebox.showinfo('Pausa solicitada', 'Aguarde o envio atual liberar a conexão antes de fechar. A publicação no serviço pode continuar.')
            return
        self.save()
        self.destroy()

    def smoke_finish(self):
        import subprocess
        import imageio_ffmpeg
        from faster_whisper import WhisperModel
        for name in self.pages:
            self.show_page(name)
            self.update_idletasks()
        ffmpeg = subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), '-version'], capture_output=True,
                                timeout=20, creationflags=subprocess.CREATE_NO_WINDOW)
        if ffmpeg.returncode != 0:
            raise RuntimeError('FFmpeg smoke test failed')
        if os.environ.get('AUTOPOST_SMOKE_AUDIO'):
            from clips import transcribe
            segments = transcribe(Path(os.environ['AUTOPOST_SMOKE_AUDIO']), 'tiny',
                                  Path(os.environ['AUTOPOST_SMOKE_MODELS']), threading.Event(), lambda _: None)
            if not segments or not segments[0].get('words'):
                raise RuntimeError('Packaged transcription smoke test failed')
            (DATA / 'transcription-ok.json').write_text(json.dumps(segments, ensure_ascii=False), encoding='utf-8')
        if os.environ.get('AUTOPOST_SMOKE_MEDIA'):
            from media_analysis import Sounds, analyze
            from local_pipeline import Cache
            from local_planner import frames
            from core import duration
            import numpy as np
            model = Sounds()
            if model.classify(np.zeros(32000, np.float32))[0]['label'] != 'Silence':
                raise RuntimeError('Packaged sound model smoke test failed')
            source = Path(os.environ['AUTOPOST_SMOKE_MEDIA'])
            config = {'whisper_model': 'tiny', 'model_cache': os.environ['AUTOPOST_SMOKE_MODELS']}
            media = analyze(source, duration(source), config, Cache(DATA / 'media-cache'), threading.Event(), lambda _: None)
            paths, times = frames(source, 0, min(10, duration(source)), DATA, threading.Event(), media['scenes'], True)
            (DATA / 'media-ok.json').write_text(json.dumps({'analysis': media, 'panels': len(paths), 'times': times}), encoding='utf-8')
        (DATA / 'smoke-ok.txt').write_text('GUI/editor pages initialized; FFmpeg executed; Whisper engine imported successfully', encoding='utf-8')
        self.destroy()


def main():
    ctk.set_appearance_mode('dark')
    ctk.set_default_color_theme('blue')
    # Prevent two application instances from consuming the same queue.
    DATA.mkdir(parents=True, exist_ok=True)
    lock = open(DATA / 'app.lock', 'a+b')
    try:
        import msvcrt
        lock.seek(0)
        lock.write(b'0')
        lock.flush()
        lock.seek(0)
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        messagebox.showinfo('AutoPost Studio', 'O AutoPost Studio já está aberto.')
        return
    try:
        App().mainloop()
    finally:
        lock.close()

if __name__ == '__main__':
    import multiprocessing
    multiprocessing.freeze_support()
    main()
