"""Per-video TikTok review; defaults never imply publication consent."""
import io
import os
from pathlib import Path
import subprocess
import queue
import threading
import tkinter as tk
from tkinter import messagebox
import webbrowser
import customtkinter as ctk
from PIL import Image
from tiktok_publish import PRIVACY, validate_options


def thumbnail(source):
    import imageio_ffmpeg
    result = subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), '-v','error','-ss','0','-i',source,
        '-frames:v','1','-vf','scale=360:240:force_original_aspect_ratio=decrease', '-f','image2pipe','-vcodec','png','-'],
        capture_output=True,timeout=20,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
    if result.returncode: raise RuntimeError('Não foi possível preparar a prévia TikTok. Confira o vídeo antes de enviar.')
    return Image.open(io.BytesIO(result.stdout)).copy()


def show_review(app, record, creator, seconds, preview, response, generate_caption=None):
    dialog = ctk.CTkToplevel(app)
    dialog.title('Revisar e publicar no TikTok')
    dialog.geometry('760x840')
    dialog.transient(app)
    dialog.grab_set()
    frame = ctk.CTkScrollableFrame(dialog)
    frame.pack(fill='both',expand=True,padx=16,pady=16)
    ctk.CTkLabel(frame,text='Publicar como ' + creator['creator_nickname'],font=ctk.CTkFont(size=22)).pack(pady=8)
    photo = ctk.CTkImage(preview, size=preview.size)
    image = ctk.CTkLabel(frame,text='',image=photo); image.pack(); image.photo = photo
    ctk.CTkLabel(frame,text=Path(record['source']).name,wraplength=650).pack(pady=4)
    def play():
        try: os.startfile(record['source'])
        except OSError:
            messagebox.showerror('Prévia do vídeo','Não foi possível abrir o vídeo no player do Windows. Confira o arquivo e o aplicativo de reprodução.',parent=dialog)
    ctk.CTkButton(frame,text='Assistir ao vídeo completo',command=play).pack(pady=5)
    ctk.CTkLabel(frame,text='Legenda — edite antes de publicar').pack(anchor='w')
    title = ctk.CTkTextbox(frame,height=90)
    title.pack(fill='x',pady=4); title.insert('1.0',record['caption'])
    ai_status = ctk.CTkLabel(frame,text='',wraplength=650,justify='left')
    ai_status.pack(fill='x')
    ai_progress = ctk.CTkProgressBar(frame,mode='indeterminate')
    ai_actions = ctk.CTkFrame(frame,fg_color='transparent')
    ai_actions.pack(fill='x',pady=4)
    ai_events = queue.Queue()
    ai_cancel = threading.Event()
    ai_running, ai_suggestion = False, None
    used_titles = []
    labels = {PRIVACY[p]:p for p in creator['privacy_level_options']}
    privacy = tk.StringVar(value='Escolha quem pode assistir')
    ctk.CTkOptionMenu(frame,variable=privacy,values=list(labels)).pack(fill='x',pady=8)
    if creator.get('public_posting_allowed') is False:
        ctk.CTkLabel(frame,text='Aplicativo em testes: o TikTok restringe a publicação a “Somente eu” e conta privada.\nVocê pode selecionar as opções retornadas pela sua conta e tentar o envio.\nO TikTok decidirá se aceita; a publicação pública ainda depende da aprovação do aplicativo.',
                     text_color='#f0b77e',wraplength=650,justify='left').pack(fill='x',pady=8)
    interactions = {}
    for key, label in [('comment','Permitir comentários'),('duet','Permitir Dueto'),('stitch','Permitir Costura')]:
        value = tk.BooleanVar(value=False); interactions[key] = value
        ctk.CTkCheckBox(frame,text=label,variable=value,state='normal' if creator.get(key + '_disabled') is False else 'disabled').pack(anchor='w',pady=4)
    commercial, own, branded, aigc, consent = [tk.BooleanVar(value=False) for _ in range(5)]
    ctk.CTkCheckBox(frame,text='Este vídeo promove uma marca, produto ou serviço',variable=commercial).pack(anchor='w',pady=10)
    brands = ctk.CTkFrame(frame)
    ctk.CTkCheckBox(brands,text='Minha marca — rótulo Conteúdo promocional',variable=own).pack(anchor='w',padx=8,pady=5)
    ctk.CTkCheckBox(brands,text='Outra marca — rótulo Parceria paga',variable=branded).pack(anchor='w',padx=8,pady=5)
    ctk.CTkCheckBox(frame,text='Contém conteúdo gerado por IA',variable=aigc).pack(anchor='w',pady=8)
    declaration = ctk.CTkLabel(frame,text='',wraplength=650,justify='left')
    declaration.pack(fill='x',pady=8)
    links = ctk.CTkFrame(frame,fg_color='transparent'); links.pack(fill='x')
    for label,url in [('Uso de música','https://www.tiktok.com/legal/page/global/music-usage-confirmation/en'),
                      ('Conteúdo de marca','https://www.tiktok.com/legal/page/global/bc-policy/en')]:
        ctk.CTkButton(links,text=label,command=lambda u=url:webbrowser.open(u)).pack(side='left',padx=4)
    ctk.CTkCheckBox(frame,text='Li e concordo; autorizo o envio e a publicação deste vídeo',variable=consent).pack(anchor='w',pady=12)
    ctk.CTkLabel(frame,text='Após o envio, o TikTok pode levar alguns minutos para exibir o vídeo.\nAplicativos ainda sem auditoria têm restrições de publicação.',wraplength=650).pack(pady=4)
    problem = ctk.CTkLabel(frame,text='',text_color='#f0b77e',wraplength=650); problem.pack()
    closed = False
    def finish(value=None):
        nonlocal closed
        if closed: return
        closed = True
        ai_cancel.set()
        response.put_nowait(value)
        dialog.destroy()
    def options():
        return {'title':title.get('1.0','end-1c'), 'privacy_level':labels.get(privacy.get()),'consent':consent.get(),
                **{'disable_' + k:not v.get() for k,v in interactions.items()},
                'brand_organic_toggle':commercial.get() and own.get(),'brand_content_toggle':commercial.get() and branded.get(),'is_aigc':aigc.get()}
    def validate():
        value = options()
        if commercial.get() and not (own.get() or branded.get()): raise ValueError('Indique se o vídeo promove sua marca, outra marca ou ambas.')
        validate_options(value,creator,seconds)
        return value
    def submit():
        try: finish(validate())
        except ValueError as exc: problem.configure(text=str(exc))
    actions = ctk.CTkFrame(frame,fg_color='transparent'); actions.pack(fill='x',pady=12)
    send = ctk.CTkButton(actions,text='Enviar e publicar este vídeo',command=submit,state='disabled'); send.pack(side='left',padx=8)
    ctk.CTkButton(actions,text='Cancelar',command=finish).pack(side='right',padx=8)
    dialog.protocol('WM_DELETE_WINDOW',finish)
    def apply_suggestion():
        if ai_suggestion:
            title.delete('1.0','end'); title.insert('1.0',ai_suggestion)
            consent.set(False)
            apply_button.pack_forget()
            ai_status.configure(text='Sugestão aplicada. Confira o texto e autorize o envio quando estiver pronto.')
    def start_ai():
        nonlocal ai_running, ai_suggestion
        if closed or ai_running or generate_caption is None: return
        ai_running = True
        ai_suggestion = None
        ai_cancel.clear()
        consent.set(False)
        apply_button.pack_forget()
        ai_button.configure(state='disabled')
        before = title.get('1.0','end-1c')
        ai_status.configure(text='Preparando legenda com a IA local… Você pode editar e enviar o texto atual enquanto aguarda.')
        ai_progress.pack(fill='x',before=ai_actions,pady=4); ai_progress.start()
        def work():
            try:
                result = generate_caption({**record,'ai_used_titles':list(used_titles)},seconds,ai_cancel,
                                          lambda text:ai_events.put(('progress',text)))
                ai_events.put(('result',(result,before)))
            except Exception:
                # No raw HTTP/model errors or local paths in the publishing dialog.
                ai_events.put(('error','A IA não conseguiu preparar a legenda. O texto atual foi mantido. Confira o Ollama e o modelo em Cortes com IA ou edite manualmente.'))
        threading.Thread(target=work,daemon=True).start()
    ai_button = ctk.CTkButton(ai_actions,text='Criar outra legenda com IA',command=start_ai)
    apply_button = ctk.CTkButton(ai_actions,text='Aplicar sugestão da IA',command=apply_suggestion)
    if generate_caption:
        ai_button.pack(side='left',padx=4)
    def update():
        nonlocal ai_running, ai_suggestion
        if closed: return
        if app.stop.is_set() or not app.busy: finish(); return
        try:
            while True:
                kind, payload = ai_events.get_nowait()
                if kind == 'progress':
                    ai_status.configure(text=payload)
                    continue
                ai_running = False
                ai_progress.stop(); ai_progress.pack_forget()
                ai_button.configure(state='normal')
                if kind == 'error':
                    ai_status.configure(text=payload)
                else:
                    result, before = payload
                    ai_suggestion = result['text']
                    used_titles.append(result['title'])
                    consent.set(False)
                    if title.get('1.0','end-1c') == before:
                        apply_suggestion()
                    else:
                        ai_status.configure(text='Você editou o texto durante a análise. Sua edição foi mantida; use “Aplicar sugestão da IA” se quiser substituí-la.')
                        apply_button.pack(side='left',padx=4)
        except queue.Empty:
            pass
        if commercial.get(): brands.pack(fill='x',before=links,pady=5)
        else: brands.pack_forget()
        declaration.configure(text=('Ao publicar, você concorda com a Política de Conteúdo de Marca e a Confirmação de Uso de Música do TikTok.'
                                    if commercial.get() and branded.get() else 'Ao publicar, você concorda com a Confirmação de Uso de Música do TikTok.'))
        try: validate(); send.configure(state='normal'); problem.configure(text='')
        except ValueError as exc: send.configure(state='disabled'); problem.configure(text=str(exc))
        dialog.after(200,update)
    if generate_caption: start_ai()
    update()
