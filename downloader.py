from concurrent.futures import (
    CancelledError,
    FIRST_COMPLETED,
    Future,
    ThreadPoolExecutor,
    wait,
)
from dataclasses import dataclass
import logging
import os
import re
import threading
from typing import Callable, List, Optional, Set, Tuple

from yandex_music import Artist, Client

from config import (
    BATCH_SIZE,
    DEFAULT_LYRICS_MODE,
    DEFAULT_THREADS,
    LYRICS_MODES,
    MAX_FILENAME_LENGTH,
    resolve_output_dir,
)
from metadata import embed_metadata, fetch_lyrics, save_lrc_file

logger = logging.getLogger("ya_downloader.downloader")

_WINDOWS_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    "COM1", "COM2", "COM3", "COM4", "COM5", "COM6", "COM7", "COM8", "COM9",
    "LPT1", "LPT2", "LPT3", "LPT4", "LPT5", "LPT6", "LPT7", "LPT8", "LPT9",
}

_CODEC_EXTENSION_MAP = {
    "he-aac": "aac",
    "mp4": "m4a",
    "aac-mp4": "m4a",
}


def patch_yandex_music_artist() -> None:
    """Патчит Artist.de_json для UGC-треков, где API возвращает артиста без поля id."""
    if getattr(Artist.de_json, "_ugc_id_patched", False):
        return

    original_de_json = Artist.de_json.__func__

    @classmethod
    def _safe_de_json(cls, data, client):
        if isinstance(data, dict) and "id" not in data:
            data = {**data, "id": 0}
        return original_de_json(cls, data, client)

    _safe_de_json.__func__._ugc_id_patched = True
    Artist.de_json = _safe_de_json


@dataclass
class DownloadStats:
    total: int = 0
    processed: int = 0
    downloaded: int = 0
    skipped: int = 0
    errors: int = 0
    cancelled: bool = False


ProgressCallback = Callable[[DownloadStats, str], None]
StatusCallback = Callable[[str], None]


def sanitize_filename_part(value: str) -> str:
    """Очищает часть имени файла от запрещённых в Windows символов."""
    cleaned = re.sub(r'[\\/*?:"<>|\x00-\x1f]', "", value or "")
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned.strip(" .")


def build_safe_filename(track) -> str:
    """Формирует безопасное имя файла в формате 'Исполнитель - Название'."""
    artists = []
    if getattr(track, "artists", None):
        artists = [a.name.strip() for a in track.artists if getattr(a, "name", None)]

    artist_part = sanitize_filename_part(", ".join(artists)) if artists else ""
    title_part = sanitize_filename_part(getattr(track, "title", None) or "")

    if artist_part and title_part:
        safe_name = f"{artist_part} - {title_part}"
    elif title_part:
        safe_name = f"Unknown - {title_part}"
    elif artist_part:
        safe_name = artist_part
    else:
        safe_name = ""

    safe_name = sanitize_filename_part(safe_name)
    if len(safe_name) > MAX_FILENAME_LENGTH:
        safe_name = safe_name[:MAX_FILENAME_LENGTH].strip(" .")

    if not safe_name:
        safe_name = sanitize_filename_part(str(getattr(track, "id", "track"))) or "track"

    if safe_name.upper() in _WINDOWS_RESERVED_NAMES:
        safe_name = f"_{safe_name}"

    return safe_name


def format_display_name(track) -> str:
    """Возвращает человекочитаемое имя трека для UI и логов."""
    artist_name = "Unknown"
    if getattr(track, "artists", None):
        names = [a.name for a in track.artists if getattr(a, "name", None)]
        if names:
            artist_name = ", ".join(names)
    title = getattr(track, "title", None) or str(getattr(track, "id", "Unknown"))
    return f"{artist_name} — {title}"


def select_best_download_info(track):
    """Выбирает лучший доступный вариант загрузки (приоритет MP3 с макс. битрейтом)."""
    infos = track.get_download_info()
    if not infos:
        return None, None

    valid_infos = [info for info in infos if info is not None]
    if not valid_infos:
        return None, None

    mp3_infos = [info for info in valid_infos if (info.codec or "").lower() == "mp3"]
    if mp3_infos:
        best = max(mp3_infos, key=lambda info: info.bitrate_in_kbps or 0)
        return best, "mp3"

    best = max(valid_infos, key=lambda info: info.bitrate_in_kbps or 0)
    raw_codec = (best.codec or "").strip().lower()
    mapped = _CODEC_EXTENSION_MAP.get(raw_codec, raw_codec)
    ext = re.sub(r"[^a-z0-9]", "", mapped)
    if not ext:
        return None, None
    return best, ext


def _fetch_tracks_batch(
    client: Client,
    chunk_ids: list,
    stop_event: threading.Event,
) -> Tuple[List[object], int]:
    """Загружает одну пачку полных объектов треков с fallback на одиночные запросы."""
    if stop_event.is_set() or not chunk_ids:
        return [], 0

    try:
        batch_tracks = client.tracks(chunk_ids)
        loaded = [track for track in (batch_tracks or []) if track is not None]
        missing = max(0, len(chunk_ids) - len(loaded))
        if missing > 0:
            logger.warning(
                "Батч (%d треков) вернул не все треки: получено %d",
                len(chunk_ids),
                len(loaded),
            )
        return loaded, missing
    except Exception as batch_exc:
        logger.warning(
            "Ошибка батч-загрузки треков (%d шт.), переход к одиночной: %s",
            len(chunk_ids),
            batch_exc,
        )
        tracks: List[object] = []
        metadata_errors = 0
        for tid in chunk_ids:
            if stop_event.is_set():
                break
            try:
                single = client.tracks([tid])
                if single and single[0] is not None:
                    tracks.append(single[0])
                else:
                    metadata_errors += 1
                    logger.error("Пустой ответ API для трека %s", tid)
            except Exception as single_exc:
                metadata_errors += 1
                logger.error("Не удалось загрузить метаданные трека %s: %s", tid, single_exc)

        return tracks, metadata_errors


def _download_single_track(
    track,
    output_dir: str,
    embed_covers: bool,
    lyrics_mode: str,
    stop_event: threading.Event,
    file_lock: threading.Lock,
) -> Tuple[str, str]:
    """Скачивает один трек во временный файл, вшивает теги и атомарно переименовывает.

    Возвращает кортеж (status, display_name), где status: 'downloaded' | 'skipped' | 'cancelled' | 'error'.
    """
    display_name = format_display_name(track)
    if stop_event.is_set():
        return "cancelled", display_name

    base_name = build_safe_filename(track)
    default_mp3_path = os.path.join(output_dir, f"{base_name}.mp3")

    with file_lock:
        if os.path.exists(default_mp3_path):
            logger.info("Пропуск (уже скачан): %s -> %s", display_name, default_mp3_path)
            return "skipped", display_name

    best_info, ext = select_best_download_info(track)
    if best_info is None or ext is None:
        logger.warning("Пропуск (нет доступных форматов для загрузки): %s", display_name)
        return "skipped", display_name

    final_path = os.path.join(output_dir, f"{base_name}.{ext}")
    with file_lock:
        if os.path.exists(final_path):
            logger.info("Пропуск (уже скачан): %s -> %s", display_name, final_path)
            return "skipped", display_name

    if ext != "mp3":
        logger.info(
            "MP3 недоступен для %s, выбран формат %s (%s kbps)",
            display_name,
            ext,
            getattr(best_info, "bitrate_in_kbps", "?"),
        )

    tmp_path = os.path.join(output_dir, f"{base_name}.{threading.get_ident()}.tmp")
    try:
        best_info.download(tmp_path)

        if stop_event.is_set():
            return "cancelled", display_name

        lyrics_text: Optional[str] = None
        is_synced = False
        if lyrics_mode != "off":
            lyrics_text, is_synced = fetch_lyrics(track, stop_event=stop_event)

        if stop_event.is_set():
            return "cancelled", display_name

        if ext == "mp3":
            embed_metadata(
                tmp_path,
                track,
                embed_covers=embed_covers,
                lyrics_text=lyrics_text,
                is_synced_lyrics=is_synced,
                stop_event=stop_event,
            )

        if stop_event.is_set():
            return "cancelled", display_name

        with file_lock:
            if os.path.exists(final_path):
                logger.info("Пропуск (дубликат имени файла): %s -> %s", display_name, final_path)
                return "skipped", display_name
            os.replace(tmp_path, final_path)

        if lyrics_mode == "mp3_lrc" and is_synced and lyrics_text and not stop_event.is_set():
            lrc_path = os.path.join(output_dir, f"{base_name}.lrc")
            try:
                save_lrc_file(lrc_path, lyrics_text)
            except Exception as lrc_exc:
                logger.warning("Не удалось сохранить LRC-файл %s: %s", lrc_path, lrc_exc)

        logger.info(
            "Скачан: %s (%s, %s kbps) -> %s",
            display_name,
            ext,
            getattr(best_info, "bitrate_in_kbps", "?"),
            os.path.basename(final_path),
        )
        return "downloaded", display_name
    except Exception as exc:
        logger.error("Ошибка скачивания %s: %s", display_name, exc)
        return "error", display_name
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def download_liked_tracks(
    token: str,
    output_dir: str,
    threads: int = DEFAULT_THREADS,
    embed_covers: bool = True,
    lyrics_mode: str = DEFAULT_LYRICS_MODE,
    stop_event: Optional[threading.Event] = None,
    progress_callback: Optional[ProgressCallback] = None,
    status_callback: Optional[StatusCallback] = None,
) -> DownloadStats:
    """Авторизуется в API Яндекс.Музыки и скачивает все лайкнутые треки в несколько потоков."""
    patch_yandex_music_artist()
    if lyrics_mode not in LYRICS_MODES:
        lyrics_mode = DEFAULT_LYRICS_MODE
    stop_event = stop_event or threading.Event()
    output_dir = resolve_output_dir(output_dir)
    os.makedirs(output_dir, exist_ok=True)

    logger.info(
        "Старт загрузки: папка=%s, потоков=%d, обложки=%s, тексты=%s",
        output_dir,
        threads,
        embed_covers,
        lyrics_mode,
    )

    if status_callback:
        status_callback("Авторизация...")

    client = Client(token).init()
    client.request.set_timeout(20)
    if status_callback:
        status_callback("Получение списка любимых треков...")

    liked_tracks = client.users_likes_tracks()
    track_ids = [item.track_id for item in (liked_tracks or [])]

    stats = DownloadStats(total=len(track_ids))
    if not track_ids:
        logger.info("Список любимых треков пуст.")
        return stats

    if status_callback:
        status_callback("Подготовка загрузки...")

    stats_lock = threading.Lock()
    file_lock = threading.Lock()
    worker_count = max(1, threads)
    prefetch_threshold = max(worker_count * 3, 12)
    pending: Set[Future] = set()

    def _consume_future(future: Future) -> None:
        try:
            status, display_name = future.result()
        except CancelledError:
            return
        except Exception as exc:
            status, display_name = "error", "Неизвестный трек"
            logger.error("Непредвиденная ошибка потока загрузки: %s", exc)

        if status == "cancelled":
            return

        with stats_lock:
            stats.processed += 1
            if status == "downloaded":
                stats.downloaded += 1
            elif status == "skipped":
                stats.skipped += 1
            elif status == "error":
                stats.errors += 1
            snapshot = DownloadStats(**stats.__dict__)

        if progress_callback:
            progress_callback(snapshot, display_name)

    with ThreadPoolExecutor(max_workers=worker_count, thread_name_prefix="dl") as executor:
        try:
            for start in range(0, len(track_ids), BATCH_SIZE):
                if stop_event.is_set():
                    break

                while len(pending) > prefetch_threshold:
                    if stop_event.is_set():
                        break
                    done, pending = wait(pending, timeout=0.2, return_when=FIRST_COMPLETED)
                    for fut in done:
                        _consume_future(fut)

                if stop_event.is_set():
                    break

                chunk_ids = track_ids[start : start + BATCH_SIZE]
                tracks, metadata_errors = _fetch_tracks_batch(client, chunk_ids, stop_event)

                if metadata_errors > 0:
                    with stats_lock:
                        stats.errors += metadata_errors
                        stats.processed += metadata_errors
                        snapshot = DownloadStats(**stats.__dict__)
                    if progress_callback:
                        progress_callback(
                            snapshot, f"Ошибки загрузки метаданных: {metadata_errors}"
                        )

                if stop_event.is_set():
                    break

                for track in tracks:
                    future = executor.submit(
                        _download_single_track,
                        track,
                        output_dir,
                        embed_covers,
                        lyrics_mode,
                        stop_event,
                        file_lock,
                    )
                    pending.add(future)

            while pending:
                if stop_event.is_set():
                    break
                done, pending = wait(pending, timeout=0.2, return_when=FIRST_COMPLETED)
                for fut in done:
                    _consume_future(fut)
        finally:
            if stop_event.is_set():
                for fut in pending:
                    fut.cancel()

    stats.cancelled = stop_event.is_set()
    logger.info(
        "Завершено (отмена=%s): скачано=%d, пропущено=%d, ошибок=%d",
        stats.cancelled,
        stats.downloaded,
        stats.skipped,
        stats.errors,
    )
    return stats
