import os
import sys
import threading
import re
import webbrowser
import requests
import customtkinter as ctk
from yandex_music import Client
from PIL import Image
import pystray
from pystray import MenuItem as item
from mutagen.mp3 import MP3
from mutagen.id3 import ID3, APIC, TIT2, TPE1, TALB, TCON, USLT, error

# --- ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ ---
def get_resource_path(relative_path):
    try:
        base_path = sys._MEIPASS
    except Exception:
        base_path = os.path.abspath(".")
    return os.path.join(base_path, relative_path)

LOGO_FILE = get_resource_path("logo.png")
ICON_FILE = get_resource_path("app_icon.ico")
TOKEN_FILE = "token.txt" 

COLOR_BG = "#111111"      
COLOR_MAIN_YELLOW = "#FFCC00" 
COLOR_INPUT_BG = "#1A1A1A"    
COLOR_TEXT_PRIMARY = "#FFFFFF" 
COLOR_TEXT_SECONDARY = "#AAAAAA"
COLOR_BTN_HOVER = "#252525" 
COLOR_CANCEL_RED = "#FF4444"

ctk.set_appearance_mode("Dark")

class MusicDownloaderApp(ctk.CTk):
    def __init__(self):
        super().__init__()
        self.title("Yandex Music Downloader")
        self.geometry("600x420") 
        self.configure(fg_color=COLOR_BG) 
        self.resizable(False, False)

        self.stop_download = False 
        self.protocol("WM_DELETE_WINDOW", self.minimize_to_tray)

        if os.path.exists(ICON_FILE):
            try: self.iconbitmap(ICON_FILE)
            except: pass

        # --- ИНТЕРФЕЙС ---
        self.header_frame = ctk.CTkFrame(self, fg_color="transparent")
        self.header_frame.pack(pady=(20, 20), padx=25, fill="x")

        if os.path.exists(LOGO_FILE):
            try:
                pil_image = Image.open(LOGO_FILE)
                self.logo_img = ctk.CTkImage(light_image=pil_image, dark_image=pil_image, size=(55, 55))
                ctk.CTkLabel(self.header_frame, text="", image=self.logo_img).pack(side="left")
            except: pass
        
        self.title_label = ctk.CTkLabel(self.header_frame, text="Yandex Music Downloader", 
                                        font=("Arial", 22, "bold"), text_color=COLOR_MAIN_YELLOW)
        self.title_label.pack(side="left", padx=15)

        self.token_entry = ctk.CTkEntry(self, placeholder_text="Вставьте токен", height=45,
                                         fg_color=COLOR_INPUT_BG, border_color=COLOR_MAIN_YELLOW, 
                                         border_width=2, corner_radius=15, text_color=COLOR_TEXT_PRIMARY)
        self.token_entry.pack(pady=10, padx=50, fill="x")
        
        self.btn_frame = ctk.CTkFrame(self, fg_color="transparent")
        self.btn_frame.pack(pady=20, padx=50, fill="x")

        btn_params = {"height": 40, "fg_color": COLOR_INPUT_BG, "text_color": COLOR_MAIN_YELLOW,
                      "border_color": COLOR_MAIN_YELLOW, "border_width": 2, "corner_radius": 20,
                      "hover_color": COLOR_BTN_HOVER, "font": ("Arial", 12, "bold")}

        self.get_btn = ctk.CTkButton(self.btn_frame, text="Токен", 
                                     command=lambda: webbrowser.open("https://oauth.yandex.ru/authorize?response_type=token&client_id=23cabbbdc6cd418abb4b39c32c41195d"),
                                     **btn_params)
        self.get_btn.pack(side="left", fill="x", expand=True, padx=(0, 5))

        self.paste_btn = ctk.CTkButton(self.btn_frame, text="Вставить", command=self.paste_from_clipboard, **btn_params)
        self.paste_btn.pack(side="left", fill="x", expand=True, padx=5)

        self.dl_btn = ctk.CTkButton(self.btn_frame, text="Скачать", command=self.start_thread, **btn_params)
        self.dl_btn.pack(side="left", fill="x", expand=True, padx=(5, 0))

        self.cancel_btn = ctk.CTkButton(self.btn_frame, text="Отмена", command=self.request_stop,
                                        height=40, fg_color="transparent", text_color=COLOR_CANCEL_RED,
                                        border_color=COLOR_CANCEL_RED, border_width=2, 
                                        hover_color="#221111", corner_radius=20, font=("Arial", 12, "bold"))

        self.prog_label = ctk.CTkLabel(self, text="", font=("Arial", 13), text_color=COLOR_MAIN_YELLOW, wraplength=500)
        self.prog_label.pack(pady=(5, 0))
        
        self.count_label = ctk.CTkLabel(self, text="", font=("Arial", 11), text_color=COLOR_TEXT_SECONDARY)
        self.count_label.pack()

        self.prog_bar = ctk.CTkProgressBar(self, height=12, progress_color=COLOR_MAIN_YELLOW, fg_color=COLOR_INPUT_BG)
        self.prog_bar.set(0)

        self.load_saved_token()
        self.create_tray()

    # --- СИСТЕМНАЯ ЛОГИКА ---
    def create_tray(self):
        if os.path.exists(ICON_FILE): image = Image.open(ICON_FILE)
        else: image = Image.new('RGB', (64, 64), color=(255, 204, 0))
        menu = (item('Развернуть', self.show_window, default=True), item('Выход', self.quit_app))
        self.tray_icon = pystray.Icon("ya_server_dl", image, "Yandex Music Downloader", menu)
        threading.Thread(target=self.tray_icon.run, daemon=True).start()

    def minimize_to_tray(self): self.withdraw()
    def show_window(self): self.deiconify(); self.lift()
    def quit_app(self): self.tray_icon.stop(); self.quit(); sys.exit()

    def request_stop(self):
        self.stop_download = True
        self.prog_label.configure(text="Остановка...", text_color=COLOR_TEXT_SECONDARY)

    def load_saved_token(self):
        if os.path.exists(TOKEN_FILE):
            try:
                with open(TOKEN_FILE, 'r') as f: self.token_entry.insert(0, f.read().strip())
            except: pass

    def paste_from_clipboard(self):
        try:
            self.token_entry.delete(0, 'end')
            self.token_entry.insert(0, self.clipboard_get().strip())
        except: pass

    def start_thread(self):
        token = self.token_entry.get().strip()
        if not token: return
        with open(TOKEN_FILE, 'w') as f: f.write(token)
        self.stop_download = False
        self.prog_label.configure(text="Авторизация...", text_color=COLOR_MAIN_YELLOW)
        self.dl_btn.pack_forget()
        self.cancel_btn.pack(side="left", fill="x", expand=True, padx=(5, 0))
        self.prog_bar.pack(pady=10, padx=50, fill="x")
        self.prog_bar.set(0)
        threading.Thread(target=self.process_download, args=(token,), daemon=True).start()

    # --- МЕТАДАННЫЕ (ТЕКСТ, ОБЛОЖКА, ЖАНР) ---
    def embed_metadata(self, file_path, track):
        try:
            audio = MP3(file_path, ID3=ID3)
            try: audio.add_tags()
            except error: pass 
            audio.tags.update_to_v23()

            # 1. Текстовые данные
            audio.tags.add(TIT2(encoding=3, text=track.title))
            if track.artists:
                artists_str = ", ".join([a.name for a in track.artists if a.name])
                audio.tags.add(TPE1(encoding=3, text=artists_str))
            
            if track.albums:
                album = track.albums[0]
                audio.tags.add(TALB(encoding=3, text=album.title))
                if album.genre:
                    audio.tags.add(TCON(encoding=3, text=album.genre))

            # 2. ТЕКСТ ПЕСНИ (НОВОЕ)
            try:
                # Пытаемся получить текст через дополнения трека
                lyrics_info = track.get_lyrics()
                if lyrics_info:
                    lyrics_text = lyrics_info.fetch_lyrics()
                    if lyrics_text:
                        audio.tags.add(USLT(encoding=3, lang='rus', desc='Lyrics', text=lyrics_text))
                        print(f"Текст вшит: {track.title}")
            except:
                pass # Если текста нет или ошибка — просто идем дальше

            # 3. Обложка
            if track.cover_uri:
                cover_url = f"https://{track.cover_uri.replace('%%', '1000x1000')}"
                img_data = requests.get(cover_url, timeout=10).content
                audio.tags.add(APIC(encoding=3, mime='image/jpeg', type=3, desc=u'Cover', data=img_data))
            
            audio.save(v2_version=3)

        except Exception as e:
            print(f"Ошибка тегов ({track.title}): {e}")

    # --- ЗАГРУЗКА ---
    def process_download(self, token):
        output_dir = 'My_Music_Library'
        if not os.path.exists(output_dir): os.makedirs(output_dir)
        try:
            client = Client(token).init()
            liked_tracks = client.users_likes_tracks()
            total = len(liked_tracks)

            for i, item in enumerate(liked_tracks, 1):
                if self.stop_download: break
                try:
                    # Защита от Artist.__init__
                    try:
                        track = item.fetch_track()
                    except Exception:
                        track = client.tracks([item.track_id])[0]

                    artist_name = track.artists[0].name if track.artists else "Unknown"
                    display_name = f"{artist_name} — {track.title}"
                    self.after(0, self.update_progress, i, total, display_name)

                    safe_filename = re.sub(r'[\\/*?:"<>|]', "", track.title)
                    final_path = os.path.join(output_dir, f"{safe_filename}.mp3")

                    if not os.path.exists(final_path):
                        track.download(final_path, codec='mp3', bitrate_in_kbps=320)
                        self.embed_metadata(final_path, track)
                except Exception as e:
                    print(f"Пропуск трека {i}: {e}")
                    continue

            if self.stop_download:
                self.after(0, lambda: self.prog_label.configure(text="Процесс прерван", text_color=COLOR_CANCEL_RED))
            else:
                self.after(0, self.finish_download, output_dir)
        except Exception as e:
            print(f"Критическая ошибка: {e}")
            self.after(0, self.on_error)
        finally:
            self.after(0, self.cleanup_ui)

    def update_progress(self, current, total, name):
        self.prog_bar.set(current / total)
        self.prog_label.configure(text=name, text_color=COLOR_MAIN_YELLOW)
        self.count_label.configure(text=f"Загружено {current} из {total}")

    def cleanup_ui(self):
        self.cancel_btn.pack_forget()
        self.dl_btn.pack(side="left", fill="x", expand=True, padx=(5, 0))

    def on_error(self):
        self.prog_label.configure(text="Ошибка токена или API", text_color=COLOR_CANCEL_RED)

    def finish_download(self, path):
        self.prog_label.configure(text="✨ КОЛЛЕКЦИЯ СОБРАНА!", text_color=COLOR_MAIN_YELLOW)
        self.prog_bar.pack_forget()
        os.startfile(os.path.abspath(path))

if __name__ == "__main__":
    MusicDownloaderApp().mainloop()