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
    """Cache public song metadata in L1 memory + L2 SQLite and bound concurrent encyclopedia lookups."""

    def __init__(self):
        self.cache = {}
        self.lock = threading.Lock()
        self.slots = threading.BoundedSemaphore(8)
        self._inflight = {}

    @staticmethod
    def _clone_info(info):
        if not info:
            return {}
        return {k: (list(v) if isinstance(v, list) else v) for k, v in info.items()}

    def _put_l1_locked(self, song_id, expires_at, info):
        self.cache.pop(song_id, None)
        self.cache[song_id] = (expires_at, info)
        while len(self.cache) > 4096:
            self.cache.pop(next(iter(self.cache)))

    def _fetch_one(self, core, song_id, cookie, csrf):
        now = time.monotonic()
        wait_event = None
        leader = False
        with self.lock:
            cached = self.cache.get(song_id)
            if cached and now < cached[0]:
                self.cache.pop(song_id, None)
                self.cache[song_id] = cached
                return self._clone_info(cached[1]), None
            wait_event = self._inflight.get(song_id)
            if wait_event is None:
                wait_event = threading.Event()
                self._inflight[song_id] = wait_event
                leader = True
        if not leader:
            wait_event.wait(timeout=15.0)
            now2 = time.monotonic()
            with self.lock:
                cached = self.cache.get(song_id)
                if cached and now2 < cached[0]:
                    return self._clone_info(cached[1]), None
            return {}, None
        try:
            with self.slots, core.using_cookie(cookie, csrf):
                result = core.netease_eapi("/api/song/play/about/block/page", {"songId": str(song_id)})
            if core._object(result).get("code") != 200:
                return {}, None
            try:
                parsed = parse_wiki(result)
            except (AttributeError, TypeError, ValueError, OverflowError):
                return {}, None
            info = {}
            for field in ("styles", "tags"):
                info[field] = list(dict.fromkeys(
                    " ".join(value.split())[:64] for value in parsed[field]
                    if isinstance(value, str) and value.strip()
                ))[:12]
            language, bpm = parsed["language"], parsed["bpm"]
            if isinstance(language, str) and language.strip():
                info["language"] = " ".join(language.split())[:32]
            if type(bpm) is int and 0 < bpm <= 400:
                info["bpm"] = bpm
            info = {key: value for key, value in info.items() if value}
            with self.lock:
                self._put_l1_locked(song_id, time.monotonic() + 3600, info)
            return self._clone_info(info), (song_id, info)
        finally:
            with self.lock:
                ev = self._inflight.pop(song_id, None)
            if ev is not None:
                ev.set()

    def _get(self, core, song_id, cookie="", csrf=""):
        info, _ = self._fetch_one(core, song_id, cookie, csrf)
        return info

    def get_many(self, core, ids):
        ids = [sid for sid in dict.fromkeys(ids) if sid is not None]
        if not ids:
            return {}
        now = time.monotonic()
        out = {}
        l1_missing = []
        with self.lock:
            for song_id in ids:
                cached = self.cache.get(song_id)
                if cached and now < cached[0]:
                    self.cache.pop(song_id, None)
                    self.cache[song_id] = cached
                    out[song_id] = self._clone_info(cached[1])
                else:
                    l1_missing.append(song_id)
        if not l1_missing:
            return out

        state = getattr(core, "MUSIC_STATE", None)
        missing = l1_missing
        if state is not None and hasattr(state, "get_cached_song_metadata"):
            try:
                l2_hits = state.get_cached_song_metadata(l1_missing)
            except Exception:
                l2_hits = {}
            if l2_hits:
                exp = time.monotonic() + 3600
                with self.lock:
                    for sid, info in l2_hits.items():
                        self._put_l1_locked(sid, exp, info)
                        out[sid] = self._clone_info(info)
                missing = [sid for sid in l1_missing if sid not in l2_hits]
        if not missing:
            return out

        cookie, csrf = core._active_cookie_and_csrf()
        to_persist = []
        if len(missing) == 1:
            info, persisted = self._fetch_one(core, missing[0], cookie, csrf)
            out[missing[0]] = info
            if persisted is not None:
                to_persist.append(persisted)
        else:
            with ThreadPoolExecutor(max_workers=min(len(missing), 8)) as executor:
                jobs = {song_id: executor.submit(self._fetch_one, core, song_id, cookie, csrf)
                        for song_id in missing}
                for song_id, job in jobs.items():
                    info, persisted = job.result()
                    out[song_id] = info
                    if persisted is not None:
                        to_persist.append(persisted)
        if to_persist and state is not None and hasattr(state, "upsert_cached_song_metadata"):
            try:
                state.upsert_cached_song_metadata(to_persist)
            except Exception:
                pass
        return out


def _weighted_shares(weighted_counter, top=10):
    total = sum(val for val in weighted_counter.values() if val > 0)
    if total <= 0:
        return {}
    ordered = sorted(
        ((k, v) for k, v in weighted_counter.items() if v > 0),
        key=lambda item: (-item[1], item[0]),
    )[:top]
    return {key: round(val / total, 4) for key, val in ordered}


def preference_profile(songs, metadata, *, weights=None, sample_layers=None):
    """Summarize observed and optional layer-weighted taste features across sampled tracks."""
    genres, tags, moods, languages, decades, albums = (Counter() for _ in range(6))
    w_genres, w_moods, w_languages, w_decades = (Counter() for _ in range(4))
    tempos = []
    for song in songs:
        sid = song["id"]
        w = float(weights.get(sid, 1.0)) if weights else 1.0
        if w <= 0:
            w = 1.0
        info = metadata.get(sid, {})
        styles_list = info.get("styles", [])
        tags_list = info.get("tags", [])
        moods_list = [tag for tag in tags_list if tag in _MOOD_TAGS]
        genres.update(styles_list)
        tags.update(tags_list)
        moods.update(moods_list)
        for s in styles_list:
            w_genres[s] += w
        for m in moods_list:
            w_moods[m] += w
        if info.get("language"):
            languages[info["language"]] += 1
            w_languages[info["language"]] += w
        if info.get("bpm"):
            tempos.append(info["bpm"])
        if song.get("year"):
            dec = str(10 * (int(song["year"]) // 10)) + "s"
            decades[dec] += 1
            w_decades[dec] += w
        if song.get("album") and song["album"] != "?":
            albums[song["album"]] += 1
    out = {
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
    if weights is not None:
        out["weighted_styles"] = _weighted_shares(w_genres, top=12)
        out["weighted_moods"] = _weighted_shares(w_moods, top=10)
        out["weighted_languages"] = _weighted_shares(w_languages, top=8)
        out["weighted_decades"] = _weighted_shares(w_decades, top=8)
    if sample_layers is not None:
        out["sample_layers"] = dict(sample_layers)
    return out
