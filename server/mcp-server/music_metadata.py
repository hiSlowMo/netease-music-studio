"""Shared NetEase encyclopedia lookup and preference summaries."""

import re
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from statistics import median

from together.songinfo import parse_wiki

_MOOD_TAGS = {
    "快乐", "欢快", "治愈", "温暖", "轻松", "放松", "清新", "安静", "平静", "浪漫",
    "甜蜜", "忧郁", "悲伤", "伤感", "孤独", "思念", "怀旧", "感动", "兴奋", "活力", "激昂",
}

_COVER_URL = re.compile(r"https?://p[0-9]+\.music\.126\.net/[a-zA-Z0-9_./%?=&!~\-]+")


def catalog_id(value):
    if type(value) is str and 0 < len(value) <= 20 and value.isascii() and value.isdecimal():
        value = int(value)
    return value if type(value) is int and 0 < value < 10 ** 20 else None


def cover_url(value):
    if isinstance(value, str) and len(value) <= 2048 and _COVER_URL.fullmatch(value):
        return "https://" + value.partition("://")[2]
    return None


def playback_track(song):
    """Normalize catalog or local NetEase queue rows without copying private source fields."""
    song_id = catalog_id(song.get("id"))
    album = song.get("al") or song.get("album")
    album = album if isinstance(album, dict) else {}
    artists = song.get("ar") or song.get("artists")
    names = [entry["name"][:200] for entry in artists
             if isinstance(entry, dict) and isinstance(entry.get("name"), str)
             and entry["name"].strip()] if isinstance(artists, list) else []
    duration = song.get("dt") or song.get("duration")
    text = {"title": song.get("name"), "artist": ", ".join(names), "album": album.get("name")}
    fields = {"song_id": song_id, "album_id": catalog_id(album.get("id")),
              "cover_url": cover_url(album.get("picUrl")),
              "duration_seconds": duration / 1000 if type(duration) is int and 0 < duration <= 86400000 else None}
    return {**{key: value[:512] for key, value in text.items() if isinstance(value, str) and value.strip()},
            **{key: value for key, value in fields.items() if value is not None}}


class SongMetadata:
    """Cache public song metadata and bound concurrent encyclopedia lookups."""

    def __init__(self):
        self.cache = {}
        self.lock = threading.Lock()
        self.slots = threading.BoundedSemaphore(4)

    def _get(self, core, song_id, cookie, csrf):
        now = time.monotonic()
        with self.lock:
            cached = self.cache.get(song_id)
            if cached and now < cached[0]:
                return cached[1]
        with self.slots, core.using_cookie(cookie, csrf):
            result = core.netease_eapi("/api/song/play/about/block/page", {"songId": str(song_id)})
        if core._object(result).get("code") != 200:
            return {}
        try:
            parsed = parse_wiki(result)
        except (AttributeError, TypeError, ValueError, OverflowError):
            return {}
        info = {}
        for field in ("styles", "tags"):
            info[field] = list(dict.fromkeys(value for value in parsed[field]
                                             if isinstance(value, str) and value.strip()))
        language, bpm = parsed["language"], parsed["bpm"]
        if isinstance(language, str) and language.strip():
            info["language"] = language
        if type(bpm) is int and 0 < bpm <= 400:
            info["bpm"] = bpm
        info = {key: value for key, value in info.items() if value}
        with self.lock:
            self.cache[song_id] = (now + 3600, info)
            if len(self.cache) > 512:
                self.cache.pop(next(iter(self.cache)))
        return info

    def get_many(self, core, ids):
        ids = list(dict.fromkeys(ids))
        if not ids:
            return {}
        cookie, csrf = core._active_cookie_and_csrf()
        with ThreadPoolExecutor(max_workers=min(len(ids), 4)) as executor:
            jobs = {song_id: executor.submit(self._get, core, song_id, cookie, csrf)
                    for song_id in ids}
            return {song_id: job.result() for song_id, job in jobs.items()}


def preference_profile(songs, metadata):
    """Summarize only fields present in the sampled tracks."""
    genres, tags, moods, languages, decades, albums = (Counter() for _ in range(6))
    tempos = []
    for song in songs:
        info = metadata.get(song["id"], {})
        genres.update(info.get("styles", []))
        tags.update(info.get("tags", []))
        moods.update(tag for tag in info.get("tags", []) if tag in _MOOD_TAGS)
        if info.get("language"):
            languages[info["language"]] += 1
        if info.get("bpm"):
            tempos.append(info["bpm"])
        if song.get("year"):
            decades[str(10 * (int(song["year"]) // 10)) + "s"] += 1
        if song.get("album") and song["album"] != "?":
            albums[song["album"]] += 1
    return {
        "sampled_songs": len(songs),
        "songs_with_encyclopedia_metadata": sum(bool(metadata.get(song["id"])) for song in songs),
        "styles": dict(genres.most_common(10)),
        "tags": dict(tags.most_common(10)),
        "moods": dict(moods.most_common(10)),
        "languages": dict(languages.most_common(10)),
        "decades": dict(decades.most_common(10)),
        "albums": dict(albums.most_common(10)),
        "tempo_bpm": ({"median": median(tempos), "min": min(tempos), "max": max(tempos),
                       "sample_size": len(tempos)} if tempos else None),
    }
