import base64
import ctypes
from ctypes import wintypes
import json
import logging
import os
import threading
import webbrowser
from typing import Any, Dict, List, Optional

import webview

from config import (
    APP_DIR,
    APP_TITLE,
    APP_VERSION,
    DEFAULT_OUTPUT_DIR,
    ICON_FILE,
    LOGO_FILE,
    UI_HTML_FILE,
    OAUTH_URL,
    load_settings,
    load_token,
    normalize_settings,
    resolve_output_dir,
    save_settings,
    save_token,
)
from downloader import DownloadStats, download_liked_tracks

logger = logging.getLogger("ya_downloader.ui")

CF_UNICODETEXT = 13
IMAGE_ICON = 1
LR_LOADFROMFILE = 0x0010
LR_DEFAULTSIZE = 0x0040
WM_SETICON = 0x0080
ICON_SMALL = 0
ICON_BIG = 1
MB_OK = 0x00000000
MB_ICONERROR = 0x00000010

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

_user32.OpenClipboard.argtypes = [wintypes.HWND]
_user32.OpenClipboard.restype = wintypes.BOOL
_user32.CloseClipboard.argtypes = []
_user32.CloseClipboard.restype = wintypes.BOOL
_user32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
_user32.IsClipboardFormatAvailable.restype = wintypes.BOOL
_user32.GetClipboardData.argtypes = [wintypes.UINT]
_user32.GetClipboardData.restype = wintypes.HANDLE
_user32.LoadImageW.argtypes = [
    wintypes.HINSTANCE,
    wintypes.LPCWSTR,
    wintypes.UINT,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.UINT,
]
_user32.LoadImageW.restype = wintypes.HANDLE
_user32.SendMessageW.argtypes = [
    wintypes.HWND,
    wintypes.UINT,
    wintypes.WPARAM,
    wintypes.LPARAM,
]
_user32.SendMessageW.restype = ctypes.c_ssize_t
_user32.DestroyIcon.argtypes = [wintypes.HICON]
_user32.DestroyIcon.restype = wintypes.BOOL
_user32.MessageBoxW.argtypes = [
    wintypes.HWND,
    wintypes.LPCWSTR,
    wintypes.LPCWSTR,
    wintypes.UINT,
]
_user32.MessageBoxW.restype = ctypes.c_int
_user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
_user32.GetWindowThreadProcessId.restype = wintypes.DWORD
_user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
_user32.GetWindowTextW.restype = ctypes.c_int
_user32.IsWindowVisible.argtypes = [wintypes.HWND]
_user32.IsWindowVisible.restype = wintypes.BOOL

_kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
_kernel32.GlobalLock.restype = ctypes.c_void_p
_kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
_kernel32.GlobalUnlock.restype = wintypes.BOOL

_WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
_user32.EnumWindows.argtypes = [_WNDENUMPROC, wintypes.LPARAM]
_user32.EnumWindows.restype = wintypes.BOOL


def _read_clipboard_text() -> str:
    """Читает Unicode-текст из буфера обмена Windows через Win32 API."""
    if not _user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
        return ""
    if not _user32.OpenClipboard(None):
        return ""
    try:
        handle = _user32.GetClipboardData(CF_UNICODETEXT)
        if not handle:
            return ""
        ptr = _kernel32.GlobalLock(handle)
        if not ptr:
            return ""
        try:
            return ctypes.wstring_at(ptr)
        finally:
            _kernel32.GlobalUnlock(handle)
    finally:
        _user32.CloseClipboard()


def _show_error_messagebox(title: str, message: str) -> None:
    """Показывает нативное окно ошибки Windows."""
    try:
        _user32.MessageBoxW(None, message, title, MB_OK | MB_ICONERROR)
    except Exception:
        pass


def _find_window_hwnd(window_title: str, native_window: Any = None) -> int:
    """Возвращает HWND окна приложения по native Handle или PID + заголовку."""
    if native_window is not None and hasattr(native_window, "Handle"):
        try:
            handle_val = int(native_window.Handle.ToInt64())
            if handle_val:
                return handle_val
        except Exception:
            pass

    target_pid = os.getpid()
    found_exact: List[int] = []
    found_any: List[int] = []

    def _enum_cb(hwnd: int, _lparam: int) -> bool:
        pid = wintypes.DWORD(0)
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value != target_pid:
            return True
        if not _user32.IsWindowVisible(hwnd):
            return True
        buf = ctypes.create_unicode_buffer(256)
        _user32.GetWindowTextW(hwnd, buf, 256)
        if buf.value == window_title:
            found_exact.append(hwnd)
            return False
        found_any.append(hwnd)
        return True

    _user32.EnumWindows(_WNDENUMPROC(_enum_cb), 0)
    if found_exact:
        return found_exact[0]
    if found_any:
        return found_any[0]
    return 0


def _apply_window_icon(
    window_title: str, icon_path: str, native_window: Any = None
) -> List[int]:
    """Устанавливает .ico нативное окно через WM_SETICON (ICON_SMALL и ICON_BIG)."""
    if not icon_path or not os.path.exists(icon_path):
        return []

    hwnd = _find_window_hwnd(window_title, native_window)
    if not hwnd:
        logger.debug("Не найден HWND окна для установки иконки.")
        return []

    handles: List[int] = []
    small_icon = _user32.LoadImageW(
        None, icon_path, IMAGE_ICON, 16, 16, LR_LOADFROMFILE
    )
    if small_icon:
        _user32.SendMessageW(hwnd, WM_SETICON, ICON_SMALL, small_icon)
        handles.append(int(small_icon))

    big_icon = _user32.LoadImageW(
        None, icon_path, IMAGE_ICON, 0, 0, LR_LOADFROMFILE | LR_DEFAULTSIZE
    )
    if big_icon:
        _user32.SendMessageW(hwnd, WM_SETICON, ICON_BIG, big_icon)
        handles.append(int(big_icon))

    return handles


def load_logo_data_uri() -> str:
    """Читает logo.png и кодирует его в Base64 Data URI для офлайн-UI."""
    if not os.path.exists(LOGO_FILE):
        return ""
    try:
        with open(LOGO_FILE, "rb") as file:
            encoded = base64.b64encode(file.read()).decode("ascii")
        return f"data:image/png;base64,{encoded}"
    except Exception as exc:
        logger.debug("Не удалось закодировать логотип в Base64: %s", exc)
        return ""


def load_ui_html(logo_data_uri: str) -> str:
    """Загружает ui.html и подставляет Base64-логотип."""
    with open(UI_HTML_FILE, "r", encoding="utf-8") as file:
        html = file.read()
    return html.replace("{{LOGO_DATA_URI}}", logo_data_uri)


class DesktopApi:
    """Мост между HTML/JS интерфейсом (pywebview) и логикой Python."""

    def __init__(self, app: "MusicDownloaderApp") -> None:
        self._app = app

    def get_initial_state(self) -> Dict[str, Any]:
        return {
            "token": load_token(),
            "settings": self._app.settings,
            "logo_data_uri": self._app.logo_data_uri,
        }

    def open_oauth_url(self) -> bool:
        webbrowser.open(OAUTH_URL)
        return True

    def paste_clipboard(self) -> str:
        try:
            return _read_clipboard_text().strip()
        except Exception as exc:
            logger.debug("Ошибка чтения буфера обмена: %s", exc)
            return ""

    def browse_folder(self, current_dir: Optional[str] = None) -> Optional[str]:
        if self._app.window is None:
            return None
        target = (current_dir or "").strip() or self._app.settings.get(
            "output_dir", DEFAULT_OUTPUT_DIR
        )
        resolved = resolve_output_dir(target)
        initial_dir = resolved if os.path.exists(resolved) else APP_DIR
        dialog_type = (
            webview.FileDialog.FOLDER
            if hasattr(webview, "FileDialog")
            else getattr(webview, "FOLDER_DIALOG", 20)
        )
        try:
            selected = self._app.window.create_file_dialog(
                dialog_type, directory=initial_dir
            )
            if selected and len(selected) > 0:
                return str(selected[0])
        except Exception as exc:
            logger.error("Ошибка выбора папки: %s", exc)
        return None

    def open_folder(self, path: Optional[str] = None) -> bool:
        return self._app.open_output_dir(path)

    def save_settings(self, settings_dict: Dict[str, Any]) -> Dict[str, Any]:
        normalized = normalize_settings(settings_dict)
        self._app.settings = normalized
        save_settings(normalized)
        return normalized

    def start_download(self, token: str, settings_dict: Dict[str, Any]) -> bool:
        return self._app.start_download(token, settings_dict)

    def cancel_download(self) -> bool:
        return self._app.request_stop()

    def minimize_window(self) -> None:
        if self._app.window is not None and not self._app.is_closing:
            try:
                self._app.window.minimize()
            except Exception as exc:
                logger.debug("Не удалось свернуть окно: %s", exc)

    def close_window(self, force: bool = False) -> None:
        self._app.request_close(force=force)


class MusicDownloaderApp:
    """Контроллер окна pywebview и фоновой загрузки."""

    def __init__(self) -> None:
        self.window_title = f"{APP_TITLE} v{APP_VERSION}"
        self.settings: Dict[str, Any] = load_settings()
        self.logo_data_uri = load_logo_data_uri()
        self.stop_event = threading.Event()
        self._state_lock = threading.Lock()
        self.is_downloading = False
        self.is_closing = False
        self._confirmed_exit = False
        self.window: Optional[webview.Window] = None
        self._icon_handles: List[int] = []
        self.api = DesktopApi(self)

    def run(self) -> None:
        """Создаёт окно pywebview и запускает главный цикл WebView2."""
        html_content = load_ui_html(self.logo_data_uri)
        self.window = webview.create_window(
            title=self.window_title,
            html=html_content,
            js_api=self.api,
            width=560,
            height=575,
            resizable=False,
            frameless=True,
            easy_drag=False,
            background_color="#202020",
        )
        self.window.events.closing += self._on_window_closing

        try:
            webview.start(
                self._on_webview_started,
                gui="edgechromium",
                icon=ICON_FILE if os.path.exists(ICON_FILE) else None,
            )
        except Exception as exc:
            logger.exception("Не удалось запустить WebView2 (edgechromium): %s", exc)
            _show_error_messagebox(
                APP_TITLE,
                "Не удалось инициализировать интерфейс Microsoft Edge WebView2.\n\n"
                "Установите Microsoft Edge WebView2 Runtime с официального сайта "
                "Microsoft и перезапустите приложение.\n\n"
                f"Подробности записаны в download.log ({exc})",
            )
        finally:
            self.is_closing = True
            self.stop_event.set()
            self._destroy_icon_handles()

    def _on_webview_started(self) -> None:
        """Выполняется после запуска движка WebView; проверяет WebView2 и ставит иконку."""
        if getattr(webview, "renderer", None) != "edgechromium":
            logger.error(
                "WebView2 Runtime не обнаружен (активный рендерер: %s).",
                getattr(webview, "renderer", None),
            )
            _show_error_messagebox(
                APP_TITLE,
                "Microsoft Edge WebView2 Runtime не установлен в системе.\n\n"
                "Для работы современного интерфейса требуется WebView2 Runtime "
                "(предустановлен в Windows 11 и доступен для Windows 10).",
            )
            self.quit_app()
            return

        if self.window is not None:
            self.window.events.shown.wait(10)
            if self.is_closing:
                return
            try:
                self._icon_handles = _apply_window_icon(
                    self.window_title,
                    ICON_FILE,
                    getattr(self.window, "native", None),
                )
            except Exception as exc:
                logger.debug("Ошибка установки Win32-иконки: %s", exc)

    def _destroy_icon_handles(self) -> None:
        for handle in self._icon_handles:
            try:
                _user32.DestroyIcon(handle)
            except Exception:
                pass
        self._icon_handles = []

    # --- ЗАКРЫТИЕ ОКНА ---
    def request_close(self, force: bool = False) -> None:
        with self._state_lock:
            downloading = self.is_downloading

        if force or not downloading:
            self.quit_app()
        else:
            self._prompt_exit_in_ui()

    def _prompt_exit_in_ui(self) -> None:
        threading.Thread(
            target=self._eval_js,
            args=("window.appBridge && window.appBridge.onConfirmExit()",),
            daemon=True,
            name="confirm_exit_prompt",
        ).start()

    def _on_window_closing(self) -> bool:
        with self._state_lock:
            downloading = self.is_downloading

        if downloading and not self._confirmed_exit:
            self._prompt_exit_in_ui()
            return False

        self.is_closing = True
        self.stop_event.set()
        return True

    def quit_app(self) -> None:
        self._confirmed_exit = True
        self.is_closing = True
        self.stop_event.set()
        if self.window is not None:
            try:
                self.window.destroy()
            except Exception as exc:
                logger.debug("Ошибка закрытия окна: %s", exc)

    # --- ВЗАИМОДЕЙСТВИЕ С JS ---
    def _eval_js(self, script: str) -> None:
        if self.is_closing or self.window is None:
            return
        try:
            self.window.evaluate_js(script)
        except Exception as exc:
            logger.debug("Ошибка evaluate_js: %s", exc)

    def open_output_dir(self, path: Optional[str] = None) -> bool:
        target = (path or "").strip() or self.settings.get(
            "output_dir", DEFAULT_OUTPUT_DIR
        )
        abs_path = resolve_output_dir(target)
        os.makedirs(abs_path, exist_ok=True)
        try:
            os.startfile(abs_path)
            return True
        except Exception as exc:
            logger.error("Не удалось открыть папку %s: %s", abs_path, exc)
            return False

    # --- ЗАГРУЗКА ---
    def start_download(self, token: str, settings_dict: Dict[str, Any]) -> bool:
        clean_token = (token or "").strip()
        if not clean_token:
            return False

        with self._state_lock:
            if self.is_downloading or self.is_closing:
                return False
            self.is_downloading = True

        normalized = normalize_settings(settings_dict)
        self.settings = normalized
        save_settings(normalized)
        save_token(clean_token)
        self.stop_event.clear()

        threading.Thread(
            target=self._download_worker,
            args=(clean_token, normalized.copy()),
            daemon=True,
            name="download_coordinator",
        ).start()
        return True

    def request_stop(self) -> bool:
        self.stop_event.set()
        return True

    def _download_worker(self, token: str, settings: Dict[str, Any]) -> None:
        output_dir = settings["output_dir"]

        def on_progress(stats: DownloadStats, display_name: str) -> None:
            if self.is_closing:
                return
            payload = json.dumps(
                {
                    "display_name": display_name,
                    "stats": {
                        "total": stats.total,
                        "processed": stats.processed,
                        "downloaded": stats.downloaded,
                        "skipped": stats.skipped,
                        "errors": stats.errors,
                        "cancelled": stats.cancelled,
                    },
                }
            )
            self._eval_js(f"window.appBridge && window.appBridge.onProgress({payload})")

        def on_status(message: str) -> None:
            if self.is_closing:
                return
            msg_json = json.dumps(message)
            self._eval_js(f"window.appBridge && window.appBridge.onStatus({msg_json})")

        try:
            stats = download_liked_tracks(
                token=token,
                output_dir=output_dir,
                threads=settings["threads"],
                embed_covers=settings["embed_covers"],
                lyrics_mode=settings["lyrics_mode"],
                stop_event=self.stop_event,
                progress_callback=on_progress,
                status_callback=on_status,
            )
            if not self.is_closing:
                stats_json = json.dumps(
                    {
                        "total": stats.total,
                        "processed": stats.processed,
                        "downloaded": stats.downloaded,
                        "skipped": stats.skipped,
                        "errors": stats.errors,
                        "cancelled": stats.cancelled,
                    }
                )
                self._eval_js(
                    f"window.appBridge && window.appBridge.onFinished({stats_json})"
                )
                if not stats.cancelled and stats.total > 0:
                    self.open_output_dir(output_dir)
        except Exception as exc:
            logger.exception("Критическая ошибка загрузки: %s", exc)
            if not self.is_closing:
                err_json = json.dumps("Ошибка токена или API (см. download.log)")
                self._eval_js(
                    f"window.appBridge && window.appBridge.onError({err_json})"
                )
        finally:
            with self._state_lock:
                self.is_downloading = False
