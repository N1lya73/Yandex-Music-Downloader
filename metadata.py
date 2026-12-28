import logging
import os
import re
import threading
from typing import List, Optional, Tuple

import requests
from mutagen.id3 import (
    APIC,
    Encoding,
    ID3,
    SYLT,
    TALB,
    TCON,
    TIT2,
    TPE1,
    USLT,
    error as ID3Error,
)
from mutagen.mp3 import MP3

logger = logging.getLogger("ya_downloader.metadata")

_thread_local = threading.local()

_LRC_TAG_RE = re.compile(r"\[(\d{1,3}):(\d{2})\.(\d{2,3})\]")
_LRCLIB_HEADERS = {"User-Agent": "YandexMusicDownloader/2.0"}
_LRCLIB_TIMEOUT = 6


def get_http_session() -> requests.Session:
    """Возвращает переиспользуемую потокобезопасную (per-thread) HTTP-сессию."""
    session = getattr(_thread_local, "session", None)
    if session is None:
        session = requests.Session()
        _thread_local.session = session
    return session


def has_lrc_timestamps(text: Optional[str]) -> bool:
    """Проверяет наличие LRC-таймкодов вида [mm:ss.xx] или [mm:ss.xxx]."""
    return bool(text and _LRC_TAG_RE.search(text))


def normalize_lrc(lrc_text: str) -> str:
    """Приводит LRC-таймкоды [mm:ss.xxx] к [mm:ss.xx] для совместимости с плеерами."""
    def _replace_tag(match: re.Match) -> str:
        minutes = int(match.group(1))
        seconds = match.group(2)
        centiseconds = match.group(3)[:2]
        return f"[{minutes:02d}:{seconds}.{centiseconds}]"

    normalized = lrc_text.replace("\r\n", "\n").replace("\r", "\n")
    normalized = _LRC_TAG_RE.sub(_replace_tag, normalized)
    return normalized.strip()


def parse_lrc_to_sylt(lrc_text: str) -> List[Tuple[str, int]]:
    """Разбирает LRC-текст в отсортированный список (line_text, timestamp_ms) для SYLT."""
    entries: List[Tuple[str, int]] = []
    if not lrc_text:
        return entries

    for raw_line in lrc_text.splitlines():
        matches = list(_LRC_TAG_RE.finditer(raw_line))
        if not matches:
            continue

        lyric_text = _LRC_TAG_RE.sub("", raw_line).strip()
        for match in matches:
            minutes = int(match.group(1))
            seconds = int(match.group(2))
            frac = match.group(3)
            ms_part = int(frac) * 10 if len(frac) == 2 else int(frac)
            timestamp_ms = (minutes * 60 + seconds) * 1000 + ms_part
            entries.append((lyric_text, timestamp_ms))

    entries.sort(key=lambda item: item[1])
    return entries


def _fetch_yandex_lyrics(track, lyrics_format: str) -> Optional[str]:
    """Запрашивает текст трека из Яндекс.Музыки в указанном формате ('LRC' или 'TEXT')."""
    try:
        lyrics_info = track.get_lyrics(lyrics_format)
        if lyrics_info:
            text = lyrics_info.fetch_lyrics()
            if text and text.strip():
                return text.strip()
    except Exception as exc:
        logger.debug(
            "Текст Яндекс.Музыки (%s) недоступен для %s: %s",
            lyrics_format,
            getattr(track, "title", getattr(track, "id", "unknown")),
            exc,
        )
    return None


def _fetch_lrclib_lyrics(
    track,
    stop_event: Optional[threading.Event] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """Ищет синхронизированный (и запасной plain) текст на LRCLIB.

    Возвращает (synced_lrc, plain_lyrics).
    """
    if stop_event and stop_event.is_set():
        return None, None

    track_name = (getattr(track, "title", None) or "").strip()
    artists = [
        a.name.strip()
        for a in (getattr(track, "artists", None) or [])
        if getattr(a, "name", None) and a.name.strip()
    ]
    if not track_name or not artists:
        return None, None

    artist_query = ", ".join(artists)
    primary_artist = artists[0]

    album_name: Optional[str] = None
    albums = getattr(track, "albums", None)
    if albums:
        album_title = getattr(albums[0], "title", None)
        if album_title and album_title.strip():
            album_name = album_title.strip()

    duration_sec: Optional[int] = None
    duration_ms = getattr(track, "duration_ms", None)
    if duration_ms:
        duration_sec = round(duration_ms / 1000)

    session = get_http_session()
    plain_fallback: Optional[str] = None

    # 1. Точный запрос /api/get
    get_params = {
        "track_name": track_name,
        "artist_name": artist_query,
    }
    if album_name:
        get_params["album_name"] = album_name
    if duration_sec is not None:
        get_params["duration"] = duration_sec

    try:
        resp = session.get(
            "https://lrclib.net/api/get",
            params=get_params,
            headers=_LRCLIB_HEADERS,
            timeout=_LRCLIB_TIMEOUT,
        )
        if resp.status_code == 200:
            data = resp.json()
            if isinstance(data, dict):
                plain = (data.get("plainLyrics") or "").strip()
                if plain:
                    plain_fallback = plain
                synced = (data.get("syncedLyrics") or "").strip()
                if has_lrc_timestamps(synced):
                    return normalize_lrc(synced), plain_fallback
    except Exception as exc:
        logger.debug("LRCLIB /api/get ошибка для '%s - %s': %s", artist_query, track_name, exc)

    if stop_event and stop_event.is_set():
        return None, plain_fallback

    # 2. Поиск /api/search
    search_params = {
        "track_name": track_name,
        "artist_name": primary_artist,
    }
    try:
        resp = session.get(
            "https://lrclib.net/api/search",
            params=search_params,
            headers=_LRCLIB_HEADERS,
            timeout=_LRCLIB_TIMEOUT,
        )
        if resp.status_code == 200:
            items = resp.json()
            if isinstance(items, list):
                synced_candidates = [
                    item
                    for item in items
                    if isinstance(item, dict)
                    and has_lrc_timestamps((item.get("syncedLyrics") or "").strip())
                ]

                best_synced: Optional[dict] = None
                if synced_candidates:
                    if duration_sec is not None:
                        matching = [
                            item
                            for item in synced_candidates
                            if item.get("duration") is not None
                            and abs(float(item["duration"]) - duration_sec) <= 5
                        ]
                        if matching:
                            best_synced = min(
                                matching,
                                key=lambda item: abs(float(item["duration"]) - duration_sec),
                            )
                    else:
                        best_synced = synced_candidates[0]

                if best_synced is not None:
                    if not plain_fallback:
                        plain = (best_synced.get("plainLyrics") or "").strip()
                        if plain:
                            plain_fallback = plain
                    return normalize_lrc(best_synced["syncedLyrics"].strip()), plain_fallback

                if not plain_fallback:
                    for item in items:
                        if not isinstance(item, dict):
                            continue
                        plain = (item.get("plainLyrics") or "").strip()
                        if not plain:
                            continue
                        if duration_sec is not None and item.get("duration") is not None:
                            if abs(float(item["duration"]) - duration_sec) > 5:
                                continue
                        plain_fallback = plain
                        break
    except Exception as exc:
        logger.debug("LRCLIB /api/search ошибка для '%s - %s': %s", primary_artist, track_name, exc)

    return None, plain_fallback


def fetch_lyrics(
    track,
    stop_event: Optional[threading.Event] = None,
) -> Tuple[Optional[str], bool]:
    """Каскадно ищет текст трека: Яндекс LRC -> LRCLIB -> обычный текст.

    Возвращает (text, is_synced).
    """
    if stop_event and stop_event.is_set():
        return None, False

    yandex_plain: Optional[str] = None

    # Шаг 1: Яндекс.Музыка LRC
    ya_lrc_raw = _fetch_yandex_lyrics(track, "LRC")
    if ya_lrc_raw:
        if has_lrc_timestamps(ya_lrc_raw):
            return normalize_lrc(ya_lrc_raw), True
        yandex_plain = ya_lrc_raw

    if stop_event and stop_event.is_set():
        return (yandex_plain, False) if yandex_plain else (None, False)

    # Шаг 2: LRCLIB (синхронизированный текст)
    lrclib_synced, lrclib_plain = _fetch_lrclib_lyrics(track, stop_event=stop_event)
    if lrclib_synced:
        return lrclib_synced, True

    # Шаг 3: Fallback на обычный текст (сначала Яндекс, затем LRCLIB)
    if yandex_plain:
        return yandex_plain, False

    if not (stop_event and stop_event.is_set()):
        ya_text = _fetch_yandex_lyrics(track, "TEXT")
        if ya_text:
            return ya_text, False

    if lrclib_plain:
        return lrclib_plain, False

    return None, False


def save_lrc_file(lrc_path: str, lrc_text: str) -> None:
    """Атомарно сохраняет LRC-файл в UTF-8 через временный файл."""
    tmp_path = f"{lrc_path}.{threading.get_ident()}.tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8", newline="\n") as file:
            file.write(lrc_text.rstrip() + "\n")
        os.replace(tmp_path, lrc_path)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def _fetch_cover_bytes(cover_uri: str) -> Optional[Tuple[bytes, str]]:
    """Загружает обложку 1000x1000 через переиспользуемую HTTP-сессию."""
    cover_url = f"https://{cover_uri.replace('%%', '1000x1000')}"
    session = get_http_session()
    try:
        response = session.get(cover_url, timeout=10)
        response.raise_for_status()
        content_type = (
            response.headers.get("Content-Type", "image/jpeg")
            .split(";")[0]
            .strip()
            .lower()
        )
        if content_type not in ("image/jpeg", "image/png"):
            content_type = "image/jpeg"
        return response.content, content_type
    except Exception as exc:
        logger.warning("Не удалось скачать обложку (%s): %s", cover_url, exc)
        return None


def embed_metadata(
    file_path: str,
    track,
    embed_covers: bool = True,
    lyrics_text: Optional[str] = None,
    is_synced_lyrics: bool = False,
    stop_event: Optional[threading.Event] = None,
) -> None:
    """Записывает ID3v2.3 теги (текстовые, USLT/SYLT, обложка) в MP3-файл."""
    try:
        audio = MP3(file_path, ID3=ID3)
        try:
            audio.add_tags()
        except ID3Error:
            pass

        if getattr(track, "title", None):
            audio.tags.add(TIT2(encoding=3, text=track.title))

        if getattr(track, "artists", None):
            artists_str = ", ".join(a.name for a in track.artists if getattr(a, "name", None))
            if artists_str:
                audio.tags.add(TPE1(encoding=3, text=artists_str))

        if getattr(track, "albums", None):
            album = track.albums[0]
            if getattr(album, "title", None):
                audio.tags.add(TALB(encoding=3, text=album.title))
            if getattr(album, "genre", None):
                audio.tags.add(TCON(encoding=3, text=album.genre))

        audio.tags.delall("USLT")
        audio.tags.delall("SYLT")
        if lyrics_text:
            audio.tags.add(
                USLT(encoding=Encoding.UTF16, lang="rus", desc="", text=lyrics_text)
            )
            if is_synced_lyrics:
                sylt_entries = parse_lrc_to_sylt(lyrics_text)
                if sylt_entries:
                    audio.tags.add(
                        SYLT(
                            encoding=Encoding.UTF16,
                            lang="rus",
                            format=2,
                            type=1,
                            desc="",
                            text=sylt_entries,
                        )
                    )

        if embed_covers and getattr(track, "cover_uri", None) and not (stop_event and stop_event.is_set()):
            cover_result = _fetch_cover_bytes(track.cover_uri)
            if cover_result:
                img_data, mime_type = cover_result
                audio.tags.delall("APIC")
                audio.tags.add(
                    APIC(encoding=0, mime=mime_type, type=3, desc="", data=img_data)
                )

        audio.tags.update_to_v23()
        audio.save(v2_version=3)
    except Exception as exc:
        logger.warning(
            "Ошибка записи ID3-тегов (%s): %s",
            getattr(track, "title", getattr(track, "id", "unknown")),
            exc,
        )
