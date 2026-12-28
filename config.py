import json
import logging
import os
import sys
from typing import Any, Dict, Optional


def get_app_dir() -> str:
    """Возвращает директорию исполняемого файла (.exe или корня исходников)."""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def get_resource_path(relative_path: str) -> str:
    """Возвращает абсолютный путь к ресурсу с поддержкой PyInstaller (_MEIPASS)."""
    try:
        base_path = sys._MEIPASS  # type: ignore[attr-defined]
    except AttributeError:
        base_path = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base_path, relative_path)


APP_DIR = get_app_dir()
APP_TITLE = "Yandex Music Downloader"
APP_VERSION = "2.0"

LOGO_FILE = get_resource_path("logo.png")
ICON_FILE = get_resource_path("app_icon.ico")
UI_HTML_FILE = get_resource_path("ui.html")

TOKEN_FILE = os.path.join(APP_DIR, "token.txt")
SETTINGS_FILE = os.path.join(APP_DIR, "settings.json")
LOG_FILE = os.path.join(APP_DIR, "download.log")

DEFAULT_OUTPUT_DIR = os.path.join(APP_DIR, "My_Music_Library")
DEFAULT_THREADS = 3
MIN_THREADS = 1
MAX_THREADS = 4
BATCH_SIZE = 50
MAX_FILENAME_LENGTH = 180

LYRICS_MODES = ("off", "mp3", "mp3_lrc")
DEFAULT_LYRICS_MODE = "mp3"

OAUTH_URL = (
    "https://oauth.yandex.ru/authorize"
    "?response_type=token&client_id=23cabbbdc6cd418abb4b39c32c41195d"
)

DEFAULT_SETTINGS: Dict[str, Any] = {
    "output_dir": DEFAULT_OUTPUT_DIR,
    "threads": DEFAULT_THREADS,
    "embed_covers": True,
    "lyrics_mode": DEFAULT_LYRICS_MODE,
}


def setup_logging() -> logging.Logger:
    """Настраивает логирование приложения в файл download.log."""
    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)

    target_log_path = os.path.abspath(LOG_FILE)
    has_file_handler = any(
        isinstance(handler, logging.FileHandler)
        and os.path.abspath(handler.baseFilename) == target_log_path
        for handler in root_logger.handlers
    )

    if not has_file_handler:
        formatter = logging.Formatter(
            fmt="%(asctime)s [%(levelname)s] [%(threadName)s] %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
        file_handler = logging.FileHandler(LOG_FILE, encoding="utf-8")
        file_handler.setLevel(logging.INFO)
        file_handler.setFormatter(formatter)
        root_logger.addHandler(file_handler)

    for noisy_logger in ("urllib3", "requests", "yandex_music"):
        logging.getLogger(noisy_logger).setLevel(logging.WARNING)

    return logging.getLogger("ya_downloader")


def resolve_output_dir(output_dir: Optional[str]) -> str:
    """Преобразует путь папки сохранения в абсолютный, привязанный к APP_DIR."""
    raw = str(output_dir or "").strip()
    if not raw:
        return DEFAULT_OUTPUT_DIR
    if os.path.isabs(raw):
        return os.path.normpath(raw)
    return os.path.normpath(os.path.join(APP_DIR, raw))


def normalize_settings(raw: Dict[str, Any]) -> Dict[str, Any]:
    """Приводит словарь настроек к валидному виду и ограничивает диапазон потоков."""
    settings = DEFAULT_SETTINGS.copy()
    if not isinstance(raw, dict):
        return settings

    settings["output_dir"] = resolve_output_dir(raw.get("output_dir"))

    try:
        threads = int(raw.get("threads", DEFAULT_THREADS))
    except (TypeError, ValueError):
        threads = DEFAULT_THREADS
    settings["threads"] = max(MIN_THREADS, min(MAX_THREADS, threads))

    settings["embed_covers"] = bool(raw.get("embed_covers", True))

    raw_mode = raw.get("lyrics_mode")
    if isinstance(raw_mode, str) and raw_mode.strip().lower() in LYRICS_MODES:
        settings["lyrics_mode"] = raw_mode.strip().lower()
    elif "embed_lyrics" in raw:
        settings["lyrics_mode"] = "mp3" if bool(raw.get("embed_lyrics")) else "off"
    else:
        settings["lyrics_mode"] = DEFAULT_LYRICS_MODE

    return settings


def load_settings() -> Dict[str, Any]:
    """Читает настройки из settings.json или возвращает значения по умолчанию."""
    if not os.path.exists(SETTINGS_FILE):
        return DEFAULT_SETTINGS.copy()

    try:
        with open(SETTINGS_FILE, "r", encoding="utf-8") as file:
            data = json.load(file)
        return normalize_settings(data)
    except Exception as exc:
        logging.getLogger("ya_downloader").warning(
            "Не удалось прочитать %s, используются настройки по умолчанию: %s",
            SETTINGS_FILE,
            exc,
        )
        return DEFAULT_SETTINGS.copy()


def save_settings(settings: Dict[str, Any]) -> None:
    """Сохраняет настройки в settings.json."""
    normalized = normalize_settings(settings)
    try:
        with open(SETTINGS_FILE, "w", encoding="utf-8") as file:
            json.dump(normalized, file, ensure_ascii=False, indent=2)
    except Exception as exc:
        logging.getLogger("ya_downloader").error(
            "Не удалось сохранить %s: %s",
            SETTINGS_FILE,
            exc,
        )


def load_token() -> str:
    """Читает сохранённый OAuth-токен из token.txt."""
    if not os.path.exists(TOKEN_FILE):
        return ""
    try:
        with open(TOKEN_FILE, "r", encoding="utf-8") as file:
            return file.read().strip()
    except Exception as exc:
        logging.getLogger("ya_downloader").warning(
            "Не удалось прочитать %s: %s",
            TOKEN_FILE,
            exc,
        )
        return ""


def save_token(token: str) -> None:
    """Сохраняет OAuth-токен в token.txt."""
    try:
        with open(TOKEN_FILE, "w", encoding="utf-8") as file:
            file.write(token.strip())
    except Exception as exc:
        logging.getLogger("ya_downloader").error(
            "Не удалось сохранить %s: %s",
            TOKEN_FILE,
            exc,
        )
