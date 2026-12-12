"""Spotify-inspired, self-evolving, LLM-collaborative recommendation engine."""

import hashlib
import math
import os
import re
import sqlite3
import threading
import time
import unicodedata
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from listening import event_timestamp
from music_eval import evaluate_offline_history
from music_evidence import (
    analyze_listening_sessions,
    build_history_index,
    build_song_identity,
    canonical_artist as _canonical_artist,
    canonical_title as _canonical_title,
    compute_candidate_relations,
    evaluate_listening_evidence,
    extract_aliases,
    extract_music_features,
)
from music_metadata import _MOOD_TAGS, preference_profile
from music_state import (
    BANDIT_HALF_LIVES,
    EVENT_ORIGINS,
    EXPOSURE_STAGES,
    FEEDBACK_WEIGHTS,
    RATING_TO_ACTION,
    TIER_ALIASES,
    normalize_agent_name,
)

ALGORITHM_VERSION = "adaptive-mmr-bandit-v4.4"
EVIDENCE_LEVELS = frozenset({"compact", "standard", "verbose"})
STRATEGY_VARIANTS = frozenset({"mcp_raw", "llm_reranked", "llm_curated"})

DISCOVERY_GENRES = (
    "R&B/Soul", "电子", "爵士", "民谣", "摇滚", "说唱", "另类/独立", "后摇",
    "英伦", "朋克", "复古", "蓝调", "拉丁", "世界音乐", "雷鬼", "民族", "古典",
)

_LANGUAGE_NORM = {
    "华语": "华语", "国语": "华语", "中文": "华语", "普通话": "华语", "汉语": "华语",
    "mandarin": "华语", "chinese": "华语", "c-pop": "华语", "cpop": "华语",
    "粤语": "粤语", "广东话": "粤语", "cantonese": "粤语",
    "日语": "日语", "日本": "日语", "日文": "日语", "japanese": "日语", "j-pop": "日语", "jpop": "日语",
    "英语": "英语", "英文": "英语", "欧美": "英语", "english": "英语",
    "韩语": "韩语", "韩文": "韩语", "韩国": "韩语", "korean": "韩语", "k-pop": "韩语", "kpop": "韩语",
    "纯音乐": "纯音乐", "器乐": "纯音乐", "无词": "纯音乐", "instrumental": "纯音乐",
}
_LANGUAGE_TO_CATEGORY = {
    "华语": "华语",
    "粤语": "粤语",
    "日语": "日语",
    "英语": "欧美",
    "韩语": "韩语",
}

_INSTRUMENTAL_VARIANT_RE = re.compile(
    r"(?:(?:[\(\[（【]\s*|\s*[-–—]\s*)"
    r"(?:伴奏|纯伴奏|伴奏版|消音|卡拉\s*ok|instrumental|off\s*vocal|karaoke|minus\s*one)"
    r"(?:\s*[\)\]）】]|\s*$))"
    r"|(?:type\s*beat\b|free\s*beat\b|已售断?|已买断)",
    re.IGNORECASE,
)
_SECONDARY_VERSION_RE = re.compile(
    r"(?:[\(\[（【]\s*|\s*[-–—]\s*)"
    r"(?:live(?:\s+[^)\]）】]*)?|remaster(?:ed)?(?:\s+\d{4})?|acoustic(?:\s+[^)\]）】]*)?|"
    r"demo(?:\s+[^)\]）】]*)?|remix(?:\s+[^)\]）】]*)?|radio\s*edit|single\s*edit|short\s*edit|dj版?|speed\s*up|"
    r"伴奏|纯伴奏|伴奏版|消音|卡拉\s*ok|instrumental|off\s*vocal|karaoke|"
    r"现场版?|吉他版|钢琴版|清唱版|纯音乐版?|重制版?|重置版?|"
    r"explicit|clean|bonus\s*track)"
    r"(?:\s*[\)\]）】]|\s*$)",
    re.IGNORECASE,
)
_CTRL_WS_RE = re.compile(r"[\x00-\x1f\x7f]+")


def _sanitize_text(text, *, max_len=200):
    if not isinstance(text, str):
        return ""
    cleaned = " ".join(_CTRL_WS_RE.sub(" ", text).split())
    return cleaned[:max_len]

_LIKED_DETAILS_CACHE = {}
_LIKED_DETAILS_LOCK = threading.Lock()
_LIKED_DETAILS_TTL = 600.0

_OWNED_LIBRARY_CACHE = {}
_OWNED_LIBRARY_LOCK = threading.Lock()
_OWNED_LIBRARY_TTL = 600.0

_NON_MUSIC_FUNCTIONAL_RE = re.compile(
    r"(?:\b\d{2,4}\s*hz\b|binaural|isochronic|solfeggio|"
    r"(?:alpha|theta|delta|gamma|brain)\s*waves?|"
    r"(?:white|pink|brown)\s*noise|asmr\b|"
    r"(?:deep\s*)?sleep\s*(?:sounds?|music|aid|waves?)|sounds?\s*for\s*sleep|"
    r"(?:rain|ocean|nature|water|wind|fireplace)\s*sounds?|"
    r"(?:guided\s*)?meditation|lullaby\s*for\s*sleep|podcast|"
    r"脑波|阿尔法波|α波|θ波|δ波|白噪音|粉红噪音|棕噪音|助眠|深睡|深度睡眠|睡眠音乐|"
    r"催眠|失眠|冥想|正念|雨声|海浪声|雷雨声|篝火声|木鱼|"
    r"有声书|相声|评书|广播剧|朗诵|睡前故事|哄睡|宝宝睡前)",
    re.IGNORECASE,
)
_STUDY_BG_PLAYLIST_RE = re.compile(
    r"(?:沉浸式学习|沉浸式备考|埋头刷题|刷题|自习室|考前必备|考前减压|专注力训练|学习专用背景)",
    re.IGNORECASE,
)
_CALM_MOODS = frozenset({"安静", "平静", "放松", "治愈", "夜晚", "午休", "清晨"})
_ENERGETIC_TAGS = frozenset({"兴奋", "激昂", "活力", "酒吧", "运动", "燥热", "摇滚", "劲爆"})
_HIGH_ENERGY_STYLES = frozenset({"重金属", "金属", "朋克", "硬摇滚", "嘻哈说唱", "说唱", "电子-dubstep", "电子-brostep"})
_BROAD_MACRO_STYLES = frozenset({"流行", "摇滚", "嘻哈说唱", "说唱", "电子", "民谣", "r&b", "轻音乐", "另类/独立", "原声带"})

_CLASSICAL_HINTS = (
    "古典", "钢琴曲", "交响", "奏鸣曲", "协奏曲", "巴赫", "莫扎特", "肖邦", "贝多芬",
    "bach", "mozart", "chopin", "beethoven", "debussy", "classical",
)

_TAG_CONCEPT_KEYWORDS = (
    (("怀旧", "成熟", "老歌", "年代感", "复古"), ("怀旧", "经典", "老歌", "复古")),
    (("民谣", "folk"), ("民谣", "folk")),
    (("轻音乐", "纯音乐", "古典", "器乐"), ("轻音乐", "纯音乐", "古典", "钢琴", "器乐")),
    (("实验", "氛围", "环境"), ("实验", "氛围", "ambient", "电子")),
    (("电子", "电音", "edm"), ("电子", "电音", "蒸汽波", "合成器")),
    (("说唱", "嘻哈", "rap", "hip"), ("说唱", "嘻哈", "rap", "hip-hop")),
    (("r&b", "灵魂", "soul"), ("r&b", "soul", "灵魂")),
    (("摇滚", "朋克", "emo"), ("摇滚", "朋克", "emo", "另类", "独立")),
)

MOOD_CATEGORIES = frozenset({
    "怀旧", "清新", "浪漫", "伤感", "治愈", "放松", "孤独", "感动", "兴奋", "快乐", "安静", "思念",
    "夜晚", "清晨", "学习", "工作", "午休", "下午茶", "地铁", "驾车", "运动", "旅行", "散步", "酒吧",
})

RECALL_SOURCES = (
    "similar", "daily", "private_radar", "personal_fm", "category", "related_album", "llm_candidate",
)

MODE_DEFAULT_NOVELTY = {
    "familiar": 0.15,
    "balanced": 0.45,
    "explore": 0.78,
}

TEMPO_BANDS = {
    "slow": (40, 92, 74),
    "medium": (88, 128, 108),
    "fast": (122, 220, 142),
}

_DECADE_RE = re.compile(r"^[12][0-9]{2}0s$")
_SHORT_TERM_HALF_LIFE = 14 * 86400.0
_MAX_METADATA_ENRICH = 36


def _style_family(style):
    clean = _norm(style)
    if not clean:
        return ""
    for sep in ("-", "/", "—", "·"):
        if sep in clean:
            return clean.split(sep, 1)[0].strip()
    return clean


def _known_style_families(profile, bandit):
    exact = set()
    families = set()
    for style in (profile.get("styles") or {}):
        norm = _norm(style)
        if norm:
            exact.add(norm)
            families.add(_style_family(norm))
    for style_key, metrics in (bandit.get("style") or {}).items():
        if metrics.get("affinity", 0.0) >= 0.08:
            exact.add(style_key)
            families.add(_style_family(style_key))
    return exact, families


def _norm(text):
    return " ".join(text.strip().split()).casefold() if isinstance(text, str) and text.strip() else ""


def _norm_languages(lang):
    clean = _norm(lang)
    if not clean:
        return []
    if clean in _LANGUAGE_NORM:
        return [_LANGUAGE_NORM[clean]]
    found = []
    for tok in re.split(r"[/,、;\s|]+", clean):
        if tok in _LANGUAGE_NORM and _LANGUAGE_NORM[tok] not in found:
            found.append(_LANGUAGE_NORM[tok])
    for key, canon in _LANGUAGE_NORM.items():
        if len(key) >= 2 and key in clean and canon not in found:
            found.append(canon)
    return found or [clean]


def _norm_language(lang):
    langs = _norm_languages(lang)
    return langs[0] if langs else ""


def _is_instrumental_variant(title):
    return bool(isinstance(title, str) and _INSTRUMENTAL_VARIANT_RE.search(title))


def _is_secondary_version(title):
    return bool(isinstance(title, str) and _SECONDARY_VERSION_RE.search(title))


def _work_keys(title, artist_list, *, aliases=()):
    norm_artists = [token for a in (artist_list or ()) if (token := _canonical_artist(a))]
    if not norm_artists:
        return set()
    titles = [title, *(aliases or ())]
    keys = set()
    for raw_t in titles:
        canon_title = _canonical_title(raw_t)
        if not canon_title or (len(canon_title) == 1 and canon_title.isascii()):
            continue
        for art in norm_artists[:3]:
            keys.add((canon_title, art))
        if len(norm_artists) > 1:
            keys.add((canon_title, tuple(sorted(set(norm_artists)))))
    return keys


def invalidate_owned_library_cache():
    """Clear cached owned-playlist IDs/titles after any local playlist mutation."""
    with _OWNED_LIBRARY_LOCK:
        _OWNED_LIBRARY_CACHE.clear()


def invalidate_account_caches():
    """Clear all in-memory per-account caches when switching or reloading credentials."""
    with _OWNED_LIBRARY_LOCK:
        _OWNED_LIBRARY_CACHE.clear()
    with _LIKED_DETAILS_LOCK:
        _LIKED_DETAILS_CACHE.clear()


def _resolve_account_identity(core):
    """Resolve (uid, verified_owner, has_account_context), preferring verified cookie UID over NETEASE_UID."""
    has_cookie = bool(core._parse_cookie(core.current_cookie()).get("MUSIC_U"))
    verified_owner = core._verified_playback_uid() if has_cookie else None
    if verified_owner is not None:
        return str(verified_owner), verified_owner, True
    raw_uid = core.get_uid()
    has_account_context = bool(raw_uid or has_cookie)
    if verified_owner is None and has_account_context and not has_cookie:
        verified_owner = core._verified_playback_uid()
    uid = str(verified_owner) if verified_owner is not None else raw_uid
    return uid, verified_owner, has_account_context


def _is_non_music_audio(title="", artists=(), album="", playlist_name="", *,
                        allow_functional=False, allow_study_bg=False):
    if not allow_functional:
        haystack = " ".join((
            str(title or ""),
            " ".join(str(a or "") for a in (artists or ())),
            str(album or ""),
            str(playlist_name or ""),
        ))
        if _NON_MUSIC_FUNCTIONAL_RE.search(haystack):
            return True
    if not allow_study_bg and playlist_name:
        if _STUDY_BG_PLAYLIST_RE.search(str(playlist_name)):
            return True
    return False


def _fetch_owned_playlists_cached(core, generation, uid, liked_ids_set):
    """Fetch all track IDs, summaries, and playlist memberships across the user's own playlists."""
    if not uid:
        return set(), {}, {}, False
    cache_key = (generation, str(uid))
    now = time.monotonic()
    with _OWNED_LIBRARY_LOCK:
        cached = _OWNED_LIBRARY_CACHE.get(cache_key)
        if cached and now < cached[0]:
            _OWNED_LIBRARY_CACHE.pop(cache_key, None)
            _OWNED_LIBRARY_CACHE[cache_key] = cached
            return cached[1]
    pls_raw = core.netease_weapi('/user/playlist', {'uid': uid, 'limit': 100})
    rows = core._record_list(core._object(pls_raw).get('playlist'), id_key='id')
    if core._object(pls_raw).get('code') != 200 or rows is None:
        return set(), {}, {}, False
    owned_pids = [
        core._positive_int(row.get("id"))
        for row in rows
        if str(row.get("userId")) == str(uid) and row.get("specialType") != 5
    ]
    owned_pids = [pid for pid in owned_pids if pid is not None][:25]
    if not owned_pids:
        result = (set(), {}, {}, True)
        with _OWNED_LIBRARY_LOCK:
            _OWNED_LIBRARY_CACHE.pop(cache_key, None)
            _OWNED_LIBRARY_CACHE[cache_key] = (now + _OWNED_LIBRARY_TTL, result)
            while len(_OWNED_LIBRARY_CACHE) > 8:
                _OWNED_LIBRARY_CACHE.pop(next(iter(_OWNED_LIBRARY_CACHE)))
        return result

    cookie, csrf = core._active_cookie_and_csrf()
    pinned_gen = getattr(core._COOKIE_OVERRIDE, "generation", None)

    def _load_one(pid):
        with core.using_cookie(cookie, csrf, generation=pinned_gen):
            detail, err = core._playlist_details(pid)
            return detail if not err and isinstance(detail, dict) else None

    owned_ids = set()
    owned_songs = {}
    owned_song_playlists = {}
    failed_playlists = 0
    with ThreadPoolExecutor(max_workers=min(len(owned_pids), 6)) as executor:
        for pid, detail in zip(owned_pids, executor.map(_load_one, owned_pids)):
            if not detail:
                failed_playlists += 1
                continue
            pl_name = _sanitize_text(detail.get("name") or "?", max_len=120) or "?"
            pl_info = {"playlist_id": core._positive_int(detail.get("id")) or pid, "name": pl_name}
            for tr in (detail.get("tracks") or ()):
                if isinstance(tr, dict):
                    tid = core._positive_int(tr.get("id"))
                    if tid is not None:
                        owned_ids.add(tid)
                        owned_songs.setdefault(tid, tr)
                        pls = owned_song_playlists.setdefault(tid, [])
                        if pl_info not in pls:
                            pls.append(pl_info)
            for row in (detail.get("trackIds") or ()):
                if isinstance(row, dict):
                    tid = core._positive_int(row.get("id"))
                    if tid is not None:
                        owned_ids.add(tid)
                        pls = owned_song_playlists.setdefault(tid, [])
                        if pl_info not in pls:
                            pls.append(pl_info)

    # Batch-fetch title/artist metadata for remaining owned tracks (1 request) so cross-ID work keys match too.
    missing_for_keys = [sid for sid in owned_ids if sid not in owned_songs and sid not in liked_ids_set][:500]
    if missing_for_keys:
        for song in core._song_details(missing_for_keys):
            sid = core._positive_int(song.get("id"))
            if sid is not None:
                owned_songs[sid] = song

    if failed_playlists > 0:
        return (owned_ids, owned_songs, owned_song_playlists, False)

    result = (owned_ids, owned_songs, owned_song_playlists, True)
    with _OWNED_LIBRARY_LOCK:
        _OWNED_LIBRARY_CACHE.pop(cache_key, None)
        _OWNED_LIBRARY_CACHE[cache_key] = (now + _OWNED_LIBRARY_TTL, result)
        while len(_OWNED_LIBRARY_CACHE) > 8:
            _OWNED_LIBRARY_CACHE.pop(next(iter(_OWNED_LIBRARY_CACHE)))
    return result


def _fetch_liked_details_cached(core, generation, uid, liked_ids):
    if not liked_ids:
        return {}
    sample_ids = list(dict.fromkeys(liked_ids))[:1000]
    cache_key = (generation, str(uid), len(sample_ids), tuple(sample_ids[:5]), tuple(sample_ids[-3:]))
    now = time.monotonic()
    with _LIKED_DETAILS_LOCK:
        cached = _LIKED_DETAILS_CACHE.get(cache_key)
        if cached and now < cached[0]:
            _LIKED_DETAILS_CACHE.pop(cache_key, None)
            _LIKED_DETAILS_CACHE[cache_key] = cached
            return cached[1]
    details = {}
    for song in core._song_details(sample_ids):
        sid = core._positive_int(song.get("id"))
        if sid is not None:
            details[sid] = song
    with _LIKED_DETAILS_LOCK:
        _LIKED_DETAILS_CACHE.pop(cache_key, None)
        _LIKED_DETAILS_CACHE[cache_key] = (now + _LIKED_DETAILS_TTL, details)
        while len(_LIKED_DETAILS_CACHE) > 8:
            _LIKED_DETAILS_CACHE.pop(next(iter(_LIKED_DETAILS_CACHE)))
    return details


def _parse_str_list(value, *, name, max_items, max_len, pattern=None):
    if value is None:
        return [], None
    if not isinstance(value, list) or len(value) > max_items:
        return None, {"error": f"{name} must be an array of up to {max_items} strings"}
    out, seen = [], set()
    for item in value:
        if not isinstance(item, str) or not item.strip() or len(item.strip()) > max_len:
            return None, {"error": f"Each item in {name} must be a non-empty string (max {max_len} characters)"}
        clean = " ".join(item.strip().split())
        if pattern and not pattern.fullmatch(clean):
            return None, {"error": f"Invalid format in {name}: {clean}"}
        key = clean.casefold()
        if key not in seen:
            seen.add(key)
            out.append(clean)
    return out, None


def _parse_llm_candidates(core, value):
    if value is None:
        return [], None
    if not isinstance(value, list) or len(value) > 15:
        return None, {"error": "llm_candidates must be an array of up to 15 items"}
    out, seen = [], set()
    for item in value:
        if isinstance(item, dict):
            song_id = core._positive_int(item.get("song_id"))
            reason = item.get("reason")
            confidence = item.get("confidence", 1.0)
            if song_id is None:
                return None, {"error": "Each llm_candidates entry requires a positive integer song_id"}
            if reason is not None and (not isinstance(reason, str) or len(reason.strip()) > 240):
                return None, {"error": "llm_candidates reason must be a string of up to 240 characters"}
            if isinstance(confidence, bool) or not isinstance(confidence, (int, float)) or not 0.5 <= float(confidence) <= 1.5:
                return None, {"error": "llm_candidates confidence must be a number between 0.5 and 1.5"}
            clean_reason = reason.strip() if isinstance(reason, str) and reason.strip() else None
            conf = float(confidence)
        else:
            song_id = core._positive_int(item)
            if song_id is None:
                return None, {"error": "Each llm_candidates item must be a positive song_id or {song_id, reason, confidence}"}
            clean_reason, conf = None, 1.0
        if song_id not in seen:
            seen.add(song_id)
            out.append({"song_id": song_id, "reason": clean_reason, "confidence": conf})
    return out, None


def _song_decade(year):
    try:
        y = int(year)
    except (TypeError, ValueError):
        return None
    return f"{(y // 10) * 10}s" if 1900 <= y <= 2099 else None


def _base_channel_score(source, familiar_artist, novelty, confidence=1.0):
    if source == "similar":
        base = 2.25 if familiar_artist else (2.55 + 0.25 * novelty)
    elif source == "llm_candidate":
        base = 2.20 + 0.20 * novelty
        return base * (0.75 + 0.25 * float(confidence))
    elif source == "private_radar":
        base = 2.15 if familiar_artist else 2.20
    elif source == "personal_fm":
        base = 2.00 if familiar_artist else (2.15 + 0.15 * novelty)
    elif source == "daily":
        base = (2.25 - 0.30 * novelty) if familiar_artist else (1.50 + 0.25 * novelty)
    elif source == "related_album":
        base = 1.70 if familiar_artist else (2.35 + 0.35 * novelty)
    elif source == "category":
        base = 1.65 if familiar_artist else (1.95 + 0.30 * novelty)
    else:
        base = 1.5
    return base * confidence


def _bandit_channel_multiplier(bandit_sources, source, novelty):
    entry = bandit_sources.get(source)
    if not entry:
        # Unseen channel gets a mild UCB curiosity bonus when novelty is high.
        return 1.0 + novelty * 0.08
    return max(0.55, min(1.55, 1.0 + 0.45 * entry["affinity"] + novelty * 0.35 * entry["uncertainty"]))


def _pick_exploration_genres(profile, bandit_styles, bandit_tags=None, cooldowns=None, *,
                             count=1, now=None, day_bucket=0, context_key=""):
    known = {text.casefold() for text in (*profile.get("styles", {}), *profile.get("tags", {}))}
    for key, metrics in (bandit_styles or {}).items():
        if metrics.get("affinity", 0.0) >= 0.15:
            known.add(key)
    unexplored = [
        genre for genre in DISCOVERY_GENRES
        if not any(genre.casefold() in style or _style_family(genre) == _style_family(style) for style in known)
    ]
    if not unexplored:
        # If the user's taste already covers all core categories, rotate across all discovery
        # categories weighted by Bandit feedback and cooldown so exploration never stalls.
        unexplored = list(DISCOVERY_GENRES)

    def genre_penalty(genre):
        g_low = genre.casefold()
        fam = _style_family(g_low)
        scores = []
        for source_map in (bandit_styles or {}, bandit_tags or {}):
            for key, metrics in source_map.items():
                if g_low in key or key in g_low or (fam and fam in key):
                    scores.append((metrics["affinity"], metrics["uncertainty"]))
        if not scores:
            return None
        avg_aff = sum(a for a, _ in scores) / len(scores)
        avg_unc = sum(u for _, u in scores) / len(scores)
        return avg_aff, avg_unc

    non_disliked = [
        genre for genre in unexplored
        if (gp := genre_penalty(genre)) is None or gp[0] >= -0.05
    ]
    candidates = non_disliked or unexplored
    now_ts = float(time.time() if now is None else now)
    cooldown_map = cooldowns or {}

    def rank_key(item):
        idx, genre = item
        gp = genre_penalty(genre)
        base = 0.14 if gp is None else (gp[0] + 0.35 * gp[1])
        cd = cooldown_map.get(genre)
        if cd:
            age = max(0.0, now_ts - float(cd.get("last_explored_at", 0.0)))
            cnt = min(int(cd.get("explore_count", 1)), 6)
            # Strong 3-day cooldown decay + gentle count pressure ensures real rotation across runs.
            base -= 1.60 * math.exp(-age / (3 * 86400.0)) + 0.20 * cnt
        seed_salt = f"{day_bucket}:{context_key}:cat:{genre}" if context_key else f"{day_bucket}:cat:{genre}"
        tie = int.from_bytes(hashlib.sha256(seed_salt.encode("utf-8")).digest()[:4], "big")
        # Keep deterministic tie jitter small (~0.06) globally, and wider (~0.24) across distinct seed contexts
        # so different seed runs rotate exploration categories cleanly while still honoring dislikes and cooldowns.
        jitter = (tie / 0xFFFFFFFF) * (0.24 if context_key else 0.06)
        return (base + jitter, -idx)

    ranked = sorted(enumerate(candidates), key=rank_key, reverse=True)
    picked = []
    seen_families = set()
    for _, genre in ranked:
        fam = _style_family(genre)
        if fam in seen_families and len(picked) < count and len(ranked) > count:
            continue
        picked.append(genre)
        seen_families.add(fam)
        if len(picked) >= count:
            break
    return picked


def _daily_tie_break(song_id, mode, day_bucket, context_key=""):
    raw = f"{day_bucket}:{context_key}:{mode}:{song_id}" if context_key else f"{day_bucket}:{mode}:{song_id}"
    digest = hashlib.sha256(raw.encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big")


def _fatigue_penalty(impression, now, *, pool_impression=None):
    """Differentiate exposure rotation fatigue across unrated, audited/okay, liked, and disliked states."""
    if impression:
        age = max(0.0, now - float(impression["last_shown_at"]))
        shown = max(0, int(impression.get("shown_count", 1)))
        if not shown:
            return 0.0
        conv = int(impression.get("converted", 0) or 0)
        if conv == 1:
            # Explicitly liked/saved: zero long-term fatigue; mild 12h spacing to avoid back-to-back repeats.
            return 0.25 if age < 12 * 3600 else 0.0
        if conv == -1:
            # Explicitly disliked / vetoed / skipped: strong repeat suppression on top of negative bandit weight.
            return min(4.5, 1.50 + 0.50 * shown) if age < 14 * 86400 else 0.80
        if conv == 2:
            # Played/audited or neutral 'okay' without positive endorsement: gentler rotation fatigue than unrated.
            if age < 36 * 3600:
                return min(3.2, 0.55 * shown)
            if age < 5 * 86400:
                return min(2.0, 0.30 * shown)
            if age < 14 * 86400:
                return min(1.0, 0.15 * shown)
            return 0.0
        # conv == 0 (or legacy -2): exposed but unrated & unplayed -> full progressive daily-rotation fatigue.
        excess = max(0, shown - 2)
        if age < 36 * 3600:
            return min(6.8, 0.95 * shown + 0.70 * excess)
        if age < 5 * 86400:
            return min(5.2, 0.65 * shown + 0.45 * excess)
        if age < 14 * 86400:
            return min(3.0, 0.30 * shown + 0.20 * excess)
        return 0.0
    if pool_impression:
        age = max(0.0, now - float(pool_impression["last_shown_at"]))
        shown = min(max(0, int(pool_impression.get("shown_count", 1))), 4)
        if not shown:
            return 0.0
        # Soft cross-run rotation for unpicked candidate_pool repeats (zero taste/bandit impact).
        if age < 36 * 3600:
            return round(0.55 * shown, 4)
        if age < 5 * 86400:
            return round(0.30 * shown, 4)
    return 0.0


def _compute_taste_weights(core, weekly_records, all_time_records, recent_records, now):
    weekly_artists, weekly_songs, weekly_counts = core._rank_play_records(weekly_records or [])
    all_artists, all_songs, all_counts = core._rank_play_records(all_time_records or [])

    short_term = Counter()
    for name, plays in weekly_artists.items():
        short_term[name] += float(plays)
    recent_song_ids = set()
    for record, song in (recent_records or [])[:100]:
        sid = core._positive_int(song.get("id"))
        if sid is not None:
            recent_song_ids.add(sid)
        ts = event_timestamp(record) if isinstance(record, dict) else None
        decay = (0.5 ** (max(0.0, now - ts) / _SHORT_TERM_HALF_LIFE)) if ts else 0.7
        for name in core._song_artist_names(song):
            short_term[name] += 1.5 * decay

    long_term = Counter({name: float(plays) for name, plays in all_artists.items()})

    max_short = max(short_term.values(), default=1.0) or 1.0
    max_long = max(long_term.values(), default=1.0) or 1.0
    combined = {}
    canonical_name = {}
    for counter in (weekly_artists, short_term, all_artists):
        for name in counter:
            canonical_name.setdefault(name.casefold(), name)
    for key, name in canonical_name.items():
        s_val = sum(v for n, v in short_term.items() if n.casefold() == key) / max_short
        l_val = sum(v for n, v in long_term.items() if n.casefold() == key) / max_long
        combined[key] = (name, 0.60 * s_val + 0.40 * l_val, s_val, l_val)

    # Preserve exact top_artists ordering contract: weekly top 5 then all-time top 10, max 5.
    artist_names = {}
    for name, _ in weekly_artists.most_common(5) + all_artists.most_common(10):
        artist_names.setdefault(name.casefold(), name)
    top_artists = list(artist_names.values())[:5]

    short_top = [{"name": n, "weight": round(w, 3)}
                 for n, w in sorted(((v[0], v[2]) for v in combined.values() if v[2] > 0),
                                    key=lambda item: (-item[1], item[0]))[:8]]
    long_top = [{"name": n, "weight": round(w, 3)}
                for n, w in sorted(((v[0], v[3]) for v in combined.values() if v[3] > 0),
                                   key=lambda item: (-item[1], item[0]))[:8]]
    rising = [{"name": v[0], "momentum": round(v[2] - v[3], 3)}
              for v in sorted(combined.values(), key=lambda item: (-(item[2] - item[3]), item[0]))
              if v[2] > 0.15 and (v[2] - v[3]) > 0.12][:5]

    return {
        "weekly_songs": weekly_songs,
        "weekly_counts": weekly_counts,
        "all_songs": all_songs,
        "all_counts": all_counts,
        "recent_song_ids": recent_song_ids,
        "top_artists": top_artists,
        "top_artist_keys": {name.casefold() for name in top_artists},
        "artist_affinity": {key: val[1] for key, val in combined.items()},
        "taste_snapshot": {
            "short_term_artists": short_top,
            "long_term_artists": long_top,
            "rising_artists": rising,
        },
    }


def _summarize_memory(memory, *, top=8):
    bandit = memory["bandit"]

    def top_dim(dim, positive=True):
        rows = []
        for key, metrics in bandit.get(dim, {}).items():
            aff = metrics["affinity"]
            if (positive and aff > 0.05) or (not positive and aff < -0.05):
                rows.append({"name": key, "affinity": metrics["affinity"], "evidence": metrics["evidence"]})
        rows.sort(key=lambda item: (-item["affinity"] if positive else item["affinity"], -item["evidence"], item["name"]))
        return rows[:top]

    channel_weights = {
        src: {
            "mean": bandit["source"][src]["mean"],
            "affinity": bandit["source"][src]["affinity"],
            "evidence": bandit["source"][src]["evidence"],
        }
        for src in RECALL_SOURCES if src in bandit.get("source", {})
    }
    return {
        "feedback_events": memory["feedback_stats"],
        "memory_sync": memory.get("memory_sync") or {
            "last_feedback_id": None,
            "last_feedback_at": None,
            "last_batch_at": None,
            "last_active_agent": None,
            "total_feedback_events": int(memory.get("feedback_stats", {}).get("total", 0)),
        },
        "agent_contributions": memory.get("agent_contributions") or {},
        "channel_weights": channel_weights,
        "liked_styles": top_dim("style", True),
        "disliked_styles": top_dim("style", False),
        "liked_moods": top_dim("mood", True),
        "disliked_moods": top_dim("mood", False),
        "liked_tags": top_dim("tag", True),
        "disliked_tags": top_dim("tag", False),
        "liked_artists": top_dim("artist", True),
        "disliked_artists": top_dim("artist", False),
        "liked_languages": top_dim("language", True),
        "liked_decades": top_dim("decade", True),
        "blocked_artists": sorted(memory["blocked_artists"]),
        "blocked_song_count": len(memory["blocked_songs"]),
        "disliked_song_count": len(memory.get("disliked_songs") or ()),
        "blocked_songs": list(memory.get("blocked_song_details") or ())[:20],
        "disliked_songs": list(memory.get("disliked_song_details") or ())[:50],
        "tracked_impressions": len(memory["impressions"]),
        "tracked_pool_impressions": len(memory.get("pool_impressions") or {}),
        "recent_batches": list(memory.get("recent_batches") or ())[:5],
        "quality_metrics": memory.get("quality_metrics", {}),
        "recent_notes": memory["recent_notes"],
    }


def _candidate_profile_score(cand, meta, profile, steering, novelty):
    score = 0.0
    hits = []
    styles = meta.get("styles", [])
    tags = meta.get("tags", [])
    moods = [t for t in tags if t in _MOOD_TAGS]
    all_tags_lower = {t.casefold() for t in (*styles, *tags)}
    language = meta.get("language")
    bpm = meta.get("bpm")
    decade = _song_decade(cand.get("year"))
    artist_keys = {a.casefold() for a in cand.get("artist_list", [])}

    # 1. Explicit LLM/user steering signals (strongest alignment + contradiction guard).
    req_moods = steering["moods"]
    context_conflict = False
    if req_moods:
        matched = [m for m in req_moods if any(m.casefold() in t for t in all_tags_lower)]
        if matched:
            score += min(0.90, 0.55 + 0.20 * (len(matched) - 1))
            hits.append(f"匹配目标氛围（{'/'.join(matched[:2])}）")
        else:
            wants_calm = any(m in _CALM_MOODS for m in req_moods) and not any(m in _ENERGETIC_TAGS for m in req_moods)
            if wants_calm:
                has_calm_tag = bool(_CALM_MOODS.intersection(tags))
                has_energetic_tag = bool(_ENERGETIC_TAGS.intersection(tags))
                has_loud_style = any(
                    s.casefold() in _HIGH_ENERGY_STYLES or _style_family(s) in _HIGH_ENERGY_STYLES
                    for s in styles
                )
                fast_bpm = isinstance(bpm, (int, float)) and bpm >= 122
                if not has_calm_tag and (has_energetic_tag or fast_bpm or has_loud_style):
                    score -= 0.95
                    context_conflict = True
    cand["_context_conflict"] = context_conflict

    req_langs = steering["languages"]
    if req_langs and language:
        cand_langs = set(_norm_languages(language))
        req_lang_norms = {nl for rl in req_langs for nl in _norm_languages(rl) if nl}
        if (cand_langs and req_lang_norms and cand_langs.intersection(req_lang_norms)) or any(
            lang.casefold() in language.casefold() or language.casefold() in lang.casefold()
            for lang in req_langs
        ):
            score += 0.65
            hits.append(f"匹配目标语种（{language}）")
        else:
            score -= 0.35

    req_decades = steering["decades"]
    if req_decades and decade:
        if decade in req_decades:
            score += 0.55
            hits.append(f"匹配目标年代（{decade}）")
        else:
            score -= 0.25

    req_tempo = steering["tempo"]
    req_tempo_range = steering.get("tempo_range")
    if req_tempo_range and bpm:
        low, high = req_tempo_range
        if low <= bpm <= high:
            score += 0.60
            hits.append(f"节奏落在目标区间（{bpm} BPM ∈ [{int(low)}, {int(high)}]）")
        else:
            dist = min(abs(bpm - low), abs(bpm - high))
            score += 0.45 * math.exp(-((dist / 22.0) ** 2)) - 0.25
    elif req_tempo and bpm:
        low, high, center = TEMPO_BANDS[req_tempo]
        if low <= bpm <= high:
            score += 0.55
            hits.append(f"节奏契合目标（{bpm} BPM）")
        else:
            dist = min(abs(bpm - low), abs(bpm - high))
            score += 0.45 * math.exp(-((dist / 24.0) ** 2)) - 0.15

    req_styles = steering.get("styles") or []
    if req_styles and styles:
        matched_st = [
            rs for rs in req_styles
            if any(rs.casefold() in s.casefold() or s.casefold() in rs.casefold()
                   or (_style_family(rs) and _style_family(rs) == _style_family(s))
                   for s in styles)
        ]
        if matched_st:
            score += min(0.95, 0.65 + 0.18 * (len(matched_st) - 1))
            hits.append(f"命中目标风格约束（{'/'.join(matched_st[:2])}）")
        else:
            score -= 0.30

    focus_keys = steering["focus_artist_keys"]
    if focus_keys and artist_keys.intersection(focus_keys):
        score += 0.95
        hits.append("命中本次指定关注歌手")

    # 2. Implicit profile similarity (prefers layer-weighted shares, relaxed as novelty increases).
    profile_scale = max(0.35, 1.0 - 0.55 * novelty)
    prof_styles = profile.get("weighted_styles") or profile.get("styles") or {}
    if prof_styles and styles:
        total_styles = sum(prof_styles.values()) or 1
        overlap = sum(prof_styles.get(s, 0) for s in styles) / total_styles
        if overlap > 0:
            score += min(0.55, overlap * 0.75) * profile_scale
            matched_style = next((s for s in styles if s in prof_styles), None)
            if matched_style:
                hits.append(f"与你常听的「{matched_style}」风格一致")

    prof_moods = profile.get("weighted_moods") or profile.get("moods") or {}
    if prof_moods and moods:
        total_moods = sum(prof_moods.values()) or 1
        overlap = sum(prof_moods.get(m, 0) for m in moods) / total_moods
        if overlap > 0:
            score += min(0.35, overlap * 0.45) * profile_scale

    prof_langs = profile.get("weighted_languages") or profile.get("languages") or {}
    if prof_langs and language and not req_langs:
        norm_cand_lang = _norm_language(language)
        total_langs = sum(prof_langs.values()) or 1
        matched_share = sum(
            val for k, val in prof_langs.items()
            if k == language or (norm_cand_lang and _norm_language(k) == norm_cand_lang)
        ) / total_langs
        if matched_share > 0:
            score += min(0.24, matched_share * 0.30) * profile_scale

    prof_decades = profile.get("weighted_decades") or profile.get("decades") or {}
    if prof_decades and decade and decade in prof_decades and not req_decades:
        share = prof_decades[decade] / (sum(prof_decades.values()) or 1)
        score += min(0.20, share * 0.25) * profile_scale

    prof_tempo = profile.get("tempo_bpm")
    if prof_tempo and bpm and not req_tempo and not req_tempo_range:
        median_bpm = prof_tempo.get("median")
        if median_bpm:
            score += 0.25 * math.exp(-(((bpm - median_bpm) / 28.0) ** 2)) * profile_scale

    return score, hits


def _candidate_learned_score(cand, meta, bandit, profile=None):
    score = 0.0
    notes = []
    pref_evidence = {
        "song_affinity": 0.0,
        "artist_affinity": 0.0,
        "style_affinity": 0.0,
        "mood_affinity": 0.0,
        "tag_affinity": 0.0,
        "channel_affinity": 0.0,
        "language_affinity": 0.0,
        "decade_affinity": 0.0,
    }
    src_affs = [
        bandit["source"][src]["affinity"]
        for src in (cand.get("sources") or ())
        if src in bandit.get("source", {})
    ]
    if src_affs:
        pref_evidence["channel_affinity"] = round(sum(src_affs) / len(src_affs), 4)

    song_entry = bandit.get("song", {}).get(str(cand["id"]))
    if song_entry:
        aff = song_entry["affinity"]
        pref_evidence["song_affinity"] = round(aff, 4)
        score += (2.20 if aff < 0 else 1.20) * aff

    artist_affs = [
        bandit["artist"][a.casefold()]["affinity"]
        for a in cand.get("artist_list", [])
        if a.casefold() in bandit.get("artist", {})
    ]
    if artist_affs:
        avg_artist = sum(artist_affs) / len(artist_affs)
        pref_evidence["artist_affinity"] = round(avg_artist, 4)
        score += (1.60 if avg_artist < 0 else 0.90) * avg_artist
        if avg_artist >= 0.20:
            notes.append("过往反馈显示你偏爱这位歌手")
        elif avg_artist <= -0.20:
            notes.append("过往负向反馈已降低该歌手权重")

    styles = meta.get("styles", [])
    style_bandit = bandit.get("style", {})
    style_affs = []
    for s in styles:
        s_low = s.casefold()
        if s_low in style_bandit:
            style_affs.append(style_bandit[s_low]["affinity"])
        else:
            fam = _style_family(s_low)
            fam_hits = [
                m["affinity"] for k, m in style_bandit.items()
                if fam and (k == fam or _style_family(k) == fam)
            ]
            if fam_hits:
                style_affs.append(0.65 * (sum(fam_hits) / len(fam_hits)))
    if style_affs:
        avg_style = sum(style_affs) / len(style_affs)
        pref_evidence["style_affinity"] = round(avg_style, 4)
        score += (1.45 if avg_style < 0 else 0.65) * avg_style
        if avg_style >= 0.20:
            notes.append("符合你近期正向反馈的风格偏好")
        elif avg_style <= -0.15:
            notes.append("命中你近期负向反馈的风格（已降权）")

    moods = [t for t in meta.get("tags", []) if t in _MOOD_TAGS]
    mood_affs = [
        bandit["mood"][m.casefold()]["affinity"]
        for m in moods if m.casefold() in bandit.get("mood", {})
    ]
    if mood_affs:
        avg_mood = sum(mood_affs) / len(mood_affs)
        pref_evidence["mood_affinity"] = round(avg_mood, 4)
        score += (1.10 if avg_mood < 0 else 0.45) * avg_mood

    tag_bandit = bandit.get("tag", {})
    if tag_bandit:
        lang_text = meta.get("language") or ""
        searchable = [
            t.casefold()
            for t in (*styles, *meta.get("tags", []), lang_text, cand.get("album") or "")
            if isinstance(t, str) and t.strip()
        ]
        tag_affs = []
        for tag_key, metrics in tag_bandit.items():
            matched = any(tag_key in label or label in tag_key for label in searchable)
            if not matched:
                for triggers, targets in _TAG_CONCEPT_KEYWORDS:
                    if any(tr in tag_key for tr in triggers):
                        if any(any(tg in label for tg in targets) for label in searchable):
                            matched = True
                            break
            if matched:
                tag_affs.append(metrics["affinity"])

        # Era-level retro/mature guard: when user negatively tagged 怀旧/成熟/老歌, penalize pre-1985 tracks
        # unless the user's own profile already favors pre-1985 decades.
        year = cand.get("year")
        prof_decades = (profile or {}).get("decades") or {}
        if isinstance(year, int) and year < 1985 and _song_decade(year) not in prof_decades:
            retro_neg = [
                metrics["affinity"]
                for tag_key, metrics in tag_bandit.items()
                if metrics["affinity"] < -0.05 and any(k in tag_key for k in ("怀旧", "成熟", "老歌", "复古", "年代"))
            ]
            if retro_neg:
                tag_affs.append(min(retro_neg))

        # Classical / loud-tempo guard from negative tags.
        bpm = meta.get("bpm")
        if isinstance(bpm, (int, float)) and bpm >= 138:
            loud_neg = [
                metrics["affinity"]
                for tag_key, metrics in tag_bandit.items()
                if metrics["affinity"] < -0.05 and any(k in tag_key for k in ("吵", "躁", "太快"))
            ]
            if loud_neg and not any(a >= 0.15 for a in style_affs):
                tag_affs.append(0.75 * min(loud_neg))

        if tag_affs:
            pref_evidence["tag_affinity"] = round(sum(tag_affs) / len(tag_affs), 4)
            neg_tags = sorted((a for a in tag_affs if a < 0))
            pos_tags = sorted((a for a in tag_affs if a > 0), reverse=True)
            tag_delta = 0.0
            if pos_tags:
                tag_delta += min(1.0, sum((0.65 / (idx + 1)) * val for idx, val in enumerate(pos_tags)))
            if neg_tags:
                tag_delta += max(-1.8, sum((1.65 / (idx + 1)) * val for idx, val in enumerate(neg_tags)))
            score += tag_delta
            if tag_delta >= 0.15:
                notes.append("契合你此前标注的正向原因标签")
            elif tag_delta <= -0.15:
                notes.append("命中你此前标注的负向原因标签（已降权）")

    lang = meta.get("language")
    if lang:
        lang_bandit = bandit.get("language", {})
        lang_keys = [*_norm_languages(lang), lang.casefold()]
        lang_affs = [lang_bandit[lk]["affinity"] for lk in dict.fromkeys(lang_keys) if lk in lang_bandit]
        if lang_affs:
            aff = sum(lang_affs) / len(lang_affs)
            pref_evidence["language_affinity"] = round(aff, 4)
            score += (0.75 if aff < 0 else 0.25) * aff

    decade = _song_decade(cand.get("year"))
    if decade and decade.casefold() in bandit.get("decade", {}):
        aff = bandit["decade"][decade.casefold()]["affinity"]
        pref_evidence["decade_affinity"] = round(aff, 4)
        score += (0.85 if aff < 0 else 0.25) * aff

    # Smoothly calibrate learned_affinity into a bounded range [-2.1, +1.6] so multi-feature hits
    # remain interpretable and comparable while preserving asymmetric loss aversion on negative matches.
    calibrated = (1.60 * math.tanh(score / 1.40)) if score >= 0 else (2.10 * math.tanh(score / 1.60))
    return calibrated, notes, pref_evidence


def _classify_tier(cand, known_exact, known_families, genre, bandit, *,
                   seed_focused=False, seed_styles=()):
    cand_styles = [s.casefold() for s in cand["metadata"].get("styles", [])]
    cand_families = {_style_family(s) for s in cand_styles if _style_family(s)}
    sources = set(cand["sources"])
    familiar = bool(cand.get("familiar_artist"))
    learned_aff = cand["score_breakdown"]["learned_affinity"]
    profile_score = cand["score_breakdown"]["profile_match"]
    context_conflict = bool(cand.get("_context_conflict"))

    family_overlap = bool(cand_families and known_families and cand_families.intersection(known_families))
    strictly_out_of_circle = bool(cand_families and known_families and not family_overlap)
    seed_style_set = {s.casefold() for s in (seed_styles or ()) if s}
    seed_fam_set = {_style_family(s) for s in seed_style_set if _style_family(s)}
    seed_style_overlap = bool(
        (cand_styles and seed_style_set and set(cand_styles).intersection(seed_style_set))
        or (cand_families and seed_fam_set and cand_families.intersection(seed_fam_set))
    )

    learned_artist_pos = any(
        bandit.get("artist", {}).get(a.casefold(), {}).get("affinity", 0.0) >= 0.15
        for a in cand.get("artist_list", [])
    )
    # Require specific learned sub-style evidence (NOT broad macro-family "流行" alone!) for style-based verification.
    specific_style_verified = any(
        (
            bandit.get("style", {}).get(s, {}).get("affinity", 0.0) >= 0.15
            and bandit.get("style", {}).get(s, {}).get("evidence", 0.0) >= 0.6
        )
        or (s in known_exact and s not in _BROAD_MACRO_STYLES)
        for s in cand_styles
    )

    # 1. Wildcard: strictly out-of-circle discovery ONLY.
    core_channels = {"similar", "daily", "private_radar", "llm_candidate"}
    if genre is None and not sources.intersection(core_channels):
        if sources == {"category"}:
            return "wildcard"
        if not familiar and not learned_artist_pos and strictly_out_of_circle:
            return "wildcard"

    # 2. Context-compatibility gate for verified:
    # - Mood-conflicting tracks (e.g. loud rap in '安静' mode) can NEVER be verified.
    # - In explicit-seed runs, unrelated generic daily/radar tracks with no seed/artist/style tie cannot be verified.
    seed_aligned = (
        not seed_focused
        or "similar" in sources
        or "related_album" in sources
        or "llm_candidate" in sources
        or familiar
        or learned_artist_pos
        or seed_style_overlap
    )
    cross_paradigm = len(sources) >= 2 and sources != {"daily", "private_radar"}

    if not context_conflict and seed_aligned and learned_aff >= -0.05:
        if familiar or learned_artist_pos:
            return "verified"
        if cross_paradigm:
            return "verified"
        if not seed_focused:
            if specific_style_verified and (learned_aff >= 0.28 or (profile_score >= 0.60 and learned_aff >= 0.12)):
                return "verified"
            if "similar" in sources and (learned_aff >= 0.35 or (seed_style_overlap and learned_aff >= 0.15)):
                return "verified"
        elif specific_style_verified and learned_aff >= 0.65:
            return "verified"

    # 3. Adjacent: neighboring deep-dive, broad-family feeds, new-artist similar songs, related albums, llm_candidates.
    return "adjacent"


def _select_balanced_pool(remaining, *, pool_size, selected, mode, genre, focus_artist_keys, day_bucket,
                          profile_lang_shares=None, wants_instrumental=False, context_key=""):
    """Build a diverse, source- and style-capped candidate_pool so LLM co-reasoning starts from a balanced plate."""
    if not remaining or pool_size <= 0:
        return []
    candidates = list(remaining)
    picked = []
    artist_counts = Counter(
        c["artist_list"][0].casefold() for c in selected if c.get("artist_list")
    )
    album_counts = Counter(
        _norm(c.get("album")) for c in selected if _norm(c.get("album")) and _norm(c.get("album")) != "?"
    )
    used_work_keys = set()
    for c in selected:
        used_work_keys.update(c.get("work_keys") or ())
    style_fam_counts = Counter()
    wild_count = 0
    wild_cap = pool_size if (genre is not None or mode == "explore") else max(2, round(pool_size * 0.35))
    style_cap = pool_size if genre is not None else max(3, round(pool_size * 0.40))
    cat_counts = Counter()
    inst_share = (profile_lang_shares or {}).get("纯音乐", 0.0)
    inst_cap = pool_size if (genre is not None or wants_instrumental) else max(2, round(pool_size * max(0.20, inst_share)))
    inst_count = 0

    def allowed(cand, *, relaxed=False):
        wkeys = cand.get("work_keys") or ()
        if wkeys and used_work_keys.intersection(wkeys):
            return False
        # Strictly enforce wildcard & style-family caps even in relaxed pass so candidate_pool never skews!
        if genre is None and (cand.get("tier") == "wildcard" or cand["sources"] == ["category"]):
            if wild_count >= wild_cap:
                return False
        fam = _style_family(cand.get("primary_style", ""))
        if genre is None and fam and style_fam_counts[fam] >= style_cap:
            return False
        dcat = cand.get("discovery_category")
        if genre is None and dcat and cat_counts[dcat] >= max(2, round(wild_cap * 0.7)):
            return False
        cand_lang = _norm_language(cand["metadata"].get("language", ""))
        if genre is None and not wants_instrumental and cand_lang == "纯音乐" and inst_count >= inst_cap:
            return False
        if relaxed:
            return True
        primary_artist = cand["artist_list"][0].casefold() if cand["artist_list"] else ""
        if primary_artist and artist_counts[primary_artist] >= 2:
            return False
        return True

    def pool_penalty(cand):
        penalty = 0.0
        primary_artist = cand["artist_list"][0].casefold() if cand["artist_list"] else ""
        if primary_artist:
            prior = artist_counts[primary_artist]
            if prior:
                penalty += (0.35 if primary_artist in focus_artist_keys else 0.90) * prior
        album_key = _norm(cand.get("album"))
        if album_key and album_key != "?" and album_counts[album_key]:
            penalty += 0.65 * album_counts[album_key]
        fam = _style_family(cand.get("primary_style", ""))
        if genre is None and fam and style_fam_counts[fam]:
            penalty += 0.22 * style_fam_counts[fam]
        dcat = cand.get("discovery_category")
        if genre is None and dcat and cat_counts[dcat]:
            penalty += 0.35 * cat_counts[dcat]
        return penalty

    while candidates and len(picked) < pool_size:
        eligible = [c for c in candidates if allowed(c, relaxed=False)]
        if not eligible:
            # Relax non-work-key caps only for decent quality tracks; never dump heavily negative junk.
            eligible = [c for c in candidates if allowed(c, relaxed=True) and c["score"] >= 0.45]
        if not eligible:
            break
        best = max(
            eligible,
            key=lambda c: (
                c["score"] - pool_penalty(c),
                c["score"],
                _daily_tie_break(c["id"], mode, day_bucket, context_key),
            ),
        )
        candidates.remove(best)
        picked.append(best)
        used_work_keys.update(best.get("work_keys") or ())
        primary_artist = best["artist_list"][0].casefold() if best["artist_list"] else ""
        if primary_artist:
            artist_counts[primary_artist] += 1
        album_key = _norm(best.get("album"))
        if album_key and album_key != "?":
            album_counts[album_key] += 1
        fam = _style_family(best.get("primary_style", ""))
        if fam:
            style_fam_counts[fam] += 1
        if best.get("tier") == "wildcard" or best["sources"] == ["category"]:
            wild_count += 1
        if best.get("discovery_category"):
            cat_counts[best["discovery_category"]] += 1
        if _norm_language(best["metadata"].get("language", "")) == "纯音乐":
            inst_count += 1
    return picked


def _passes_quality_floor(cand, *, strict=True):
    intrinsic = cand.get("_intrinsic_score", cand["score"])
    learned = cand["score_breakdown"]["learned_affinity"]
    if strict:
        if cand["score"] < 0.45:
            return False
        if learned <= -0.95 and intrinsic < 2.2:
            return False
        return True
    return cand["score"] >= 0.10


def _mmr_rerank(scored_candidates, *, limit, mode, genre, focus_artist_keys, day_bucket,
                wildcard_slots=0, novelty=0.45, pool_size=12,
                profile_lang_shares=None, wants_instrumental=False,
                seed_focused=False, context_key=""):
    """Greedy MMR reranking with quality floor, strict artist cap, seed isolation, and balanced pool."""
    if not scored_candidates:
        return [], [], {"verified": 0, "adjacent": 0, "wildcard": 0, "target_wildcard_slots": wildcard_slots}, 0
    pre_sorted = sorted(
        scored_candidates,
        key=lambda c: (c["score"], _daily_tie_break(c["id"], mode, day_bucket, context_key)),
        reverse=True,
    )
    for pre_rank, cand in enumerate(pre_sorted, start=1):
        cand["_rank_before_mmr"] = pre_rank
    remaining = list(pre_sorted)
    selected = []
    artist_counts = Counter()
    album_counts = Counter()
    wild_cat_counts = Counter()
    lang_counts = Counter()
    used_work_keys = set()
    recent_artists = []
    recent_styles = []
    quality_filtered = 0
    lang_shares = profile_lang_shares or {}
    inst_share = lang_shares.get("纯音乐", 0.0)
    inst_cap = limit if (genre is not None or wants_instrumental) else max(1, round(limit * max(0.15, inst_share)))

    target_wildcards = max(0, min(int(wildcard_slots), limit))
    wildcard_positions = set()
    if target_wildcards:
        if mode == "explore":
            stride = max(2, limit // target_wildcards)
            pos = 0
            while len(wildcard_positions) < target_wildcards and pos < limit:
                wildcard_positions.add(pos)
                pos += stride
        else:
            for idx in range(target_wildcards):
                pos = min(limit - 1, max(1, round((idx + 1) * limit / (target_wildcards + 1)) - 1))
                while pos in wildcard_positions and pos < limit - 1:
                    pos += 1
                wildcard_positions.add(pos)
        idx = limit - 1
        while len(wildcard_positions) < target_wildcards and idx >= 0:
            wildcard_positions.add(idx)
            idx -= 1

    # Reserve interleaved adjacent slots among non-wildcard positions so adjacent is well-represented.
    non_wild_positions = [p for p in range(limit) if p not in wildcard_positions]
    adj_ratio = 0.25 if mode == "familiar" else (0.55 if mode == "explore" else min(0.55, max(0.35, novelty)))
    target_adjacent = round(len(non_wild_positions) * adj_ratio) if len(non_wild_positions) >= 2 else 0
    adjacent_positions = set()
    if target_adjacent:
        step = len(non_wild_positions) / target_adjacent
        for k in range(target_adjacent):
            idx = min(len(non_wild_positions) - 1, int(round((k + 0.5) * step)))
            adjacent_positions.add(non_wild_positions[idx])

    discovery_sources = {"category", "related_album", "llm_candidate"}

    def diversity_penalty(cand, *, is_wild_slot=False):
        penalty = 0.0
        primary_artist = cand["artist_list"][0].casefold() if cand["artist_list"] else ""
        if primary_artist:
            is_focused = primary_artist in focus_artist_keys
            prior = artist_counts[primary_artist]
            if prior:
                penalty += (0.35 if is_focused else 0.85) * prior
            if recent_artists and recent_artists[-1] == primary_artist:
                penalty += 0.45 if is_focused else 1.20
        album_key = _norm(cand.get("album"))
        if album_key and album_key != "?":
            if album_counts[album_key]:
                penalty += 0.75 * album_counts[album_key]
        if genre is None and cand["primary_style"]:
            if len(recent_styles) >= 2 and recent_styles[-1] == recent_styles[-2] == cand["primary_style"]:
                penalty += 0.25
        # Spread multi-slot wildcards across distinct exploration categories when available!
        if is_wild_slot and cand.get("discovery_category") and wild_cat_counts[cand["discovery_category"]]:
            penalty += 1.15 * wild_cat_counts[cand["discovery_category"]]
        # Proportional language balance: gently reward under-represented core vocal languages from the user's profile.
        if genre is None and lang_shares:
            cand_lang = _norm_language(cand["metadata"].get("language", ""))
            if cand_lang and cand_lang != "纯音乐":
                share = lang_shares.get(cand_lang, 0.0)
                if share >= 0.20 and lang_counts[cand_lang] < max(1, round(limit * share * 0.65)):
                    penalty -= 0.45 * min(1.0, share * 2.0)
            elif cand_lang == "纯音乐" and not wants_instrumental and lang_counts["纯音乐"] >= 1:
                penalty += 0.45 * lang_counts["纯音乐"]
        return penalty

    while remaining and len(selected) < limit:
        # Remove any candidate sharing a canonical work_key with an already-selected track.
        if used_work_keys:
            remaining = [c for c in remaining if not (c.get("work_keys") and used_work_keys.intersection(c["work_keys"]))]
            if not remaining:
                break

        # Enforce quality floor: once we have a solid core (or when all remaining candidates are deeply negative),
        # prefer returning fewer strong tracks over padding with mismatched/disliked fillers.
        strict_pool = [c for c in remaining if _passes_quality_floor(c, strict=True)]
        if strict_pool:
            active = strict_pool
        elif selected:
            soft_pool = [c for c in remaining if _passes_quality_floor(c, strict=False)]
            if not soft_pool or len(selected) >= min(3, limit):
                quality_filtered = len(remaining)
                break
            active = soft_pool
        else:
            active = remaining

        slot = len(selected)
        is_wild_slot = slot in wildcard_positions
        non_wild_active = [c for c in active if c.get("tier") != "wildcard"]
        if is_wild_slot:
            wild_pool = [c for c in active if c.get("tier") == "wildcard"]
            if not wild_pool and mode == "explore":
                wild_pool = [c for c in active if discovery_sources.intersection(c["sources"])]
            if wild_pool:
                pool = wild_pool
            elif seed_focused:
                pool = [c for c in active if not c.get("_seed_unrelated")] or active
            else:
                pool = active
        elif non_wild_active:
            if slot > 0 and slot in adjacent_positions:
                adj_pool = [c for c in non_wild_active if c.get("tier") == "adjacent"]
                pool = adj_pool or non_wild_active
            else:
                pool = non_wild_active
        else:
            pool = active

        # Seed-context isolation: when explicit seeds drive the request, prefer seed-anchored or style-aligned
        # candidates over unrelated global personal feeds (daily/private_radar/personal_fm) whenever available.
        if seed_focused and not is_wild_slot:
            seed_rel = [c for c in pool if not c.get("_seed_unrelated")]
            if seed_rel:
                pool = seed_rel
            else:
                seed_rel_broad = [c for c in non_wild_active if not c.get("_seed_unrelated")]
                if seed_rel_broad:
                    pool = seed_rel_broad

        # Proportional instrumental cap: do not let instrumental/beat tracks overwhelm vocal listeners.
        if genre is None and not wants_instrumental and lang_counts["纯音乐"] >= inst_cap:
            non_inst = [c for c in pool if _norm_language(c["metadata"].get("language", "")) != "纯音乐"]
            if non_inst:
                pool = non_inst

        # Strict per-artist diversity cap across ALL artists:
        # - Non-focus artists: prefer <= 1 track per batch, hard ceiling <= 2 only if no fresh artist exists.
        # - Focus artists: prioritized up to <= 2 tracks per batch (never 3+ while any artist < 2 exists).
        def _within_artist_cap(cand, non_focus_cap, focus_cap=2):
            pa = cand["artist_list"][0].casefold() if cand["artist_list"] else ""
            if not pa:
                return True
            cap = focus_cap if pa in focus_artist_keys else non_focus_cap
            return artist_counts[pa] < cap

        capped_primary = [c for c in pool if _within_artist_cap(c, non_focus_cap=1, focus_cap=2)]
        if capped_primary:
            pool = capped_primary
        else:
            capped_2 = [c for c in pool if _within_artist_cap(c, non_focus_cap=2, focus_cap=2)]
            if capped_2:
                pool = capped_2
            else:
                broad = active if is_wild_slot else (non_wild_active or active)
                if seed_focused and not is_wild_slot:
                    broad = [c for c in broad if not c.get("_seed_unrelated")] or broad
                broad_cap2 = [c for c in broad if _within_artist_cap(c, non_focus_cap=2, focus_cap=2)]
                if broad_cap2:
                    pool = broad_cap2

        best = max(
            pool,
            key=lambda c: (
                c["score"] - diversity_penalty(c, is_wild_slot=is_wild_slot),
                c["score"],
                _daily_tie_break(c["id"], mode, day_bucket, context_key),
            ),
        )
        pen_applied = round(diversity_penalty(best, is_wild_slot=is_wild_slot), 3)
        remaining.remove(best)
        selected.append(best)
        after_rank = len(selected)
        best["_rank_after_mmr"] = after_rank
        best["_reranked_by_mmr"] = (best.get("_rank_before_mmr") != after_rank)
        best["_mmr_penalty"] = pen_applied
        notes_list = best.setdefault("_filter_rerank_notes", [])
        if is_wild_slot and best.get("tier") == "wildcard":
            notes_list.append("selected_for_wildcard_slot")
        elif slot > 0 and slot in adjacent_positions and best.get("tier") == "adjacent":
            notes_list.append("selected_for_adjacent_slot")
        if pen_applied > 0.01:
            notes_list.append(f"mmr_diversity_adjusted:{-pen_applied}")
        elif pen_applied < -0.01:
            notes_list.append(f"mmr_language_balance_boost:{-pen_applied}")
        if best["_reranked_by_mmr"]:
            notes_list.append(f"mmr_reranked:{best.get('_rank_before_mmr')}->{after_rank}")
        used_work_keys.update(best.get("work_keys") or ())
        primary_artist = best["artist_list"][0].casefold() if best["artist_list"] else ""
        if primary_artist:
            artist_counts[primary_artist] += 1
            recent_artists.append(primary_artist)
        album_key = _norm(best.get("album"))
        if album_key and album_key != "?":
            album_counts[album_key] += 1
        if best["primary_style"]:
            recent_styles.append(best["primary_style"])
        if best.get("tier") == "wildcard" and best.get("discovery_category"):
            wild_cat_counts[best["discovery_category"]] += 1
        best_lang = _norm_language(best["metadata"].get("language", ""))
        if best_lang:
            lang_counts[best_lang] += 1

    balanced_pool = _select_balanced_pool(
        remaining, pool_size=pool_size, selected=selected, mode=mode, genre=genre,
        focus_artist_keys=focus_artist_keys, day_bucket=day_bucket,
        profile_lang_shares=lang_shares, wants_instrumental=wants_instrumental,
        context_key=context_key,
    )
    for pool_idx, item in enumerate(balanced_pool, start=len(selected) + 1):
        item["_rank_after_mmr"] = pool_idx
        item["_reranked_by_mmr"] = (item.get("_rank_before_mmr") != pool_idx)
        item.setdefault("_filter_rerank_notes", []).append("placed_in_candidate_pool")
    tier_counts = Counter(item.get("tier", "adjacent") for item in selected)
    portfolio = {
        "verified": tier_counts.get("verified", 0),
        "adjacent": tier_counts.get("adjacent", 0),
        "wildcard": tier_counts.get("wildcard", 0),
        "target_wildcard_slots": target_wildcards,
    }
    return selected, balanced_pool, portfolio, quality_filtered


def _fetch_private_radar_tracks(core):
    radar_id = core._positive_int(core.PRIVATE_RADAR_ID)
    if radar_id is None:
        return None
    detail, error = core._playlist_details(radar_id)
    if error or not detail:
        return None
    tracks = core._record_list(detail.get("tracks"), id_key="id")
    if tracks is not None:
        return tracks[:40]
    track_ids = detail.get("trackIds") or []
    ids = [core._positive_int(row.get("id")) for row in track_ids[:40] if isinstance(row, dict)]
    ids = [sid for sid in ids if sid is not None]
    return core._song_details(ids) if ids else None


def _fetch_personal_fm_tracks(core):
    result = core.read_call('/v1/radio/get', {}, legacy_get='/api/v1/radio/get')
    if core._object(result).get('code') != 200:
        return None
    songs = core._record_list(result.get('data'), id_key='id')
    return songs[:10] if songs else None


def _related_album_songs_filtered(core, seed, blocked_artists):
    artists = core._artist_relation_artists(seed.get("ar") or seed.get("artists"))
    anchor = next((core._positive_int(artist["id"]) for artist in artists
                   if core._positive_int(artist.get("id")) is not None), None)
    if anchor is None:
        return []
    related = core.get_artist_similar({"artist_id": anchor}).get("similar", [])
    artist = next((
        row for row in related
        if core._positive_int(row.get("id")) not in (None, anchor)
        and _norm(row.get("name")) not in blocked_artists
    ), None)
    if artist is None:
        return []
    albums = core.get_artist_albums({"artist_id": artist["id"], "limit": 5}).get("albums", [])
    eligible = [album for album in albums[1:] if core._positive_int(album.get("id")) is not None]
    if not eligible:
        return []
    collection_counts = []
    top_eligible = eligible[:3]
    if len(top_eligible) > 1:
        cookie, csrf = core._active_cookie_and_csrf()
        pinned_gen = getattr(core._COOKIE_OVERRIDE, "generation", None)

        def _fetch_alb_dyn(alb):
            aid = core._positive_int(alb["id"])
            with core.using_cookie(cookie, csrf, generation=pinned_gen):
                pop = core.netease_request(f'/api/album/detail/dynamic?id={aid}', method="GET")
            return alb, pop

        with ThreadPoolExecutor(max_workers=len(top_eligible)) as pool:
            dyn_rows = list(pool.map(_fetch_alb_dyn, top_eligible))
    else:
        alb0 = top_eligible[0]
        dyn_rows = [(alb0, core.netease_request(f'/api/album/detail/dynamic?id={core._positive_int(alb0["id"])}', method="GET"))]
    for album, popularity in dyn_rows:
        count = core._object(popularity).get("subCount")
        if core._object(popularity).get("code") == 200 and type(count) is int and count >= 0:
            collection_counts.append((count, album))
    album = min(collection_counts, key=lambda item: item[0])[1] if collection_counts else eligible[-1]
    songs = core._album_tracks(core._get_album_response(core._positive_int(album["id"]), require_songs=True)) or []
    art_name = _sanitize_text(artist.get("name") or "?", max_len=80) or "?"
    alb_name = _sanitize_text(album.get("name") or "?", max_len=120) or "?"
    reason = f"来自相似歌手 {art_name} 的专辑《{alb_name}》。"
    if len(collection_counts) > 1:
        reason += "这张专辑在本次取样中收藏数最低。"
    return [(song, reason, art_name, alb_name) for song in songs[:6]]


def _focus_artist_tracks(core, focus_artists):
    targets = list(focus_artists[:2])
    if not targets:
        return []
    cookie, csrf = core._active_cookie_and_csrf()
    pinned_gen = getattr(core._COOKIE_OVERRIDE, "generation", None)

    def _load_focus(artist_name):
        clean_artist = _sanitize_text(artist_name, max_len=80)
        with core.using_cookie(cookie, csrf, generation=pinned_gen):
            artists, _, error = core._search_results(artist_name, 1, 100, "artists", "artistCount")
            if error or not artists:
                return []
            artist_id = core._positive_int(artists[0].get("id"))
            if artist_id is None:
                return []
            songs_raw = core.netease_request(f'/api/artist/top/song?id={artist_id}', method='GET')
            if core._object(songs_raw).get("code") != 200:
                return []
            songs = core._record_list(core._object(songs_raw).get('songs'), id_key='id') or []
            return [(song, f"来自你指定关注歌手 {clean_artist} 的代表作。", clean_artist) for song in songs[:6]]

    if len(targets) == 1:
        return _load_focus(targets[0])
    out = []
    with ThreadPoolExecutor(max_workers=len(targets)) as pool:
        for rows in pool.map(_load_focus, targets):
            out.extend(rows)
    return out


def _fetch_initial_history(core, uid, has_account_context):
    """Fetch weekly, all_time, liked, and recent play records concurrently under the active cookie."""
    tasks = {}
    if uid:
        tasks["weekly"] = lambda: core._play_records(core.netease_weapi('/v1/play/record', {'uid': uid, 'type': 1}), False)
        tasks["all_time"] = lambda: core._play_records(core.netease_weapi('/v1/play/record', {'uid': uid, 'type': 0}), True)
        tasks["liked"] = lambda: core._liked_ids(core._liked_songs_result(uid))
    if has_account_context:
        tasks["recent"] = lambda: core._recent_records(core._recent_plays(100))

    results = {"weekly": None, "all_time": None, "liked": None, "recent": None}
    if not tasks:
        return results["weekly"], results["all_time"], results["liked"], results["recent"]
    if len(tasks) == 1:
        k, fn = next(iter(tasks.items()))
        results[k] = fn()
        return results["weekly"], results["all_time"], results["liked"], results["recent"]

    cookie, csrf = core._active_cookie_and_csrf()

    def _run(fn):
        with core.using_cookie(cookie, csrf):
            return fn()

    with ThreadPoolExecutor(max_workers=len(tasks)) as executor:
        futs = {k: executor.submit(_run, fn) for k, fn in tasks.items()}
        for k, fut in futs.items():
            results[k] = fut.result()
    return results["weekly"], results["all_time"], results["liked"], results["recent"]


def _parse_timestamp(value, *, name="timestamp"):
    if value is None or value == "":
        return None, None
    if isinstance(value, bool):
        return None, {"error": f"{name} must be a unix timestamp or ISO-8601 date string"}
    if isinstance(value, (int, float)):
        val = float(value)
        if not math.isfinite(val) or val < 0:
            return None, {"error": f"{name} must be a non-negative finite unix timestamp"}
        if val > 1e12:
            val /= 1000.0
        return val, None
    if isinstance(value, str):
        text = value.strip()
        try:
            val = float(text)
            if not math.isfinite(val) or val < 0:
                return None, {"error": f"{name} must be a non-negative finite unix timestamp"}
            return (val / 1000.0 if val > 1e12 else val), None
        except ValueError:
            pass
        try:
            iso = text[:-1] + "+00:00" if text.endswith("Z") else text
            ts = datetime.fromisoformat(iso).timestamp()
            if not math.isfinite(ts) or ts < 0:
                return None, {"error": f"{name} must be a valid timestamp"}
            return ts, None
        except (ValueError, OverflowError, OSError):
            return None, {"error": f"{name} must be a unix timestamp or ISO-8601 date string"}
    return None, {"error": f"{name} must be a unix timestamp or ISO-8601 date string"}


def _build_session_events(core, owner, recent_records, *, since=None, until=None, limit=150):
    """Merge local measured listening rows with NetEase recent_plays snapshots honestly."""
    raw_events = []
    song_ids_needed = set()

    local_rows = []
    if owner is not None and os.path.isfile(core.MUSIC_STATE.path):
        try:
            local_rows = core.MUSIC_STATE.local_listening_events(owner, since=since, until=until, limit=limit)
        except (OSError, sqlite3.Error):
            local_rows = []
    for row in local_rows:
        song_ids_needed.add(row["song_id"])

    recent_by_id = {}
    for record, song in (recent_records or [])[:100]:
        sid = core._positive_int(song.get("id"))
        if sid is None:
            continue
        recent_by_id.setdefault(sid, song)
        ts = event_timestamp(record) if isinstance(record, dict) else None
        if ts is None:
            continue
        if since is not None and ts < since:
            continue
        if until is not None and ts > until:
            continue
        dur_ms = song.get("dt") or song.get("duration")
        raw_events.append({
            "song_id": sid,
            "title": song.get("name") or "?",
            "artists": core._song_artist_names(song),
            "event_timestamp": ts,
            "track_duration_ms": int(dur_ms) if isinstance(dur_ms, (int, float)) and dur_ms > 0 else None,
            # NetEase /api/play-record/song/list never reports actual play duration; NEVER substitute track duration!
            "actual_play_duration_sec": None,
            "source": "netease_recent_snapshot",
            "playback_context": None,
        })

    missing_local_ids = [sid for sid in song_ids_needed if sid not in recent_by_id]
    local_details = {
        core._positive_int(s["id"]): s for s in core._song_details(missing_local_ids[:100])
    } if missing_local_ids else {}

    for row in local_rows:
        sid = row["song_id"]
        song = recent_by_id.get(sid) or local_details.get(sid) or {}
        dur_ms = song.get("dt") or song.get("duration")
        raw_events.append({
            "song_id": sid,
            "title": song.get("name") or "?",
            "artists": core._song_artist_names(song),
            "event_timestamp": row["started_at"],
            "track_duration_ms": int(dur_ms) if isinstance(dur_ms, (int, float)) and dur_ms > 0 else None,
            "actual_play_duration_sec": float(row["seconds"]),
            "source": "mcp_host_measured",
            "playback_context": "local_player",
        })
    return raw_events


def recommend_music(core, params, *, similar_only=False, exclude_ids=(), allow_feedback_write=True):
    """Build an explainable, evidence-rich, self-evolving recommendation payload for LLM collaboration."""
    limit = core._bounded_int(params.get("limit"), 10, 1, 30)
    include_heard = str(params.get("include_heard", "false")).lower() == "true"
    track_impressions = params.get("track_impressions", True)
    if type(track_impressions) is not bool:
        return {"error": "track_impressions must be a boolean"}
    mode = params.get("mode", "balanced")
    if not isinstance(mode, str) or mode not in MODE_DEFAULT_NOVELTY:
        return {"error": "mode must be familiar, balanced or explore"}

    evidence_level = params.get("evidence_level", "standard")
    if not isinstance(evidence_level, str) or evidence_level not in EVIDENCE_LEVELS:
        return {"error": "evidence_level must be compact, standard or verbose"}

    include_session_context = params.get("include_session_context", evidence_level != "compact")
    if type(include_session_context) is not bool:
        return {"error": "include_session_context must be a boolean"}
    include_relations = params.get("include_relations", evidence_level != "compact")
    if type(include_relations) is not bool:
        return {"error": "include_relations must be a boolean"}
    include_exposure_history = params.get("include_exposure_history", evidence_level != "compact")
    if type(include_exposure_history) is not bool:
        return {"error": "include_exposure_history must be a boolean"}
    exclude_recent_exposures = params.get("exclude_recent_exposures", False)
    if type(exclude_recent_exposures) is not bool:
        return {"error": "exclude_recent_exposures must be a boolean"}

    source_agent = params.get("source_agent")
    if source_agent is not None:
        if not isinstance(source_agent, str) or not source_agent.strip() or len(source_agent.strip()) > 60:
            return {"error": "source_agent must be a non-empty string of up to 60 characters"}
        source_agent = normalize_agent_name(source_agent)

    raw_strategy = params.get("strategy_variant")
    if raw_strategy is not None and (not isinstance(raw_strategy, str) or raw_strategy not in STRATEGY_VARIANTS):
        return {"error": "strategy_variant must be mcp_raw, llm_reranked or llm_curated"}

    raw_novelty = params.get("novelty")
    if raw_novelty is None:
        novelty = MODE_DEFAULT_NOVELTY[mode]
    elif isinstance(raw_novelty, bool) or not isinstance(raw_novelty, (int, float)) or not 0.0 <= float(raw_novelty) <= 1.0:
        return {"error": "novelty must be a number between 0 and 1"}
    else:
        novelty = float(raw_novelty)

    raw_wildcards = params.get("wildcard_slots")
    if raw_wildcards is not None:
        if isinstance(raw_wildcards, bool) or not isinstance(raw_wildcards, int) or not 0 <= raw_wildcards <= 5:
            return {"error": "wildcard_slots must be an integer between 0 and 5"}

    genre = params.get("genre")
    if genre is not None and (not isinstance(genre, str) or not genre.strip() or len(genre) > 40):
        return {"error": "genre must be a non-empty NetEase playlist category (max 40 characters)"}
    genre = genre.strip() if genre else None

    if raw_wildcards is not None:
        wildcard_slots = raw_wildcards
    elif genre is not None or similar_only or mode == "familiar":
        wildcard_slots = 0
    elif mode == "explore":
        wildcard_slots = max(2, limit // 3)
    else:
        wildcard_slots = 1 if limit <= 6 else 2

    inline_feedback = params.get("feedback")
    if inline_feedback is not None:
        if not allow_feedback_write or core.READ_ONLY:
            return {"error": "Recording feedback requires write permission (netease.write) and non-read-only mode."}
        if not isinstance(inline_feedback, (dict, list)):
            return {"error": "feedback must be a feedback object or an array of feedback items"}

    tempo = params.get("tempo")
    if tempo is not None and (not isinstance(tempo, str) or tempo not in TEMPO_BANDS):
        return {"error": "tempo must be slow, medium or fast"}

    tempo_range = None
    raw_tempo_range = params.get("tempo_range")
    if raw_tempo_range is not None:
        if (
            not isinstance(raw_tempo_range, list)
            or len(raw_tempo_range) != 2
            or any(isinstance(x, bool) or not isinstance(x, (int, float)) for x in raw_tempo_range)
        ):
            return {"error": "tempo_range must be a [min_bpm, max_bpm] array of two numbers"}
        lo, hi = float(raw_tempo_range[0]), float(raw_tempo_range[1])
        if not (30.0 <= lo <= hi <= 250.0):
            return {"error": "tempo_range values must satisfy 30 <= min_bpm <= max_bpm <= 250"}
        tempo_range = [round(lo, 1), round(hi, 1)]

    moods, err = _parse_str_list(params.get("moods"), name="moods", max_items=5, max_len=24)
    if err:
        return err
    req_styles, err = _parse_str_list(params.get("styles"), name="styles", max_items=5, max_len=40)
    if err:
        return err
    languages, err = _parse_str_list(params.get("languages"), name="languages", max_items=3, max_len=24)
    if err:
        return err
    decades, err = _parse_str_list(params.get("decades"), name="decades", max_items=4, max_len=10, pattern=_DECADE_RE)
    if err:
        return err
    focus_artists, err = _parse_str_list(params.get("focus_artists"), name="focus_artists", max_items=5, max_len=60)
    if err:
        return err
    avoid_artists, err = _parse_str_list(params.get("avoid_artists"), name="avoid_artists", max_items=10, max_len=60)
    if err:
        return err
    llm_candidates, err = _parse_llm_candidates(core, params.get("llm_candidates"))
    if err:
        return err
    strategy_variant = raw_strategy or ("llm_curated" if llm_candidates else "mcp_raw")

    raw_pool_size = params.get("candidate_pool_size")
    if raw_pool_size is None:
        candidate_pool_size = 20 if evidence_level == "verbose" else (0 if evidence_level == "compact" else 8)
    elif isinstance(raw_pool_size, bool) or not isinstance(raw_pool_size, int) or not 0 <= raw_pool_size <= 40:
        return {"error": "candidate_pool_size must be an integer between 0 and 40"}
    else:
        candidate_pool_size = raw_pool_size

    explicit_seeds = []
    raw_seed = params.get("seed_song_id")
    if raw_seed not in (None, ""):
        seed_id = core._positive_int(raw_seed)
        if seed_id is None:
            return {"error": "seed_song_id must be a positive integer"}
        explicit_seeds.append(seed_id)
    raw_seeds = params.get("seed_song_ids")
    if raw_seeds is not None:
        if not isinstance(raw_seeds, list) or not 1 <= len(raw_seeds) <= 5:
            return {"error": "seed_song_ids must be an array of 1 to 5 positive integers"}
        for value in raw_seeds:
            sid = core._positive_int(value)
            if sid is None:
                return {"error": "seed_song_ids must contain only positive integers"}
            if sid not in explicit_seeds:
                explicit_seeds.append(sid)
    explicit_seeds = explicit_seeds[:5]

    explicit_exclude_ids = []
    raw_exclude = params.get("exclude_song_ids")
    if raw_exclude is not None:
        if not isinstance(raw_exclude, list) or len(raw_exclude) > 100:
            return {"error": "exclude_song_ids must be an array of up to 100 positive integers"}
        for value in raw_exclude:
            sid = core._positive_int(value)
            if sid is None:
                return {"error": "exclude_song_ids must contain only positive integers"}
            if sid not in explicit_exclude_ids:
                explicit_exclude_ids.append(sid)
    merged_exclude_ids = list(dict.fromkeys([*exclude_ids, *explicit_exclude_ids]))

    with core._pinned_netease_cookie() as pinned_gen:
        return _recommend_music_pinned(
            core,
            limit=limit,
            include_heard=include_heard,
            track_impressions=track_impressions,
            mode=mode,
            evidence_level=evidence_level,
            include_session_context=include_session_context,
            include_relations=include_relations,
            include_exposure_history=include_exposure_history,
            exclude_recent_exposures=exclude_recent_exposures,
            source_agent=source_agent,
            strategy_variant=strategy_variant,
            novelty=novelty,
            wildcard_slots=wildcard_slots,
            genre=genre,
            inline_feedback=inline_feedback,
            tempo=tempo,
            tempo_range=tempo_range,
            moods=moods,
            req_styles=req_styles,
            languages=languages,
            decades=decades,
            focus_artists=focus_artists,
            avoid_artists=avoid_artists,
            llm_candidates=llm_candidates,
            candidate_pool_size=candidate_pool_size,
            explicit_seeds=explicit_seeds,
            similar_only=similar_only,
            exclude_ids=merged_exclude_ids,
            explicit_exclude_ids=explicit_exclude_ids,
            allow_feedback_write=allow_feedback_write,
            pinned_gen=pinned_gen,
        )


def _recommend_music_pinned(
    core, *, limit, include_heard, track_impressions, mode, evidence_level,
    include_session_context, include_relations, include_exposure_history,
    exclude_recent_exposures, source_agent, strategy_variant, novelty,
    wildcard_slots, genre, inline_feedback, tempo, tempo_range, moods,
    req_styles, languages, decades, focus_artists, avoid_artists,
    llm_candidates, candidate_pool_size, explicit_seeds, similar_only,
    exclude_ids, explicit_exclude_ids=(), allow_feedback_write, pinned_gen,
):
    explicit_seed_set = set(explicit_seeds)
    generation = pinned_gen
    uid, verified_owner, has_account_context = _resolve_account_identity(core)
    if not uid and not explicit_seeds and genre is None and not llm_candidates:
        return {"error": "Cannot determine user ID (MUSIC_U missing or expired?)"}

    def _creds_changed():
        return generation is not None and core._cookie_state()[2] != generation

    # Optional inline feedback batch: validated only after ALL recommendation parameters succeed.
    feedback_applied = None
    if inline_feedback is not None:
        if isinstance(inline_feedback, dict):
            fb_payload = dict(inline_feedback)
            if source_agent and not fb_payload.get("source_agent"):
                fb_payload["source_agent"] = source_agent
            fb_res = record_recommendation_feedback(core, fb_payload)
        else:
            fb_payload = {"items": inline_feedback}
            if source_agent:
                fb_payload["source_agent"] = source_agent
            fb_res = record_recommendation_feedback(core, fb_payload)
        if "error" in fb_res:
            return fb_res
        feedback_applied = fb_res

    now = time.time()
    day_bucket = int(now // 86400)
    request_id = f"req_{uuid.uuid4().hex[:12]}"
    recommendation_batch_id = f"batch_{int(now)}_{uuid.uuid4().hex[:6]}"

    # 1. Load user history + (Daily, Private Radar, Personal FM) concurrently in Wave 1!
    cookie, csrf = core._active_cookie_and_csrf()

    def _run_with_cookie(fn):
        with core.using_cookie(cookie, csrf, generation=pinned_gen):
            return fn()

    want_bg_feeds = bool(has_account_context and genre is None and not similar_only)
    daily_songs = radar_songs = fm_songs = None
    if want_bg_feeds:
        with ThreadPoolExecutor(max_workers=4) as wave1_pool:
            f_hist = wave1_pool.submit(_run_with_cookie, lambda: _fetch_initial_history(core, uid, has_account_context))
            f_daily = wave1_pool.submit(
                _run_with_cookie,
                lambda: core._daily_songs(core.netease_request('/api/v3/discovery/recommend/songs', method='GET')),
            )
            f_radar = wave1_pool.submit(_run_with_cookie, lambda: _fetch_private_radar_tracks(core))
            f_fm = wave1_pool.submit(_run_with_cookie, lambda: _fetch_personal_fm_tracks(core))
            weekly_records, all_time_records, liked_ids, recent_records = f_hist.result()
            daily_songs = f_daily.result()
            radar_songs = f_radar.result()
            fm_songs = f_fm.result()
    else:
        weekly_records, all_time_records, liked_ids, recent_records = _fetch_initial_history(
            core, uid, has_account_context,
        )
    history_sources = {
        "weekly": weekly_records is not None,
        "all_time": all_time_records is not None,
        "liked": liked_ids is not None,
        "recent": recent_records is not None,
    }

    local_ids, local_limited = [], False
    implicit_updates = {"converted_songs": [], "skipped_songs": [], "audited_songs": [], "ignored_songs": []}
    memory = {
        "bandit": {dim: {} for dim in BANDIT_HALF_LIVES},
        "impressions": {},
        "pool_impressions": {},
        "category_cooldowns": {},
        "positive_song_ids": [],
        "negative_song_ids": [],
        "disliked_songs": set(),
        "blocked_songs": set(),
        "blocked_artists": set(),
        "feedback_stats": {"total": 0, "explicit": 0, "implicit": 0, "positive": 0, "negative": 0},
        "quality_metrics": {},
        "recent_notes": [],
        "recent_feedback": [],
    }

    taste = _compute_taste_weights(core, weekly_records, all_time_records, recent_records, now)
    weekly_songs = taste["weekly_songs"]
    weekly_counts = taste["weekly_counts"]
    all_songs = taste["all_songs"]
    all_counts = taste["all_counts"]
    top_artists = taste["top_artists"]
    top_artist_keys = taste["top_artist_keys"]

    local_listening_map = {}
    if verified_owner is not None and os.path.isfile(core.MUSIC_STATE.path):
        try:
            local_listening_map = core.MUSIC_STATE.local_listening_summary(verified_owner)
            if local_listening_map:
                ordered_local = sorted(local_listening_map.items(), key=lambda kv: (-kv[1][1], -kv[0]))
                local_limited = len(ordered_local) > 10000
                local_ids = [sid for sid, _ in ordered_local[:10000]]
            if (
                allow_feedback_write
                and track_impressions
                and not core.READ_ONLY
                and not _creds_changed()
            ):
                # Only red-hearted songs or genuine replays (>=2 weekly or >=3 all-time) count as strong positive.
                # Single audition plays in recent_plays are marked audited (neutral) instead of inflating alpha.
                strong_positive = (
                    set(liked_ids or [])
                    | {sid for sid, plays in weekly_counts.items() if plays >= 2}
                    | {sid for sid, plays in all_counts.items() if plays >= 3}
                )
                auditioned = taste["recent_song_ids"] | set(weekly_songs)
                implicit_updates = core.MUSIC_STATE.reconcile_implicit_conversions(
                    verified_owner, strong_positive, auditioned_ids=auditioned, now=now,
                )
            memory = core.MUSIC_STATE.recommendation_memory(
                verified_owner, now=now, include_quality_metrics=False,
            )
        except (OSError, sqlite3.Error):
            pass

    has_history = any(history_sources.values()) or bool(local_ids)
    warnings = [
        label for source, label in (
            ("weekly", "Weekly play history is unavailable"),
            ("all_time", "All-time play history is unavailable"),
            ("liked", "Liked-song history is unavailable"),
            ("recent", "Recent-play history is unavailable"),
        ) if not history_sources[source]
    ]

    # Fetch liked catalog details + user's owned playlist library (cached 10m) concurrently for full heard & work-key coverage.
    liked_set = set(liked_ids or ())
    if uid and liked_ids:
        with ThreadPoolExecutor(max_workers=2) as lib_pool:
            f_liked_det = lib_pool.submit(_run_with_cookie, lambda: _fetch_liked_details_cached(core, generation, uid, liked_ids))
            # Owned playlists can start fetching playlist details immediately; pass sampled liked IDs so overlapping details aren't refetched!
            sampled_liked_set = set(list(dict.fromkeys(liked_ids))[:1000])
            f_owned = lib_pool.submit(_run_with_cookie, lambda: _fetch_owned_playlists_cached(core, generation, uid, sampled_liked_set))
            liked_details = f_liked_det.result()
            owned_ids, owned_songs, owned_song_playlists, owned_ok = f_owned.result()
    elif uid:
        liked_details = {}
        owned_ids, owned_songs, owned_song_playlists, owned_ok = _fetch_owned_playlists_cached(core, generation, uid, liked_set)
    else:
        liked_details = {}
        owned_ids, owned_songs, owned_song_playlists, owned_ok = (set(), {}, {}, False)
    recent_songs_by_id = {}
    for _, rsong in (recent_records or [])[:100]:
        sid = core._positive_int(rsong.get("id"))
        if sid is not None and sid not in recent_songs_by_id:
            recent_songs_by_id[sid] = rsong

    known_ids = set(weekly_songs) | set(all_songs) | liked_set | owned_ids
    known_ids.update(taste["recent_song_ids"])
    known_ids.update(local_ids)

    # Canonical (title, artist) work-key index across ALL heard & owned-playlist sources!
    known_work_keys = set()
    for song_map in (weekly_songs, all_songs, recent_songs_by_id, liked_details, owned_songs):
        for song in song_map.values():
            known_work_keys.update(
                _work_keys(song.get("name"), core._song_artist_names(song), aliases=extract_aliases(song))
            )

    history_index = build_history_index(
        core,
        weekly_songs=weekly_songs, weekly_counts=weekly_counts,
        all_songs=all_songs, all_counts=all_counts,
        recent_records=recent_records, liked_ids=liked_ids, liked_details=liked_details,
        owned_songs=owned_songs, owned_song_playlists=owned_song_playlists,
        local_listening_map=local_listening_map,
    )

    blocked_songs = set(memory["blocked_songs"])
    disliked_songs = set(memory.get("disliked_songs") or ()) - blocked_songs
    blocked_artists = set(memory["blocked_artists"])
    avoid_artist_keys = {a.casefold() for a in avoid_artists}
    focus_artist_keys = {a.casefold() for a in focus_artists}
    recent_exposed_ids = (
        {
            sid for sid, imp in memory["impressions"].items()
            if (now - float(imp["last_shown_at"])) < 72 * 3600 and int(imp.get("converted", 0)) == 0
        }
        if exclude_recent_exposures else set()
    )

    steering = {
        "moods": moods,
        "styles": req_styles,
        "languages": languages,
        "decades": decades,
        "tempo": tempo,
        "tempo_range": tempo_range,
        "focus_artists": focus_artists,
        "focus_artist_keys": focus_artist_keys,
        "avoid_artists": avoid_artists,
    }
    wants_instrumental = any(
        any(tok in txt.casefold() for tok in ("纯音乐", "伴奏", "instrumental", "轻音乐"))
        for txt in (*(languages or ()), *(moods or ()), *(req_styles or ()), *((genre,) if genre else ()))
    )
    wants_functional_audio = any(
        any(tok in txt.casefold() for tok in ("助眠", "白噪音", "冥想", "睡眠", "脑波", "asmr", "催眠", "sleep", "noise", "hz", "binaural"))
        for txt in (*(moods or ()), *((genre,) if genre else ()))
    )
    wants_study_bg = any(m in ("学习", "工作") for m in (moods or ())) or (genre in ("学习", "工作"))
    seed_focused = bool(explicit_seeds)
    seed_context_key = ",".join(str(sid) for sid in sorted(explicit_seeds)) if seed_focused else ""

    # 1b. Build stratified 4-layer user taste profile (up to ~30 diverse tracks across explicit/recent/liked/all-time).
    profile_entries = {}  # song_id -> (song_dict, weight, layer)
    layer_counts = Counter()

    def _add_profile_layer(song_id, song_obj, weight, layer, artist_cap_counter, *, max_per_artist=2):
        if song_id in profile_entries:
            prev_song, prev_w, prev_layer = profile_entries[song_id]
            if weight > prev_w:
                profile_entries[song_id] = (song_obj or prev_song, weight, prev_layer)
            return False
        artists_here = core._song_artist_names(song_obj) if song_obj else []
        primary = artists_here[0].casefold() if artists_here else ""
        if primary and max_per_artist and artist_cap_counter[primary] >= max_per_artist:
            return False
        profile_entries[song_id] = (song_obj, weight, layer)
        layer_counts[layer] += 1
        if primary:
            artist_cap_counter[primary] += 1
        return True

    # Layer 0: Explicit requested seeds (highest immediate anchor weight).
    seed_layer_artists = Counter()
    for sid in explicit_seeds:
        song_obj = weekly_songs.get(sid) or all_songs.get(sid) or recent_songs_by_id.get(sid) or liked_details.get(sid)
        _add_profile_layer(sid, song_obj, 1.6, "explicit_seed", seed_layer_artists, max_per_artist=0)

    # Layer 1: Explicit positive feedback tracks (up to 8, weight 1.5), batching explicit_seeds in the same lookup.
    exp_pos_ids = list(memory.get("positive_song_ids") or ())[:12]
    exp_neg_ids = list(memory.get("negative_song_ids") or ())[:10]
    missing_fb_ids = list(dict.fromkeys(
        sid for sid in (explicit_seeds + exp_pos_ids + exp_neg_ids)
        if sid not in weekly_songs and sid not in all_songs and sid not in recent_songs_by_id
        and sid not in liked_details and sid not in owned_songs
    ))
    fb_details = {core._positive_int(s["id"]): s for s in core._song_details(missing_fb_ids)} if missing_fb_ids else {}
    for sid in explicit_seeds:
        if sid in profile_entries and not profile_entries[sid][0] and sid in fb_details:
            _, prev_w, prev_layer = profile_entries[sid]
            profile_entries[sid] = (fb_details[sid], prev_w, prev_layer)

    def _known_song_obj(sid):
        return (
            weekly_songs.get(sid)
            or all_songs.get(sid)
            or recent_songs_by_id.get(sid)
            or liked_details.get(sid)
            or owned_songs.get(sid)
            or fb_details.get(sid)
        )

    pos_artists = Counter()
    pos_added = 0
    for sid in exp_pos_ids:
        if pos_added >= 8:
            break
        if _add_profile_layer(sid, _known_song_obj(sid), 1.5, "explicit_positive", pos_artists, max_per_artist=2):
            pos_added += 1

    # Layer 2: Short-term recent plays & weekly top (up to 10, weight 1.2).
    recent_artists = Counter()
    recent_added = 0
    for sid, _ in Counter(weekly_counts).most_common(12):
        if recent_added >= 10:
            break
        if _add_profile_layer(sid, weekly_songs.get(sid), 1.2, "recent", recent_artists, max_per_artist=2):
            recent_added += 1
    for sid, rsong in recent_songs_by_id.items():
        if recent_added >= 10:
            break
        if _add_profile_layer(sid, rsong, 1.15, "recent", recent_artists, max_per_artist=2):
            recent_added += 1

    # Layer 3: Liked songs (up to 8 strided across recent + deeper library, weight 0.8).
    liked_artists = Counter()
    liked_added = 0
    if liked_ids:
        stride = max(1, len(liked_ids) // 16)
        sampled_liked = list(dict.fromkeys(list(liked_ids[:6]) + list(liked_ids[6::stride])[:14]))
        for sid in sampled_liked:
            if liked_added >= 8:
                break
            if _add_profile_layer(sid, liked_details.get(sid), 0.8, "liked", liked_artists, max_per_artist=2):
                liked_added += 1

    # Layer 4: Long-term stable all-time anchors (up to 6, weight 0.5 — cannot drown recent shifts!).
    all_artists_cap = Counter()
    all_added = 0
    for sid, _ in Counter(all_counts).most_common(16):
        if all_added >= 6:
            break
        if _add_profile_layer(sid, all_songs.get(sid), 0.5, "all_time", all_artists_cap, max_per_artist=2):
            all_added += 1

    missing_profile_ids = [sid for sid, (obj, _, _) in profile_entries.items() if not obj]
    fetched_profile_details = (
        {core._positive_int(s["id"]): s for s in core._song_details(missing_profile_ids)}
        if missing_profile_ids else {}
    )
    profile_song_objs = {}
    profile_songs = []
    profile_weights = {}
    for sid, (obj, w, _) in profile_entries.items():
        resolved = obj or fetched_profile_details.get(sid, {})
        profile_song_objs[sid] = resolved
        profile_songs.append(dict(core._song_summary(resolved), id=sid))
        profile_weights[sid] = w

    profile_meta = core.MUSIC_METADATA.get_many(
        core._CORE_REF, list(profile_entries.keys()) + exp_neg_ids[:8],
    ) if (profile_entries or exp_neg_ids) else {}
    profile = preference_profile(
        profile_songs, profile_meta,
        weights=profile_weights,
        sample_layers={k: v for k, v in layer_counts.items() if v > 0},
    )
    negative_profile = None
    if exp_neg_ids:
        neg_songs = [dict(core._song_summary(_known_song_obj(sid) or {}), id=sid) for sid in exp_neg_ids[:8]]
        negative_profile = preference_profile(neg_songs, profile_meta)
    known_exact_styles, known_style_families = _known_style_families(profile, memory["bandit"])

    # 2. Candidate collection container (supports multi-channel fusion + canonical work-key deduplication).
    candidates = {}
    work_key_to_cand_id = {}
    filtered_heard_ids = set()
    filtered_heard_variants = set()
    filtered_duplicate_versions = set()
    filtered_non_music = set()
    filtered_excluded = set()
    filtered_blocked = set()
    filtered_disliked = set()
    filtered_avoided = set()
    filtered_recent_exposures = set()
    excluded = set(exclude_ids)
    rejected_work_keys = set()
    rejected_ids = list(blocked_songs | disliked_songs)
    if rejected_ids:
        for rsid in rejected_ids:
            robj = fb_details.get(rsid) or _known_song_obj(rsid)
            if robj:
                rejected_work_keys.update(
                    _work_keys(robj.get("name"), core._song_artist_names(robj), aliases=extract_aliases(robj))
                )
        if os.path.isfile(core.MUSIC_STATE.path):
            try:
                for ent in core.MUSIC_STATE.get_song_entities(rejected_ids[:200]).values():
                    title = ent.get("title")
                    art_str = ent.get("artist") or ""
                    arts = [a.strip() for a in str(art_str).split(",") if a.strip()]
                    if title and title != "?" and arts:
                        rejected_work_keys.update(_work_keys(title, arts))
            except (OSError, sqlite3.Error):
                pass
    source_count = 0
    bandit_sources = memory["bandit"].get("source", {})

    def add_candidate(song, source, reason, *, rank=0, channel_total=10, confidence=1.0,
                      discovery_category=None, language_recall=False, playlist_name="",
                      source_song_id=None, source_song_title=None, source_playlist_id=None,
                      relation=None):
        song_id = core._positive_int(song.get("id"))
        if song_id is None or song_id in explicit_seed_set:
            return
        if song_id in excluded:
            filtered_excluded.add(song_id)
            return
        if song_id in blocked_songs:
            filtered_blocked.add(song_id)
            return
        if song_id in disliked_songs:
            filtered_disliked.add(song_id)
            return
        if song_id in recent_exposed_ids:
            filtered_recent_exposures.add(song_id)
            return
        artist_list = core._song_artist_names(song)
        artist_keys = {a.casefold() for a in artist_list}
        if artist_keys.intersection(blocked_artists):
            filtered_blocked.add(song_id)
            return
        if artist_keys.intersection(avoid_artist_keys):
            filtered_avoided.add(song_id)
            return
        raw_title = song.get("name") or ""
        album_obj = song.get("al") or song.get("album")
        raw_album = album_obj.get("name", "") if isinstance(album_obj, dict) else ""
        if _is_non_music_audio(
            raw_title, artist_list, raw_album, playlist_name,
            allow_functional=wants_functional_audio, allow_study_bg=wants_study_bg,
        ):
            filtered_non_music.add(song_id)
            return
        if not wants_instrumental and _is_instrumental_variant(raw_title):
            filtered_duplicate_versions.add(song_id)
            return
        cand_wkeys = _work_keys(raw_title, artist_list, aliases=extract_aliases(song))
        if cand_wkeys and rejected_work_keys.intersection(cand_wkeys):
            filtered_disliked.add(song_id)
            return
        if not include_heard:
            if song_id in known_ids:
                filtered_heard_ids.add(song_id)
                return
            if cand_wkeys and known_work_keys.intersection(cand_wkeys):
                filtered_heard_ids.add(song_id)
                filtered_heard_variants.add(song_id)
                return
            if has_history:
                ev_match = evaluate_listening_evidence(
                    core, song, history_index=history_index, has_history=True, search_coverage=None,
                )["match_status"]
                if ev_match in ("exact_id", "isrc_match", "canonical_match", "title_artist_match", "version_match", "probable_match"):
                    filtered_heard_ids.add(song_id)
                    if ev_match != "exact_id":
                        filtered_heard_variants.add(song_id)
                    return

        clean_reason = _sanitize_text(reason, max_len=240)
        clean_pl_name = _sanitize_text(playlist_name, max_len=120)
        clean_src_title = _sanitize_text(source_song_title, max_len=140) if source_song_title else None

        familiar_artist = next((name for name in artist_list if name.casefold() in top_artist_keys), None)
        base = _base_channel_score(source, bool(familiar_artist), novelty, confidence=confidence)
        rank_factor = 1.0 - 0.18 * (rank / max(1, channel_total))
        channel_mult = _bandit_channel_multiplier(bandit_sources, source, novelty)
        contribution = base * rank_factor * channel_mult

        # Entity/version dedupe: merge alternate IDs / remasters / live cuts into the studio original!
        canonical_id = song_id
        merged_variant_note = None
        matched_id = next((work_key_to_cand_id[k] for k in cand_wkeys if k in work_key_to_cand_id), None)
        if matched_id is not None and matched_id != song_id and matched_id in candidates:
            existing_cand = candidates[matched_id]
            new_is_variant = _is_secondary_version(raw_title)
            old_is_variant = _is_secondary_version(existing_cand.get("name", ""))
            if old_is_variant and not new_is_variant:
                # Promote the studio original over the secondary variant while keeping fused recall evidence.
                summary = dict(core._song_summary(song), id=song_id)
                existing_cand.update(summary)
                existing_cand["raw_song"] = song
                existing_cand["artist_list"] = artist_list or existing_cand["artist_list"]
                existing_cand["work_keys"] = set(existing_cand.get("work_keys") or ()) | cand_wkeys
                candidates.pop(matched_id, None)
                candidates[song_id] = existing_cand
                for wk in existing_cand["work_keys"]:
                    work_key_to_cand_id[wk] = song_id
                filtered_duplicate_versions.add(matched_id)
                merged_variant_note = f"promoted_studio_over_variant:{matched_id}"
                canonical_id = song_id
            else:
                filtered_duplicate_versions.add(song_id)
                merged_variant_note = f"deduped_alternate_version:{song_id}"
                canonical_id = matched_id

        existing = candidates.get(canonical_id)
        if existing is None:
            summary = dict(core._song_summary(song), id=canonical_id)
            existing = dict(
                summary,
                raw_song=song,
                artist_list=artist_list,
                familiar_artist=familiar_artist,
                work_keys=set(cand_wkeys),
                sources=[],
                reasons=[],
                contributions=[],
                retrieval_evidence=[],
                _filter_rerank_notes=[],
                metadata={},
                primary_style="",
                discovery_category=discovery_category,
                language_recall=bool(language_recall),
            )
            candidates[canonical_id] = existing
            for wk in cand_wkeys:
                work_key_to_cand_id[wk] = canonical_id
        else:
            if not existing["artist_list"] and artist_list:
                existing["artist_list"] = artist_list
            if not existing["familiar_artist"] and familiar_artist:
                existing["familiar_artist"] = familiar_artist
            if (not existing.get("year")) and core._song_summary(song).get("year"):
                existing["year"] = core._song_summary(song)["year"]
            if discovery_category and not existing.get("discovery_category"):
                existing["discovery_category"] = discovery_category
            if language_recall:
                existing["language_recall"] = True
            if cand_wkeys:
                existing["work_keys"].update(cand_wkeys)
                for wk in cand_wkeys:
                    work_key_to_cand_id[wk] = canonical_id

        if merged_variant_note and merged_variant_note not in existing["_filter_rerank_notes"]:
            existing["_filter_rerank_notes"].append(merged_variant_note)
        if source not in existing["sources"]:
            existing["sources"].append(source)
        if clean_reason and clean_reason not in existing["reasons"]:
            existing["reasons"].append(clean_reason)
        if familiar_artist:
            clean_fam = _sanitize_text(familiar_artist, max_len=80)
            evidence = f"歌手 {clean_fam} 出现在你的常听排行中。"
            if evidence not in existing["reasons"]:
                existing["reasons"].append(evidence)
        existing["contributions"].append((source, contribution))
        existing["retrieval_evidence"].append({
            "channel": source,
            "rank": int(rank) + 1,
            "raw_score": round(contribution, 4),
            "channel_confidence": round(float(confidence), 3),
            "source_song_id": source_song_id,
            "source_song_title": clean_src_title,
            "source_playlist_id": source_playlist_id,
            "source_playlist_name": clean_pl_name or None,
            "relation": relation or source,
            "co_occurrence_count": 0,
            "reason": clean_reason,
        })

    # 3 & 4. Recall Channels A/B/C: Daily + Private Radar + Personal FM (already fetched in Wave 1).
    bg_feed_conf = 0.52 if seed_focused else 1.0

    if daily_songs is not None and genre is None:
        source_count += 1
        total_daily = len(daily_songs)
        for rank, song in enumerate(daily_songs):
            add_candidate(
                song, "daily", "来自网易云今日私人推荐。",
                rank=rank, channel_total=total_daily, confidence=bg_feed_conf,
                relation="netease_daily_feed",
            )
    elif genre is None and not similar_only and not llm_candidates:
        warnings.append("Daily recommendations are unavailable")

    if has_account_context and genre is None and not similar_only:
        if radar_songs:
            source_count += 1
            radar_pid = core._positive_int(core.PRIVATE_RADAR_ID)
            for rank, song in enumerate(radar_songs):
                add_candidate(
                    song, "private_radar", "来自你的网易云私人雷达。",
                    rank=rank, channel_total=len(radar_songs), confidence=bg_feed_conf,
                    source_playlist_id=radar_pid, playlist_name="私人雷达",
                    relation="netease_private_radar",
                )
        if fm_songs:
            source_count += 1
            for rank, song in enumerate(fm_songs):
                add_candidate(
                    song, "personal_fm", "来自你的网易云私人 FM 实时推荐。",
                    rank=rank, channel_total=len(fm_songs), confidence=bg_feed_conf,
                    relation="netease_personal_fm",
                )

    # 5. Diverse Multi-Cluster & Multi-Language Seed Selection + Recall Channel D (Similar Songs).
    def _seed_primary_artist(sid):
        obj = profile_song_objs.get(sid) or _known_song_obj(sid) or {}
        names = core._song_artist_names(obj)
        return names[0].casefold() if names else ""

    if explicit_seeds:
        seed_sources = {sid: "requested" for sid in explicit_seeds}
    else:
        seed_sources = {}
        seed_artists = set()

        def _try_add_seed(sid, source_label, *, allow_dup_artist=False, allow_secondary=False):
            if sid in seed_sources:
                return False
            obj = profile_song_objs.get(sid) or _known_song_obj(sid) or {}
            title = obj.get("name") or ""
            if not allow_secondary and title:
                if _is_secondary_version(title) or _is_instrumental_variant(title):
                    return False
                if not wants_instrumental and _norm_language(profile_meta.get(sid, {}).get("language", "")) == "纯音乐":
                    return False
            art = _seed_primary_artist(sid)
            if art and not allow_dup_artist and art in seed_artists:
                return False
            seed_sources[sid] = source_label
            if art:
                seed_artists.add(art)
            return True

        # Top weekly/all-time plays (preferring original studio vocal tracks & distinct artists first).
        play_ranked = [sid for sid, _ in Counter(weekly_counts or all_counts).most_common(12)]
        for sid in play_ranked:
            if len(seed_sources) >= 3:
                break
            _try_add_seed(sid, "plays", allow_dup_artist=False, allow_secondary=False)
        for sid in play_ranked:
            if len(seed_sources) >= 3:
                break
            _try_add_seed(sid, "plays", allow_dup_artist=True, allow_secondary=True)

        # Include 1 recent explicit positive song if available so positive feedback fuels better recall!
        for sid in exp_pos_ids[:6]:
            if _try_add_seed(sid, "liked", allow_dup_artist=False, allow_secondary=False):
                break

        # Liked library anchors.
        liked_seed_added = 0
        for sid in (liked_ids or [])[:16]:
            if liked_seed_added >= 2:
                break
            if _try_add_seed(sid, "liked", allow_dup_artist=(liked_seed_added == 0 and len(seed_sources) < 4), allow_secondary=False):
                liked_seed_added += 1
        if liked_seed_added == 0:
            for sid in (liked_ids or [])[:4]:
                if _try_add_seed(sid, "liked", allow_dup_artist=True, allow_secondary=True):
                    break

        if mode == "explore" and len(seed_sources) < 5:
            for sid in recent_songs_by_id:
                if _try_add_seed(sid, "recent", allow_dup_artist=False):
                    break

        # General multi-language coverage: guarantee every major language in the user's stratified profile
        # (>=15% weighted share, or explicitly requested in steering.languages) gets taste-aligned seed recall!
        if genre is None and not similar_only:
            target_langs = []
            for req in languages:
                norm_req = _norm_language(req)
                if norm_req and norm_req not in target_langs:
                    target_langs.append(norm_req)
            prof_w_langs = profile.get("weighted_languages") or {}
            grouped_shares = Counter()
            for raw_l, share in prof_w_langs.items():
                nl = _norm_language(raw_l)
                if nl:
                    grouped_shares[nl] += float(share)
            for nl, share in grouped_shares.most_common(4):
                if share >= 0.15 and nl not in target_langs:
                    target_langs.append(nl)

            seed_lang_counts = Counter(
                _norm_language(profile_meta.get(sid, {}).get("language", ""))
                for sid in seed_sources
            )
            extra_lang_seeds = 0
            # Candidate profile songs ordered by layer weight (explicit_positive > recent > liked > all_time).
            weighted_profile_ids = sorted(
                profile_entries.keys(),
                key=lambda sid: (-profile_weights.get(sid, 0.0), sid),
            )
            for nl in target_langs:
                desired_for_lang = 2 if (grouped_shares.get(nl, 0.0) >= 0.25 or nl in {_norm_language(x) for x in languages}) else 1
                while seed_lang_counts[nl] < desired_for_lang and extra_lang_seeds < 2 and len(seed_sources) < 7:
                    picked_sid = None
                    for cand_sid in weighted_profile_ids:
                        if cand_sid in seed_sources:
                            continue
                        if _norm_language(profile_meta.get(cand_sid, {}).get("language", "")) != nl:
                            continue
                        if _try_add_seed(cand_sid, "liked", allow_dup_artist=False):
                            picked_sid = cand_sid
                            break
                    if picked_sid is None:
                        break
                    seed_lang_counts[nl] += 1
                    extra_lang_seeds += 1

    missing_seeds = [
        sid for sid in seed_sources
        if not (profile_song_objs.get(sid) or _known_song_obj(sid))
    ]
    fetched_seeds = {core._positive_int(song["id"]): song for song in core._song_details(missing_seeds)} if missing_seeds else {}
    seed_records = {}
    seed_songs = []
    seed_sim_targets = []
    for seed_id, source in seed_sources.items():
        seed = (
            profile_song_objs.get(seed_id)
            or _known_song_obj(seed_id)
            or fetched_seeds.get(seed_id, {})
        )
        seed_records[seed_id] = seed
        summary = dict(core._song_summary(seed), id=seed_id)
        seed_songs.append({"id": seed_id, "name": summary["name"], "artists": summary["artists"], "source": source})
        if genre is not None:
            continue
        seed_label = f"《{summary['name']}》"
        if summary["name"] == "?":
            if seed.get("t") == 1 and not seed.get("name"):
                warnings.append(
                    f"Title for seed song {seed_id} is unavailable (NetEase returned an unlinked cloud/removed track stub; "
                    f"search by title/artist and pass the official catalog song_id instead)"
                )
            else:
                warnings.append(f"Title for seed song {seed_id} is unavailable")
            seed_label = f"ID {seed_id}"
        seed_sim_targets.append((seed_id, source, summary, seed_label))

    if seed_sim_targets:
        if len(seed_sim_targets) > 1:
            with ThreadPoolExecutor(max_workers=min(len(seed_sim_targets), 6)) as sim_pool:
                sim_results = list(sim_pool.map(
                    lambda item: _run_with_cookie(lambda sid=item[0]: core._similar_songs(sid)),
                    seed_sim_targets,
                ))
        else:
            sim_results = [core._similar_songs(seed_sim_targets[0][0])]
        for (seed_id, source, summary, seed_label), (songs, error) in zip(seed_sim_targets, sim_results):
            if error:
                warnings.append(f"Similar songs for seed {seed_id} are unavailable")
                continue
            origin = {"requested": "指定歌曲", "liked": "红心歌曲", "plays": "播放排行中的歌曲", "recent": "最近听过的歌曲"}[source]
            source_count += 1
            for rank, song in enumerate(songs):
                add_candidate(
                    song, "similar", f"网易云将这首歌列为{origin} {seed_label} 的相似歌曲。",
                    rank=rank, channel_total=len(songs),
                    source_song_id=seed_id,
                    source_song_title=(summary["name"] if summary["name"] != "?" else None),
                    relation=f"netease_similar_1hop:{source}",
                )

    # 5b. When explicit seeds drive the request, deepen seed-anchored graph recall (2-hop similar + seed-artist siblings)
    # concurrently so the seed actually defines the candidate pool without adding serial RTTs!
    if seed_focused and genre is None:
        hop1_anchors = []
        hop1_artists = set()
        for cid, cand in candidates.items():
            if "similar" not in cand["sources"] or cid in explicit_seed_set:
                continue
            art = cand["artist_list"][0].casefold() if cand["artist_list"] else ""
            if art and art in hop1_artists:
                continue
            hop1_anchors.append((cid, cand["name"]))
            if art:
                hop1_artists.add(art)
            if len(hop1_anchors) >= 3:
                break
        sibling_specs = []
        seen_seed_aids = set()
        for anchor_sid, anchor_seed in list(seed_records.items())[:2]:
            anchor_title = core._song_summary(anchor_seed).get("name")
            for art in core._artist_relation_artists(anchor_seed.get("ar") or anchor_seed.get("artists"))[:1]:
                aid = core._positive_int(art.get("id"))
                aname = art.get("name") or ""
                if aid is None or aid in seen_seed_aids or _norm(aname) in (blocked_artists | avoid_artist_keys):
                    continue
                seen_seed_aids.add(aid)
                sibling_specs.append((anchor_sid, anchor_title, aid, aname))
        hop2_results = []
        sib_results = []
        total_seed_jobs = len(hop1_anchors) + len(sibling_specs)
        if total_seed_jobs > 1:
            with ThreadPoolExecutor(max_workers=min(total_seed_jobs, 5)) as hop_pool:
                hop_futs = [
                    hop_pool.submit(_run_with_cookie, lambda hid=hop_id: core._similar_songs(hid))
                    for hop_id, _ in hop1_anchors
                ]
                sib_futs = [
                    hop_pool.submit(_run_with_cookie, lambda a_id=aid: core.netease_request(f'/api/artist/top/song?id={a_id}', method='GET'))
                    for _, _, aid, _ in sibling_specs
                ]
                hop2_results = [f.result() for f in hop_futs]
                sib_results = [f.result() for f in sib_futs]
        else:
            hop2_results = [core._similar_songs(hop_id) for hop_id, _ in hop1_anchors]
            sib_results = [core.netease_request(f'/api/artist/top/song?id={aid}', method='GET') for _, _, aid, _ in sibling_specs]

        for (hop_id, hop_name), (hop_songs, hop_err) in zip(hop1_anchors, hop2_results):
            if hop_err or not hop_songs:
                continue
            hop_label = f"《{hop_name}》" if hop_name and hop_name != "?" else f"ID {hop_id}"
            for rank, song in enumerate(hop_songs):
                if core._positive_int(song.get("id")) == hop_id:
                    continue
                add_candidate(
                    song, "similar", f"与种子相似曲 {hop_label} 二度相邻。",
                    rank=rank, channel_total=len(hop_songs), confidence=0.88,
                    source_song_id=hop_id,
                    source_song_title=(hop_name if hop_name and hop_name != "?" else None),
                    relation="netease_similar_2hop",
                )
        for (anchor_sid, anchor_title, aid, aname), raw_top in zip(sibling_specs, sib_results):
            if core._object(raw_top).get("code") != 200:
                continue
            top_songs = core._record_list(core._object(raw_top).get("songs"), id_key="id") or []
            added_sib = 0
            for rank, song in enumerate(top_songs):
                if added_sib >= 4:
                    break
                sid = core._positive_int(song.get("id"))
                if sid is None or sid in explicit_seed_set or (not include_heard and sid in known_ids):
                    continue
                add_candidate(
                    song, "related_album", f"来自种子歌手 {aname} 的其他作品。" if aname else "来自种子歌手的其他作品。",
                    rank=rank, channel_total=len(top_songs), confidence=0.92,
                    source_song_id=anchor_sid,
                    source_song_title=(anchor_title if anchor_title != "?" else None),
                    relation="seed_artist_sibling",
                )
                added_sib += 1

    # 7. Recall Channel E: Explicit Genre / Mood / Language Steering / Multi-Direction Exploration Categories.
    exploration_genres = []
    opportunistic_wildcard = False
    implicit_mood_category = False
    language_categories_to_pull = []

    if genre is not None:
        exploration_genres = [genre]
    else:
        if moods:
            mood_cat = next((m for m in moods if m in MOOD_CATEGORIES), None)
            if mood_cat:
                exploration_genres = [mood_cat]
                implicit_mood_category = True
        if languages and not similar_only:
            for req_lang in languages:
                cat_name = _LANGUAGE_TO_CATEGORY.get(_norm_language(req_lang))
                if cat_name and cat_name not in language_categories_to_pull and cat_name not in exploration_genres:
                    language_categories_to_pull.append(cat_name)
        if not exploration_genres and (mode == "explore" or wildcard_slots > 0):
            explore_count = 2 if (wildcard_slots >= 2 and mode != "familiar") else 1
            exploration_genres = _pick_exploration_genres(
                profile,
                memory["bandit"].get("style", {}),
                memory["bandit"].get("tag", {}),
                memory.get("category_cooldowns", {}),
                count=explore_count,
                now=now,
                day_bucket=day_bucket,
                context_key=seed_context_key,
            )
            opportunistic_wildcard = (mode != "explore")

    wants_classical = (
        (genre and "古典" in genre)
        or "古典" in known_style_families
        or any("古典" in m for m in moods)
        or any("古典" in s or "classical" in s.casefold() for s in req_styles)
    )

    # Pre-fetch Categories E, Related Albums F, Focus Artists, and LLM Candidates G concurrently!
    all_cats_to_fetch = list(dict.fromkeys([*exploration_genres, *language_categories_to_pull[:2]]))
    rel_anchors = (
        list(seed_records.items())[: (2 if (seed_focused or mode == "explore") else 1)]
        if (genre is None and seed_records and (seed_focused or mode == "explore" or novelty >= 0.65 or wildcard_slots > 0))
        else []
    )
    want_focus = bool(focus_artists and genre is None)
    llm_ids = [item["song_id"] for item in llm_candidates] if llm_candidates else []
    prefetched_cats = {}
    prefetched_rel = []
    prefetched_focus = []
    llm_details = {}
    total_ext_jobs = len(all_cats_to_fetch) + len(rel_anchors) + (1 if want_focus else 0) + (1 if llm_ids else 0)
    if total_ext_jobs > 1:
        with ThreadPoolExecutor(max_workers=min(total_ext_jobs, 6)) as ext_pool:
            cat_futs = {cn: ext_pool.submit(_run_with_cookie, lambda c=cn: core._category_songs(c)) for cn in all_cats_to_fetch}
            rel_futs = [
                ext_pool.submit(
                    _run_with_cookie,
                    lambda s=aseed: _related_album_songs_filtered(core, s, blocked_artists | avoid_artist_keys),
                )
                for _, aseed in rel_anchors
            ]
            foc_fut = ext_pool.submit(_run_with_cookie, lambda: _focus_artist_tracks(core, focus_artists)) if want_focus else None
            llm_fut = ext_pool.submit(_run_with_cookie, lambda: core._song_details(llm_ids)) if llm_ids else None
            prefetched_cats = {cn: fut.result() for cn, fut in cat_futs.items()}
            prefetched_rel = [fut.result() for fut in rel_futs]
            if foc_fut is not None:
                prefetched_focus = foc_fut.result()
            if llm_fut is not None:
                llm_details = {core._positive_int(song["id"]): song for song in llm_fut.result()}
    else:
        for cn in all_cats_to_fetch:
            prefetched_cats[cn] = core._category_songs(cn)
        for _, aseed in rel_anchors:
            prefetched_rel.append(_related_album_songs_filtered(core, aseed, blocked_artists | avoid_artist_keys))
        if want_focus:
            prefetched_focus = _focus_artist_tracks(core, focus_artists)
        if llm_ids:
            llm_details = {core._positive_int(song["id"]): song for song in core._song_details(llm_ids)}

    def _pull_category(cat_name, *, cat_limit, mark_language=False):
        nonlocal source_count
        category = prefetched_cats[cat_name] if cat_name in prefetched_cats else core._category_songs(cat_name)
        if category is None:
            return None
        source_count += 1
        cat_artists = Counter()
        cat_added = 0
        for rank, entry in enumerate(category):
            if cat_added >= cat_limit:
                break
            if isinstance(entry, (tuple, list)) and len(entry) >= 3:
                song, name, pl_id = entry[0], entry[1], core._positive_int(entry[2])
            else:
                song, name = entry[0], entry[1]
                pl_id = None
            p_artists = core._song_artist_names(song)
            clean_name = _sanitize_text(name or "", max_len=120)
            if _is_non_music_audio(
                song.get("name") or "", p_artists, "", clean_name,
                allow_functional=wants_functional_audio, allow_study_bg=wants_study_bg,
            ):
                sid = core._positive_int(song.get("id"))
                if sid is not None:
                    filtered_non_music.add(sid)
                continue
            primary = p_artists[0].casefold() if p_artists else ""
            if genre is None:
                if not wants_classical and cat_name != "古典":
                    haystack = " ".join((
                        clean_name,
                        str(song.get("name") or ""),
                        " ".join(p_artists),
                    )).casefold()
                    if any(hint in haystack for hint in _CLASSICAL_HINTS):
                        continue
                if primary and cat_artists[primary] >= 1:
                    continue
            evidence = f"来自网易云「{cat_name}」分类歌单"
            before_count = len(candidates)
            add_candidate(
                song, "category", f"{evidence}《{clean_name}》。" if clean_name else f"{evidence}。",
                rank=rank, channel_total=len(category),
                discovery_category=(None if mark_language else cat_name),
                language_recall=mark_language,
                playlist_name=clean_name,
                source_playlist_id=pl_id,
                relation=f"category_playlist:{cat_name}",
            )
            if len(candidates) > before_count:
                cat_added += 1
                if genre is None and primary:
                    cat_artists[primary] += 1
        return cat_added

    explored_categories_used = []
    if exploration_genres:
        per_cat_limit = (None if genre is not None else max(6, 12 // len(exploration_genres)))
        for cat_name in exploration_genres:
            added_cnt = _pull_category(cat_name, cat_limit=(999 if per_cat_limit is None else per_cat_limit))
            if added_cnt is not None:
                explored_categories_used.append(cat_name)
                # If an implicit quiet/mood category was mostly sleep-noise/study-loops/classical, supplement with
                # genuine quiet music playlists ('治愈' / '夜晚') so the mood still has real music candidates.
                if implicit_mood_category and cat_name == "安静" and added_cnt < 4:
                    for fallback_cat in ("治愈", "夜晚"):
                        extra = _pull_category(fallback_cat, cat_limit=6)
                        if extra:
                            break
            elif not opportunistic_wildcard:
                warnings.append(f"Playlist category {cat_name} is unavailable")
    for lang_cat in language_categories_to_pull[:2]:
        _pull_category(lang_cat, cat_limit=8, mark_language=True)

    exploration_genre = explored_categories_used[0] if explored_categories_used else (
        exploration_genres[0] if (exploration_genres and not opportunistic_wildcard) else None
    )

    # 8. Recall Channel F: Deep-cut Related Artist Albums (+ focus artists).
    for (anchor_sid, anchor_seed), related_songs in zip(rel_anchors, prefetched_rel):
        anchor_title = core._song_summary(anchor_seed).get("name")
        if related_songs:
            source_count += 1
            for rank, item in enumerate(related_songs):
                song, reason = item[0], item[1]
                add_candidate(
                    song, "related_album", reason, rank=rank, channel_total=len(related_songs),
                    source_song_id=anchor_sid,
                    source_song_title=(anchor_title if anchor_title != "?" else None),
                    relation="similar_artist_album",
                )

    if want_focus and prefetched_focus:
        source_count += 1
        for rank, item in enumerate(prefetched_focus):
            song, reason = item[0], item[1]
            add_candidate(
                song, "related_album", reason, rank=rank, channel_total=len(prefetched_focus),
                relation="focus_artist_top_tracks",
            )

    # 9. Recall Channel G: Cloud LLM-injected candidates (LLM Co-Reasoning!).
    if llm_candidates:
        llm_added = 0
        for rank, entry in enumerate(llm_candidates):
            song = llm_details.get(entry["song_id"])
            if not song:
                warnings.append(f"LLM candidate song {entry['song_id']} could not be resolved")
                continue
            llm_added += 1
            reason = entry["reason"] or "由调用端大模型结合你的语境与音乐知识补充推荐。"
            add_candidate(
                song, "llm_candidate", reason, rank=rank, channel_total=len(llm_candidates),
                confidence=entry["confidence"], relation="llm_suggested_candidate",
            )
        if llm_added:
            source_count += 1

    if _creds_changed():
        return {"error": "NetEase credentials changed during recommendation. Try again."}
    if not source_count:
        return {"error": "Failed to build recommendations", "history_sources": history_sources, "warnings": warnings}

    # 10. Pre-score with multi-source co-occurrence fusion to pick top candidates for metadata enrichment.
    def fuse_recall(contributions):
        ordered = sorted((val for _, val in contributions), reverse=True)
        if not ordered:
            return 0.0, 0.0
        primary = ordered[0]
        co_bonus = sum((0.42 / idx) * val for idx, val in enumerate(ordered[1:], start=1))
        return primary, co_bonus

    for cand in candidates.values():
        primary, co_bonus = fuse_recall(cand["contributions"])
        cand["_recall_primary"] = primary
        cand["_co_bonus"] = co_bonus
        cand["_pre_score"] = primary + co_bonus

    # Enrich top candidates across both primary recall and category/wildcard channels so negative tags apply cleanly.
    meta_cap = min(len(candidates), max(limit * 3, _MAX_METADATA_ENRICH))
    ordered_pre = sorted(candidates.values(), key=lambda c: -c["_pre_score"])
    top_for_meta = ordered_pre[:meta_cap]
    enriched_ids = {c["id"] for c in top_for_meta}
    extra_cat = [c for c in ordered_pre if c["id"] not in enriched_ids and "category" in c["sources"]][:6]
    top_for_meta.extend(extra_cat)
    enriched_ids.update(c["id"] for c in extra_cat)
    cand_meta = core.MUSIC_METADATA.get_many(core._CORE_REF, [c["id"] for c in top_for_meta]) if top_for_meta else {}

    # 11. Full Spotify-inspired calibrated multi-factor scoring.
    impressions = memory["impressions"]
    pool_impressions = memory.get("pool_impressions") or {}
    bandit = memory["bandit"]
    explicit_seed_styles = [
        st for sid in explicit_seeds for st in (profile_meta.get(sid, {}).get("styles") or ())
    ]
    explicit_seed_style_set = {s.casefold() for s in explicit_seed_styles if s}
    explicit_seed_fam_set = {_style_family(s) for s in explicit_seed_style_set if _style_family(s)}
    explicit_seed_artists = {
        a.casefold()
        for sid in explicit_seeds
        for a in core._song_artist_names(profile_song_objs.get(sid) or seed_records.get(sid) or {})
        if a
    }

    def _score_candidate(cand):
        meta = cand_meta.get(cand["id"], {})
        styles = meta.get("styles", [])
        tags = meta.get("tags", [])
        moods_found = [t for t in tags if t in _MOOD_TAGS]
        cand["metadata"] = {
            k: v for k, v in (
                ("styles", styles),
                ("moods", moods_found),
                ("tags", tags[:6]),
                ("language", meta.get("language")),
                ("bpm", meta.get("bpm")),
                ("decade", _song_decade(cand.get("year"))),
            ) if v
        }
        cand["primary_style"] = styles[0].casefold() if styles else ""

        recall_primary = cand["_recall_primary"]
        co_bonus = cand["_co_bonus"]
        profile_score, profile_hits = _candidate_profile_score(cand, meta, profile, steering, novelty)
        learned_score, learned_notes, pref_evidence = _candidate_learned_score(cand, meta, bandit, profile=profile)
        fatigue = _fatigue_penalty(
            impressions.get(cand["id"]), now, pool_impression=pool_impressions.get(cand["id"]),
        )
        cand["_preference_evidence"] = pref_evidence
        score_notes = []
        if fatigue > 0.0:
            score_notes.append(f"fatigue_penalized:{round(-fatigue, 3)}")
        if cand.get("_context_conflict"):
            score_notes.append("mood_conflict_demoted")
        if learned_score <= -0.15:
            score_notes.append(f"negative_preference_demoted:{round(learned_score, 3)}")
        cand["_score_filter_notes"] = score_notes
        cand["_score_profile_hits"] = profile_hits
        cand["_score_learned_notes"] = learned_notes

        # Stamp co-occurrence count onto each retrieval_evidence entry.
        co_hits = max(0, len(cand["retrieval_evidence"]) - 1)
        for rev in cand["retrieval_evidence"]:
            rev["co_occurrence_count"] = co_hits

        # Short-term artist momentum bonus when familiarity is valued.
        artist_aff = max((taste["artist_affinity"].get(a.casefold(), 0.0) for a in cand["artist_list"]), default=0.0)
        familiarity_bonus = artist_aff * (0.45 * (1.0 - novelty))
        novelty_score = round((0.0 if cand.get("familiar_artist") else 0.7) + (0.3 if "category" in cand["sources"] else 0.0), 3)

        # In explicit-seed runs, detect and demote purely background-feed tracks (daily/radar/fm) that have
        # no artist or style connection to the requested seeds so global hits don't leak across distinct seed contexts.
        seed_unrelated = False
        if seed_focused and genre is None:
            cand_src_set = set(cand["sources"])
            if cand_src_set and cand_src_set.issubset({"daily", "private_radar", "personal_fm"}):
                cand_style_low = {s.casefold() for s in styles if s}
                cand_fam_low = {_style_family(s) for s in cand_style_low if _style_family(s)}
                cand_art_low = {a.casefold() for a in cand["artist_list"] if a}
                has_seed_tie = bool(
                    (cand_art_low and explicit_seed_artists and cand_art_low.intersection(explicit_seed_artists))
                    or (cand_style_low and explicit_seed_style_set and cand_style_low.intersection(explicit_seed_style_set))
                    or (cand_fam_low and explicit_seed_fam_set and cand_fam_low.intersection(explicit_seed_fam_set))
                )
                if not has_seed_tie:
                    seed_unrelated = True
        cand["_seed_unrelated"] = seed_unrelated
        seed_context_penalty = 0.55 if seed_unrelated else 0.0
        if seed_unrelated:
            score_notes.append("seed_context_mismatch_demoted")

        intrinsic = recall_primary + co_bonus + profile_score + learned_score + familiarity_bonus - seed_context_penalty
        total = intrinsic - fatigue
        cand["_intrinsic_score"] = intrinsic
        cand["_novelty_score"] = novelty_score
        cand["score"] = round(total, 4)
        cand["quality_score"] = round(1.0 / (1.0 + math.exp(-(intrinsic - 2.0) / 1.15)), 3)
        has_meta = bool(meta)
        if (len(cand["sources"]) >= 2 or cand.get("familiar_artist") or (profile_score + learned_score) >= 0.65) and has_meta:
            cand["confidence"] = "high"
        elif has_meta or recall_primary >= 2.1:
            cand["confidence"] = "medium"
        else:
            cand["confidence"] = "low"
        cand["score_breakdown"] = {
            "recall": round(recall_primary, 3),
            "co_occurrence": round(co_bonus, 3),
            "profile_match": round(profile_score, 3),
            "learned_affinity": round(learned_score, 3),
            "familiarity": round(familiarity_bonus, 3),
            "fatigue_penalty": round(-fatigue, 3),
        }
        if cand.get("language_recall"):
            cand["tier"] = "adjacent" if not cand.get("familiar_artist") else "verified"
        else:
            cand["tier"] = _classify_tier(
                cand, known_exact_styles, known_style_families, genre, bandit,
                seed_focused=seed_focused, seed_styles=explicit_seed_styles,
            )

    scored = list(candidates.values())
    for cand in scored:
        _score_candidate(cand)

    # Bounded 2nd-pass metadata enrichment: prevent unenriched candidates outside the top pre-score cap
    # from bypassing disliked styles/moods/tags or steering constraints when they rise into the top ranks.
    top_window = max(limit + candidate_pool_size, limit * 2)
    top_scored = sorted(scored, key=lambda c: -c["score"])[:top_window]
    second_pass = [c for c in top_scored if c["id"] not in enriched_ids][:16]
    if second_pass:
        extra_ids = [c["id"] for c in second_pass]
        cand_meta.update(core.MUSIC_METADATA.get_many(core._CORE_REF, extra_ids))
        enriched_ids.update(extra_ids)
        for cand in second_pass:
            _score_candidate(cand)

    for cand in scored:
        cand["_filter_rerank_notes"].extend(cand.pop("_score_filter_notes", ()))
        if cand["_co_bonus"] > 0.05 and len(cand["contributions"]) > 1:
            cand["reasons"].append(f"同时命中 {len(cand['contributions'])} 条召回信号（多路共现加权）。")
        for hit in cand.pop("_score_profile_hits", ())[:2]:
            if hit not in cand["reasons"]:
                cand["reasons"].append(hit + "。")
        for note in cand.pop("_score_learned_notes", ())[:2]:
            if note not in cand["reasons"]:
                cand["reasons"].append(note + "。")

    # 12. Quality-gated MMR reranking + proportional language/instrumental balance + balanced candidate_pool.
    profile_lang_shares = Counter()
    for raw_l, share in (profile.get("weighted_languages") or {}).items():
        nl = _norm_language(raw_l)
        if nl:
            profile_lang_shares[nl] += float(share)
    selected, balanced_pool, portfolio_mix, quality_filtered = _mmr_rerank(
        scored, limit=limit, mode=mode, genre=genre,
        focus_artist_keys=focus_artist_keys, day_bucket=day_bucket,
        wildcard_slots=wildcard_slots, novelty=novelty,
        pool_size=candidate_pool_size,
        profile_lang_shares=dict(profile_lang_shares),
        wants_instrumental=wants_instrumental,
        seed_focused=seed_focused,
        context_key=seed_context_key,
    )

    # 12b. Assemble unified song identities, provenance features, listening evidence, exposure history & relations.
    all_output_cands = list(selected) + list(balanced_pool)
    all_output_ids = [c["id"] for c in all_output_cands]
    stored_entities = {}
    exposure_map = {}
    if all_output_ids and os.path.isfile(core.MUSIC_STATE.path):
        try:
            stored_entities = core.MUSIC_STATE.get_song_entities(all_output_ids)
            if include_exposure_history and verified_owner is not None:
                exposure_map = core.MUSIC_STATE.get_song_exposure_summary(verified_owner, all_output_ids)
        except (OSError, sqlite3.Error):
            stored_entities = {}
            exposure_map = {}

    search_coverage = {
        "netease_weekly": bool(history_sources["weekly"]),
        "netease_all_time": bool(history_sources["all_time"]),
        "liked_songs": bool(history_sources["liked"]),
        "recent_plays": bool(history_sources["recent"]),
        "owned_playlists": bool(owned_ok),
        "local_host_history": bool(verified_owner is not None and os.path.isfile(core.MUSIC_STATE.path)),
        "external_players_visible": False,
    }
    entity_identities = {}
    canon_ids_present = set()
    for cand in all_output_cands:
        sid = cand["id"]
        raw_song = cand.get("raw_song") or {"id": sid, "name": cand["name"]}
        ident = build_song_identity(core, raw_song, song_id=sid, stored_entity=stored_entities.get(sid))
        entity_identities[sid] = ident
        canon_ids_present.add(ident["canonical_id"])
        cand["canonical_id"] = ident["canonical_id"]
        cand["music_features"] = extract_music_features(cand_meta.get(sid, {}), raw_song, now=now)
        cand["listening_evidence"] = evaluate_listening_evidence(
            core, raw_song, history_index=history_index, has_history=has_history,
            search_coverage=search_coverage,
        )
        cand["_impression_id"] = f"imp_{uuid.uuid4().hex[:12]}"

    versions_by_canon = {}
    if canon_ids_present and os.path.isfile(core.MUSIC_STATE.path):
        try:
            versions_by_canon = core.MUSIC_STATE.get_entity_versions(canon_ids_present)
        except (OSError, sqlite3.Error):
            versions_by_canon = {}
    for sid, ident in entity_identities.items():
        alt_versions = [v for v in versions_by_canon.get(ident["canonical_id"], []) if v["song_id"] != sid]
        ident["versions"] = alt_versions

    relations_by_id, rel_summary = ({}, {})
    if include_relations and selected:
        rel_scope = all_output_cands if evidence_level == "verbose" else selected
        relations_by_id, rel_summary = compute_candidate_relations(
            rel_scope, top_k=3, full_matrix=(evidence_level == "verbose"),
        )

    session_context = None
    computed_sessions = []
    if include_session_context and (recent_records or local_ids):
        raw_sess_events = _build_session_events(core, verified_owner, recent_records, limit=80)
        sess_meta = dict(profile_meta)
        missing_sess_meta = [
            ev["song_id"] for ev in raw_sess_events[:25]
            if ev["song_id"] not in sess_meta
        ]
        if missing_sess_meta:
            sess_meta.update(core.MUSIC_METADATA.get_many(core._CORE_REF, list(dict.fromkeys(missing_sess_meta))[:15]))
        computed_sessions = analyze_listening_sessions(raw_sess_events, sess_meta, owner=verified_owner)
        if computed_sessions:
            latest = computed_sessions[0]
            session_context = {
                "latest_session": {
                    k: v for k, v in latest.items()
                    if (evidence_level == "verbose" or k != "events")
                },
                "recent_session_count": len(computed_sessions),
                "data_source_note": (
                    "Local host playback rows provide measured actual_play_duration; "
                    "NetEase recent_plays snapshots report play timestamps only (actual_play_duration is null)."
                ),
            }

    def _build_evidence_payload(raw, *, full=True):
        sid = raw["id"]
        ident = entity_identities[sid]
        listen_ev = raw["listening_evidence"]
        feats = raw["music_features"]
        ranking_ev = {
            "retrieval_score": round(raw["_recall_primary"], 3),
            "co_occurrence_score": round(raw["_co_bonus"], 3),
            "personalization_score": round(
                raw["score_breakdown"]["profile_match"] + raw["score_breakdown"]["learned_affinity"], 3
            ),
            "novelty_score": raw.get("_novelty_score", 0.0),
            "fatigue_penalty": raw["score_breakdown"]["fatigue_penalty"],
            "final_score": raw["score"],
            "quality_score": raw.get("quality_score"),
            "confidence": raw.get("confidence", "medium"),
            "tier": raw.get("tier", "adjacent"),
            "rank_before_mmr": raw.get("_rank_before_mmr"),
            "rank_after_mmr": raw.get("_rank_after_mmr"),
            "reranked_by_mmr": bool(raw.get("_reranked_by_mmr")),
        }
        if not full:
            feat_brief = {
                k: v["value"] for k, v in feats.items()
                if isinstance(v, dict) and v.get("value") is not None and k in ("tempo", "genre", "mood", "language")
            }
            return {
                "canonical_id": ident["canonical_id"],
                "version_tag": ident["version_tag"],
                "retrieval_channels": [
                    {
                        k: v for k, v in (
                            ("channel", r["channel"]),
                            ("rank", r["rank"]),
                            ("source_song_id", r["source_song_id"]),
                            ("source_playlist_id", r["source_playlist_id"]),
                            ("relation", r["relation"]),
                        ) if v is not None
                    }
                    for r in raw["retrieval_evidence"]
                ],
                "listening_match_status": listen_ev["match_status"],
                "negative_match_confidence": listen_ev.get("negative_match_confidence"),
                "features_summary": feat_brief,
                "rank_before_mmr": ranking_ev["rank_before_mmr"],
                "rank_after_mmr": ranking_ev["rank_after_mmr"],
            }
        ev_obj = {
            "song": ident,
            "retrieval_evidence": raw["retrieval_evidence"],
            "listening_evidence": listen_ev,
            "music_features": feats,
            "preference_evidence": raw.get("_preference_evidence", {}),
            "ranking": ranking_ev,
            "inclusion_reason": (
                f"Entered final list at rank {raw.get('_rank_after_mmr')} ({raw.get('tier', 'adjacent')})"
                if raw in selected
                else f"Entered candidate_pool at rank {raw.get('_rank_after_mmr')} ({raw.get('tier', 'adjacent')})"
            ),
            "filter_rerank_notes": list(raw.get("_filter_rerank_notes") or ()),
        }
        if include_exposure_history:
            exp_hist = exposure_map.get(sid)
            if exp_hist:
                ev_obj["exposure_history"] = exp_hist
            else:
                ev_obj["exposure_history"] = {
                    "previously_shown": False,
                    "shown_count": 0,
                    "feedback_count": 0,
                }
        return ev_obj

    def format_entry(raw, *, full_evidence=True, include_evidence=True, compact_mode=False):
        item = {
            "id": raw["id"],
            "impression_id": raw["_impression_id"],
            "name": raw["name"],
            "artists": raw["artists"],
            "album": raw["album"],
            "tier": raw.get("tier", "adjacent"),
            "sources": list(raw["sources"]),
            "score": raw["score"],
            "quality_score": raw.get("quality_score"),
            "confidence": raw.get("confidence", "medium"),
        }
        if not compact_mode:
            item["score_breakdown"] = raw["score_breakdown"]
        if raw.get("discovery_category") and raw.get("tier") == "wildcard":
            item["discovery_category"] = raw["discovery_category"]
        if raw.get("year"):
            item["year"] = raw["year"]
        if raw.get("metadata") and not compact_mode:
            item["metadata"] = raw["metadata"]
        reasons = list(raw["reasons"])
        listen_ev = raw["listening_evidence"]
        if raw["id"] in known_ids or listen_ev["match_status"] in ("exact_id", "isrc_match", "canonical_match", "title_artist_match"):
            item.update(history_status="matched", heard_before=True)
            reasons.append("已在播放或红心记录中找到，本次按 include_heard 保留。")
        elif listen_ev["match_status"] in ("version_match", "probable_match"):
            item.update(history_status="matched_variant", heard_before=True)
            reasons.append(f"命中历史歌曲的不同版本/近似记录（{listen_ev['match_status']}）。")
        elif has_history:
            item.update(history_status="not_found", heard_before=False)
            reasons.append("在已查询的播放或红心记录中未找到。")
        else:
            item.update(history_status="unavailable", heard_before=None)
            reasons.append("播放和红心记录当前不可用。")
        if not compact_mode:
            item["reason"] = " ".join(reasons)
        if include_evidence:
            item["evidence"] = _build_evidence_payload(raw, full=full_evidence)
        else:
            item["canonical_id"] = entity_identities[raw["id"]]["canonical_id"]
            item["listening_match_status"] = listen_ev["match_status"]
        if include_relations and raw["id"] in relations_by_id:
            item["relations"] = relations_by_id[raw["id"]]
        return item

    is_compact = (evidence_level == "compact")
    rec_full = (evidence_level in ("standard", "verbose"))
    pool_full = (evidence_level == "verbose")
    recommendations = [
        format_entry(item, full_evidence=rec_full, include_evidence=True, compact_mode=is_compact)
        for item in selected
    ]
    candidate_pool = (
        [format_entry(item, full_evidence=pool_full, include_evidence=pool_full, compact_mode=is_compact) for item in balanced_pool]
        if candidate_pool_size else []
    )

    mem_top = 3 if is_compact else (5 if evidence_level == "standard" else 8)
    learned_summary = _summarize_memory(memory, top=mem_top)
    learned_summary["implicit_updates"] = implicit_updates
    if is_compact:
        learned_summary.pop("recent_notes", None)
        learned_summary.pop("recent_batches", None)
        learned_summary.pop("blocked_songs", None)
        learned_summary.pop("disliked_songs", None)
        learned_summary.pop("agent_contributions", None)
        if isinstance(learned_summary.get("quality_metrics"), dict):
            learned_summary["quality_metrics"].pop("offline_eval", None)
    elif evidence_level == "standard":
        learned_summary.pop("disliked_songs", None)
        if isinstance(learned_summary.get("recent_notes"), list):
            learned_summary["recent_notes"] = learned_summary["recent_notes"][:3]

    # Build concise LLM decision_context brief (Section 9).
    channel_hits = Counter(src for item in selected for src in item["sources"])
    channel_reliability = {}
    for src in RECALL_SOURCES:
        cw = learned_summary["channel_weights"].get(src)
        hits = channel_hits.get(src, 0)
        if cw or hits:
            channel_reliability[src] = {
                "affinity": cw["affinity"] if cw else 0.0,
                "evidence": cw["evidence"] if cw else 0.0,
                "hits_in_batch": hits,
            }
    repeated_in_batch = [
        {"song_id": item["id"], "shown_count": exposure_map[item["id"]]["shown_count"]}
        for item in selected
        if item["id"] in exposure_map and exposure_map[item["id"]].get("previously_shown")
    ]
    version_matches_in_batch = [
        {"song_id": item["id"], "match_status": item["listening_evidence"]["match_status"],
         "matched_song_id": item["listening_evidence"]["matched_song_id"]}
        for item in selected
        if item["listening_evidence"]["match_status"] in ("version_match", "probable_match")
    ]
    active_constraints = {
        k: v for k, v in (
            ("genre", genre),
            ("moods", moods),
            ("styles", req_styles),
            ("languages", languages),
            ("decades", decades),
            ("tempo", tempo),
            ("tempo_range", tempo_range),
            ("focus_artists", focus_artists),
            ("avoid_artists", avoid_artists),
            ("seed_song_ids", explicit_seeds),
            ("exclude_song_ids", list(explicit_exclude_ids)),
            ("exclude_recent_exposures", exclude_recent_exposures or None),
        ) if v
    }
    decision_context = {
        "recent_liked_features": {
            "styles": [x["name"] for x in learned_summary["liked_styles"][:5]],
            "moods": [x["name"] for x in learned_summary["liked_moods"][:4]],
            "tags": [x["name"] for x in learned_summary["liked_tags"][:5]],
            "artists": [x["name"] for x in learned_summary["liked_artists"][:5]],
        },
        "recent_disliked_features": {
            "styles": [x["name"] for x in learned_summary["disliked_styles"][:5]],
            "moods": [x["name"] for x in learned_summary["disliked_moods"][:4]],
            "tags": [x["name"] for x in learned_summary["disliked_tags"][:5]],
            "artists": [x["name"] for x in learned_summary["disliked_artists"][:5]],
        },
        "current_session": (
            {
                "session_id": session_context["latest_session"]["session_id"],
                "track_count": session_context["latest_session"]["track_count"],
                "dominant_styles": session_context["latest_session"]["dominant_styles"],
                "style_transition": session_context["latest_session"]["style_transition"],
                "context_label": session_context["latest_session"]["context_label"],
                "context_confidence": session_context["latest_session"]["context_confidence"],
            }
            if session_context else None
        ),
        "channel_reliability": channel_reliability,
        "heard_and_exposure_alerts": {
            "filtered_already_heard": len(filtered_heard_ids),
            "filtered_heard_variants": len(filtered_heard_variants),
            "filtered_non_music": len(filtered_non_music),
            "filtered_recent_exposures": len(filtered_recent_exposures),
            "repeated_exposures_in_batch": repeated_in_batch,
            "version_matches_in_batch": version_matches_in_batch,
        },
        "diversity_targets": {
            "mode": mode,
            "novelty": round(novelty, 3),
            "target_wildcard_slots": wildcard_slots,
            "actual_portfolio_mix": portfolio_mix,
            "intra_list_diversity": rel_summary.get("intra_list_diversity"),
        },
        "shared_memory_sync": {
            "calling_agent": source_agent,
            **(memory.get("memory_sync") or {
                "last_feedback_id": None,
                "last_feedback_at": None,
                "last_batch_at": None,
                "last_active_agent": None,
                "total_feedback_events": int(memory.get("feedback_stats", {}).get("total", 0)),
            }),
            "contributing_agents": sorted(
                k for k in (memory.get("agent_contributions") or {}) if k != "unattributed"
            ),
            **(
                {}
                if is_compact
                else {
                    "recent_other_agent_notes": [
                        {
                            k: n[k] for k in ("feedback_id", "source_agent", "action", "rating",
                                              "song_id", "title", "artist", "reason_tags", "note", "created_at")
                            if k in n
                        }
                        for n in (memory.get("recent_notes") or ())
                        if n.get("source_agent") and n.get("source_agent") != source_agent
                    ][:5],
                    "pending_unrated_batches": [
                        b for b in (memory.get("recent_batches") or ())
                        if int(b.get("unrated_count") or 0) > 0
                    ][:3],
                }
            ),
        },
        "active_constraints": active_constraints,
    }

    # 13. Record primary exposures, batch ledger, exposure events, entities & cooldowns ONLY when write-allowed and track_impressions=True.
    impressions_recorded = 0
    if (
        track_impressions
        and allow_feedback_write
        and verified_owner is not None
        and not core.READ_ONLY
        and not _creds_changed()
    ):
        def _pack_imp(item):
            return {
                "id": item["id"],
                "sources": item["sources"],
                "artist_list": item["artist_list"],
                "styles": item["metadata"].get("styles", []),
                "moods": item["metadata"].get("moods", []),
                "language": item["metadata"].get("language"),
                "decade": item["metadata"].get("decade"),
            }
        def _pack_ledger_ev(item, rank_pos, stage):
            return {
                "impression_id": item["_impression_id"],
                "song_id": item["id"],
                "canonical_id": item.get("canonical_id"),
                "stage": stage,
                "rank_pos": rank_pos,
                "tier": item.get("tier"),
                "final_score": item["score"],
                "retrieval_evidence": item["retrieval_evidence"],
                "evidence_summary": {
                    "sources": item["sources"],
                    "listening_match_status": item["listening_evidence"]["match_status"],
                    "quality_score": item.get("quality_score"),
                    "confidence": item.get("confidence"),
                    "filter_rerank_notes": item.get("_filter_rerank_notes", []),
                },
            }
        try:
            primary_imp_items = [
                _pack_imp(item) for item in selected
                if not (include_heard and item["id"] in known_ids and item["id"] not in impressions)
            ]
            if primary_imp_items:
                core.MUSIC_STATE.record_impressions(
                    verified_owner, primary_imp_items, now=now, exposure_kind="primary",
                )
                impressions_recorded = len(primary_imp_items)
            pool_imp_items = [
                _pack_imp(item) for item in balanced_pool
                if not (include_heard and item["id"] in known_ids and item["id"] not in pool_impressions)
            ]
            if pool_imp_items:
                core.MUSIC_STATE.record_impressions(
                    verified_owner, pool_imp_items, now=now, exposure_kind="pool",
                )
            if computed_sessions and hasattr(core.MUSIC_STATE, "save_listening_sessions"):
                core.MUSIC_STATE.save_listening_sessions(verified_owner, computed_sessions[:10], now=now)
            if selected or balanced_pool:
                core.MUSIC_STATE.record_recommendation_batch(
                    verified_owner,
                    request_id=request_id,
                    batch_id=recommendation_batch_id,
                    algorithm_version=ALGORITHM_VERSION,
                    mode=mode,
                    constraints=active_constraints,
                    strategy_variant=strategy_variant,
                    track_impressions=True,
                    selected_events=[_pack_ledger_ev(it, idx, "delivered") for idx, it in enumerate(selected, start=1)],
                    pool_events=[_pack_ledger_ev(it, idx, "candidate") for idx, it in enumerate(balanced_pool, start=len(selected) + 1)],
                    decision_context=decision_context,
                    source_agent=source_agent,
                    now=now,
                )
                entity_rows = [
                    {
                        **entity_identities[c["id"]],
                        "features": c["music_features"],
                        "metadata_provenance": {
                            "source": "netease_catalog_and_wiki",
                            "updated_at": round(now, 3),
                        },
                    }
                    for c in all_output_cands
                ]
                core.MUSIC_STATE.upsert_song_entities(entity_rows, now=now)
            if genre is None and not implicit_mood_category and explored_categories_used:
                core.MUSIC_STATE.record_category_exploration(verified_owner, explored_categories_used, now=now)
        except (OSError, sqlite3.Error):
            pass

    filtered_obj = {
        "already_heard": len(filtered_heard_ids),
        "already_heard_variants": len(filtered_heard_variants),
        "duplicate_or_instrumental_versions": len(filtered_duplicate_versions),
        "non_music_audio": len(filtered_non_music),
        "recent_exposures": len(filtered_recent_exposures),
        "already_in_target": len(filtered_excluded),
        "blocked": len(filtered_blocked),
        "explicitly_disliked": len(filtered_disliked),
        "avoided_artist": len(filtered_avoided),
        "below_quality_floor": quality_filtered,
    }
    if not is_compact:
        filtered_obj["already_heard_ids"] = sorted(filtered_heard_ids)

    out = {
        "algorithm": ALGORITHM_VERSION,
        "server_version": core.VERSION,
        "request_id": request_id,
        "recommendation_batch_id": recommendation_batch_id,
        "evidence_level": evidence_level,
        "strategy_variant": strategy_variant,
        "recommendations": recommendations,
        "song_ids": [item["id"] for item in recommendations],
        "candidate_pool": candidate_pool,
        "portfolio_mix": portfolio_mix,
        "decision_context": decision_context,
        "track_impressions": track_impressions,
        "impressions_recorded": impressions_recorded,
        "top_artists": top_artists,
        "seeds": seed_songs,
        "history_sources": history_sources,
        "owned_library": {"checked": owned_ok, "known_songs": len(owned_ids)},
        "host_history": {"known_songs": len(local_ids), "query_limit_reached": local_limited},
        "include_heard": include_heard,
        "learned_preferences": learned_summary,
        "mode": mode,
        "novelty": round(novelty, 3),
        "discovery_category": exploration_genre,
        "discovery_categories": explored_categories_used,
        "filtered": filtered_obj,
    }
    if not is_compact:
        out["profile"] = profile
        out["taste_snapshot"] = taste["taste_snapshot"]
        out["co_reasoning_guide"] = (
            "Workflow: use compact for 20-30 candidate triage, standard for 10-15 full evidence, or query "
            "get_candidate_evidence/get_candidate_relations by song_ids/request_id/recommendation_batch_id. "
            "Set track_impressions=false during dry-runs; record delivered picks and user ratings via "
            "record_recommendation_feedback."
        )
    if include_relations and rel_summary:
        out["candidate_relations_summary"] = rel_summary
        if evidence_level == "verbose":
            out["full_candidate_relations"] = relations_by_id
    if session_context is not None:
        out["session_context"] = session_context
    if negative_profile is not None and not is_compact:
        out["negative_profile"] = negative_profile
    if feedback_applied is not None:
        out["feedback_applied"] = feedback_applied
    if warnings:
        out["warnings"] = warnings
    if not recommendations:
        out["note"] = "No candidates remain after filtering." if (filtered_heard_ids or filtered_blocked or filtered_avoided or filtered_recent_exposures or quality_filtered) else "No candidates were returned."
    return out


def _normalize_feedback_entry(core, raw):
    if not isinstance(raw, dict):
        return None, {"error": "Each feedback item must be an object"}

    raw_rating = raw.get("rating")
    if raw_rating is None and raw.get("score") is not None:
        raw_rating = raw.get("score")
    rating = None
    if raw_rating is not None:
        if isinstance(raw_rating, bool) or not isinstance(raw_rating, int) or not 1 <= raw_rating <= 5:
            return None, {"error": "rating must be an integer from 1 to 5"}
        rating = raw_rating

    raw_action = raw.get("action") or raw.get("tier")
    if raw_action is None and rating is not None:
        action = RATING_TO_ACTION[rating]
    elif isinstance(raw_action, str):
        key = raw_action.strip().casefold()
        action = TIER_ALIASES.get(key, key)
    else:
        action = None

    if action not in FEEDBACK_WEIGHTS:
        return None, {"error": f"action must be one of: {', '.join(sorted(FEEDBACK_WEIGHTS))} (or supply rating 1-5)"}

    raw_song_id = raw.get("song_id")
    song_id = None
    if raw_song_id not in (None, ""):
        song_id = core._positive_int(raw_song_id)
        if song_id is None:
            return None, {"error": "song_id must be a positive integer"}

    artists = []
    explicit_dims = set()
    if raw.get("artist") is not None:
        raw_artist = raw.get("artist")
        if not isinstance(raw_artist, str) or not raw_artist.strip() or len(raw_artist.strip()) > 100:
            return None, {"error": "artist must be a non-empty string of up to 100 characters"}
        artists.append(raw_artist.strip())
        explicit_dims.add("artist")
    extra_artists, err = _parse_str_list(raw.get("artists"), name="artists", max_items=5, max_len=100)
    if err:
        return None, err
    if extra_artists:
        artists.extend(extra_artists)
        explicit_dims.add("artist")

    styles, err = _parse_str_list(raw.get("styles"), name="styles", max_items=5, max_len=40)
    if err:
        return None, err
    if styles:
        explicit_dims.add("style")

    moods, err = _parse_str_list(raw.get("moods"), name="moods", max_items=5, max_len=24)
    if err:
        return None, err
    if moods:
        explicit_dims.add("mood")

    raw_tags = raw.get("reason_tags") if raw.get("reason_tags") is not None else raw.get("tags")
    reason_tags, err = _parse_str_list(raw_tags, name="reason_tags", max_items=8, max_len=32)
    if err:
        return None, err
    if reason_tags:
        explicit_dims.add("tag")

    raw_sources = raw.get("sources")
    if raw_sources is None and raw.get("source") is not None:
        raw_sources = [raw["source"]] if isinstance(raw["source"], str) else raw["source"]
    sources, err = _parse_str_list(raw_sources, name="sources", max_items=5, max_len=32)
    if err:
        return None, err
    invalid_sources = [s for s in sources if s not in RECALL_SOURCES]
    if invalid_sources:
        return None, {"error": f"sources must be chosen from: {', '.join(RECALL_SOURCES)}"}

    language = raw.get("language")
    if language is not None:
        if not isinstance(language, str) or not language.strip() or len(language.strip()) > 40:
            return None, {"error": "language must be a non-empty string of up to 40 characters"}
        language = language.strip()
        explicit_dims.add("language")

    decade = raw.get("decade")
    if decade is not None:
        if not isinstance(decade, str) or not _DECADE_RE.fullmatch(decade.strip()):
            return None, {"error": "decade must look like 1990s or 2020s"}
        decade = decade.strip()
        explicit_dims.add("decade")

    scope = raw.get("scope")
    if scope is not None and (not isinstance(scope, str) or scope not in ("song", "vibe", "full")):
        return None, {"error": "scope must be song, vibe or full"}

    note = raw.get("note")
    if note is None and raw.get("reason") is not None:
        note = raw.get("reason")
    if note is not None and (not isinstance(note, str) or len(note.strip()) > 300):
        return None, {"error": "note must be a string of up to 300 characters"}

    idempotency_key = raw.get("idempotency_key")
    if idempotency_key is not None and (not isinstance(idempotency_key, str) or len(idempotency_key.strip()) > 120):
        return None, {"error": "idempotency_key must be a string of up to 120 characters"}
    idempotency_key = idempotency_key.strip() if isinstance(idempotency_key, str) and idempotency_key.strip() else None

    request_id = raw.get("request_id")
    if request_id is not None and (not isinstance(request_id, str) or len(request_id.strip()) > 80):
        return None, {"error": "request_id must be a string of up to 80 characters"}
    request_id = request_id.strip() if isinstance(request_id, str) and request_id.strip() else None

    impression_id = raw.get("impression_id")
    if impression_id is not None and (not isinstance(impression_id, str) or len(impression_id.strip()) > 80):
        return None, {"error": "impression_id must be a string of up to 80 characters"}
    impression_id = impression_id.strip() if isinstance(impression_id, str) and impression_id.strip() else None

    source_agent = raw.get("source_agent")
    if source_agent is not None and (not isinstance(source_agent, str) or len(source_agent.strip()) > 60):
        return None, {"error": "source_agent must be a string of up to 60 characters"}
    source_agent = normalize_agent_name(source_agent) if isinstance(source_agent, str) and source_agent.strip() else None

    source_channel = raw.get("source_channel")
    if source_channel is not None and (not isinstance(source_channel, str) or len(source_channel.strip()) > 40):
        return None, {"error": "source_channel must be a string of up to 40 characters"}
    source_channel = source_channel.strip() if isinstance(source_channel, str) and source_channel.strip() else None

    event_origin = raw.get("event_origin")
    if event_origin is not None:
        if not isinstance(event_origin, str) or event_origin.strip() not in EVENT_ORIGINS:
            return None, {"error": f"event_origin must be one of: {', '.join(sorted(EVENT_ORIGINS))}"}
        event_origin = event_origin.strip()

    if action in ("block_song", "delivered", "impression", "audition") and song_id is None:
        return None, {"error": f"{action} requires song_id"}
    if action == "block_artist" and not artists and song_id is None:
        return None, {"error": "block_artist requires artist, artists, or song_id"}
    if not any((song_id, artists, styles, moods, reason_tags, language, decade, sources, (note and note.strip()))):
        return None, {"error": "Provide at least one target (song_id, artist, styles, moods, reason_tags, language, decade, sources, or note)."}

    return {
        "action": action,
        "rating": rating,
        "song_id": song_id,
        "artists": artists,
        "styles": styles,
        "moods": moods,
        "reason_tags": reason_tags,
        "sources": sources,
        "language": language,
        "decade": decade,
        "scope": scope,
        "explicit_dims": explicit_dims,
        "note": note,
        "idempotency_key": idempotency_key,
        "request_id": request_id,
        "impression_id": impression_id,
        "source_agent": source_agent,
        "source_channel": source_channel,
        "event_origin": event_origin,
    }, None


def record_recommendation_feedback(core, params):
    """Record single/batch structured feedback, exposure transitions, or historical corrections."""
    if not isinstance(params, dict):
        return {"error": "params must be an object"}

    owner = core._verified_playback_uid()
    if owner is None:
        return {"error": "An active verified NetEase account is required to store taste feedback."}

    # Historical correction / deletion path (rebuilds bandit deterministically).
    if params.get("correct_feedback_id") is not None:
        fb_id = core._positive_int(params.get("correct_feedback_id"))
        if fb_id is None:
            return {"error": "correct_feedback_id must be a positive integer"}
        delete_flag = params.get("delete", False)
        if type(delete_flag) is not bool:
            return {"error": "delete must be a boolean"}
        new_action = None
        new_rating = None
        if not delete_flag:
            if params.get("rating") is not None:
                r = params.get("rating")
                if isinstance(r, bool) or not isinstance(r, int) or not 1 <= r <= 5:
                    return {"error": "rating must be an integer from 1 to 5"}
                new_rating = r
            raw_act = params.get("action") or params.get("tier")
            if raw_act is not None:
                if not isinstance(raw_act, str):
                    return {"error": "action must be a string"}
                key = raw_act.strip().casefold()
                new_action = TIER_ALIASES.get(key, key)
                if new_action not in FEEDBACK_WEIGHTS:
                    return {"error": f"action must be one of: {', '.join(sorted(FEEDBACK_WEIGHTS))}"}
            elif new_rating is not None:
                new_action = RATING_TO_ACTION[new_rating]
            new_scope = params.get("scope")
            if new_scope is not None and (not isinstance(new_scope, str) or new_scope not in ("song", "vibe", "full")):
                return {"error": "scope must be song, vibe or full"}
            new_tags = None
            if params.get("reason_tags") is not None:
                new_tags, err = _parse_str_list(params.get("reason_tags"), name="reason_tags", max_items=8, max_len=32)
                if err:
                    return err
            new_note = params.get("note")
            if new_note is not None and (not isinstance(new_note, str) or len(new_note.strip()) > 300):
                return {"error": "note must be a string of up to 300 characters"}
        else:
            new_scope = new_tags = new_note = None
        try:
            return core.MUSIC_STATE.correct_feedback(
                owner, fb_id, action=new_action, rating=new_rating, scope=new_scope,
                reason_tags=new_tags, note=new_note, delete=delete_flag,
            )
        except ValueError as exc:
            return {"error": f"Could not correct feedback: {exc}"}
        except (OSError, sqlite3.Error) as exc:
            return {"error": f"Could not correct feedback ({type(exc).__name__})"}

    raw_batch_id = params.get("batch_id")
    if raw_batch_id is not None and (not isinstance(raw_batch_id, str) or not raw_batch_id.strip() or len(raw_batch_id.strip()) > 80):
        return {"error": "batch_id must be a non-empty string of up to 80 characters"}
    batch_id = raw_batch_id.strip() if isinstance(raw_batch_id, str) and raw_batch_id.strip() else None

    top_request_id = params.get("request_id")
    if top_request_id is not None and (not isinstance(top_request_id, str) or len(top_request_id.strip()) > 80):
        return {"error": "request_id must be a string of up to 80 characters"}
    top_request_id = top_request_id.strip() if isinstance(top_request_id, str) and top_request_id.strip() else None

    top_source_agent = params.get("source_agent")
    if top_source_agent is not None and (not isinstance(top_source_agent, str) or len(top_source_agent.strip()) > 60):
        return {"error": "source_agent must be a string of up to 60 characters"}
    top_source_agent = normalize_agent_name(top_source_agent) if isinstance(top_source_agent, str) and top_source_agent.strip() else None

    is_batch = "items" in params
    if is_batch:
        raw_items = params.get("items")
        if not isinstance(raw_items, list) or not 1 <= len(raw_items) <= 30:
            return {"error": "items must be an array of 1 to 30 feedback objects"}
        parsed_items = []
        for idx, raw in enumerate(raw_items):
            entry, err = _normalize_feedback_entry(core, raw)
            if err:
                return {"error": f"items[{idx}]: {err['error']}"}
            if batch_id and not entry["idempotency_key"]:
                entry["idempotency_key"] = f"{batch_id}:{entry['song_id'] or idx}"
            if top_request_id and not entry["request_id"]:
                entry["request_id"] = top_request_id
            if top_source_agent and not entry["source_agent"]:
                entry["source_agent"] = top_source_agent
            parsed_items.append(entry)
    else:
        entry, err = _normalize_feedback_entry(core, params)
        if err:
            return err
        if batch_id and not entry["idempotency_key"]:
            entry["idempotency_key"] = f"{batch_id}:{entry['song_id'] or 'single'}"
        if top_request_id and not entry["request_id"]:
            entry["request_id"] = top_request_id
        if top_source_agent and not entry["source_agent"]:
            entry["source_agent"] = top_source_agent
        parsed_items = [entry]

    # Batch-fetch catalog details & encyclopedia metadata once for all referenced song IDs.
    song_ids = list(dict.fromkeys(item["song_id"] for item in parsed_items if item["song_id"] is not None))
    details_by_id = {core._positive_int(s["id"]): s for s in core._song_details(song_ids)} if song_ids else {}
    meta_by_id = core.MUSIC_METADATA.get_many(core._CORE_REF, song_ids) if song_ids else {}
    if details_by_id:
        try:
            now_ts = time.time()
            entity_rows = []
            for sid, song_obj in details_by_id.items():
                ident = build_song_identity(core, song_obj, song_id=sid)
                entity_rows.append({
                    **ident,
                    "features": extract_music_features(meta_by_id.get(sid, {}), song_obj, now=now_ts),
                    "metadata_provenance": {"source": "feedback_catalog_lookup", "updated_at": round(now_ts, 3)},
                })
            if entity_rows:
                core.MUSIC_STATE.upsert_song_entities(entity_rows, now=now_ts)
        except (OSError, sqlite3.Error):
            pass

    prepared_calls = []
    for item in parsed_items:
        song_id = item["song_id"]
        artists = list(item["artists"])
        styles = list(item["styles"])
        moods = list(item["moods"])
        language = item["language"]
        decade = item["decade"]
        track_summary = None

        if song_id is not None:
            song = details_by_id.get(song_id)
            if song:
                track_summary = dict(core._song_summary(song), id=song_id)
                if item["action"] != "unblock":
                    for name in core._song_artist_names(song):
                        if name.casefold() not in {a.casefold() for a in artists}:
                            artists.append(name)
                if not decade:
                    decade = _song_decade(track_summary.get("year"))
            meta = meta_by_id.get(song_id, {})
            for style in meta.get("styles", []):
                if style.casefold() not in {s.casefold() for s in styles}:
                    styles.append(style)
            for tag in meta.get("tags", []):
                if tag in _MOOD_TAGS and tag.casefold() not in {m.casefold() for m in moods}:
                    moods.append(tag)
            if not language and meta.get("language"):
                language = meta["language"]

        if item["action"] == "block_artist" and not artists:
            return {"error": "Could not resolve an artist to block."}
        prepared_calls.append((item, song_id, artists, styles, moods, language, decade, track_summary))

    results = []
    dedup_count = 0
    try:
        if len(prepared_calls) > 1 and hasattr(core.MUSIC_STATE, "finalize_feedback_batch_conn"):
            now_batch = time.time()
            any_revised = False
            any_lifecycle = False
            with core.MUSIC_STATE.connect(immediate=True) as batch_conn:
                for item, song_id, artists, styles, moods, language, decade, track_summary in prepared_calls:
                    recorded = core.MUSIC_STATE.record_feedback(
                        owner, item["action"], song_id=song_id, artists=artists, styles=styles, moods=moods,
                        reason_tags=item["reason_tags"], language=language, decade=decade,
                        sources=item["sources"], rating=item["rating"], scope=item["scope"],
                        origin="explicit", explicit_dims=item["explicit_dims"], note=item["note"],
                        idempotency_key=item["idempotency_key"],
                        request_id=item["request_id"],
                        impression_id=item["impression_id"],
                        source_agent=item["source_agent"],
                        source_channel=item["source_channel"],
                        event_origin=item["event_origin"],
                        now=now_batch,
                        _conn=batch_conn,
                        _defer_maintenance=True,
                    )
                    if recorded.get("revised"):
                        any_revised = True
                    if item["action"] in ("delivered", "impression", "audition"):
                        any_lifecycle = True
                    is_dup = bool(recorded.get("deduplicated"))
                    if is_dup:
                        dedup_count += 1
                    rec_out = {"status": ("duplicate_skipped" if is_dup else "recorded"), **recorded}
                    if track_summary:
                        rec_out["track"] = track_summary
                    results.append(rec_out)
                final_total = core.MUSIC_STATE.finalize_feedback_batch_conn(
                    batch_conn, owner, need_rebuild=any_revised, trim_impressions=any_lifecycle, now=now_batch,
                )
                if results:
                    results[-1]["total_feedback_events"] = final_total
        else:
            for item, song_id, artists, styles, moods, language, decade, track_summary in prepared_calls:
                recorded = core.MUSIC_STATE.record_feedback(
                    owner, item["action"], song_id=song_id, artists=artists, styles=styles, moods=moods,
                    reason_tags=item["reason_tags"], language=language, decade=decade,
                    sources=item["sources"], rating=item["rating"], scope=item["scope"],
                    origin="explicit", explicit_dims=item["explicit_dims"], note=item["note"],
                    idempotency_key=item["idempotency_key"],
                    request_id=item["request_id"],
                    impression_id=item["impression_id"],
                    source_agent=item["source_agent"],
                    source_channel=item["source_channel"],
                    event_origin=item["event_origin"],
                )
                is_dup = bool(recorded.get("deduplicated"))
                if is_dup:
                    dedup_count += 1
                rec_out = {"status": ("duplicate_skipped" if is_dup else "recorded"), **recorded}
                if track_summary:
                    rec_out["track"] = track_summary
                results.append(rec_out)
    except ValueError as exc:
        return {"error": f"Could not store feedback: {exc}"}
    except (OSError, sqlite3.Error) as exc:
        return {"error": f"Could not store feedback ({type(exc).__name__})"}

    if not is_batch:
        return results[0]
    memory = core.MUSIC_STATE.recommendation_memory(owner)
    return {
        "status": "recorded",
        "recorded_count": len(results) - dedup_count,
        "deduplicated_count": dedup_count,
        "results": results,
        "learned_preferences": _summarize_memory(memory),
    }


def get_taste_memory(core, params):
    """Return the user's evolving recommendation memory and bandit weights."""
    top = core._bounded_int(params.get("top"), 10, 1, 30)
    include_recent = params.get("include_recent_feedback", True)
    if type(include_recent) is not bool:
        return {"error": "include_recent_feedback must be a boolean"}
    owner = core._verified_playback_uid()
    if owner is None:
        return {"error": "An active verified NetEase account is required to read taste memory."}
    try:
        memory = core.MUSIC_STATE.recommendation_memory(owner, recent_limit=top)
    except (OSError, sqlite3.Error) as exc:
        return {"error": f"Could not read taste memory ({type(exc).__name__})"}
    summary = _summarize_memory(memory, top=top)
    out = {
        "algorithm": ALGORITHM_VERSION,
        "server_version": core.VERSION,
        "owner_verified": True,
        **summary,
    }
    if include_recent:
        out["recent_feedback"] = memory["recent_feedback"]
    return out


def record_implicit_action(core, action, song_ids, *, dedupe_window=0.0, source_agent=None, request_id=None):
    """Best-effort implicit learning hook for delivery exposure, audition, and like.

    Playlist removals MUST NEVER generate negative taste feedback.
    """
    if core.READ_ONLY or action == "removed":
        return
    owner = core._verified_playback_uid()
    if owner is None:
        return
    clean_ids = []
    for raw_id in song_ids[:30]:
        song_id = core._positive_int(raw_id)
        if song_id is not None and song_id not in clean_ids:
            clean_ids.append(song_id)
    if not clean_ids:
        return
    clean_agent = normalize_agent_name(source_agent)

    if action in ("delivered", "impression"):
        items = []
        for song_id in clean_ids:
            with core.MUSIC_METADATA.lock:
                cached_meta = core.MUSIC_METADATA.cache.get(song_id)
            meta = cached_meta[1] if cached_meta else {}
            moods = [t for t in meta.get("tags", []) if t in _MOOD_TAGS]
            items.append({
                "id": song_id,
                "styles": meta.get("styles", []),
                "moods": moods,
                "language": meta.get("language"),
            })
        try:
            core.MUSIC_STATE.record_impressions(owner, items, dedupe_window=dedupe_window)
            for song_id in clean_ids:
                with core.MUSIC_STATE.connect(immediate=True) as conn:
                    core.MUSIC_STATE._advance_exposure_stage_conn(
                        conn, str(owner), stage=action, now=time.time(),
                        request_id=request_id, song_id=song_id,
                        source_agent=clean_agent, create_if_missing=False,
                    )
        except (OSError, sqlite3.Error, ValueError):
            return
        return

    # For explicit like, enrich from catalog & encyclopedia when not yet in L1 cache so artist/style bandit arms learn immediately!
    if action == "save" or action == "like":
        missing_meta = [sid for sid in clean_ids if sid not in core.MUSIC_METADATA.cache]
        details_map = {core._positive_int(s["id"]): s for s in core._song_details(clean_ids)} if action == "like" else {}
        meta_map = core.MUSIC_METADATA.get_many(core._CORE_REF, missing_meta) if (action == "like" and missing_meta) else {}
    else:
        details_map = {}
        meta_map = {}

    require_impression = action in ("audition", "play")
    for song_id in clean_ids:
        try:
            if require_impression and not core.MUSIC_STATE.has_impression(owner, song_id):
                continue
            with core.MUSIC_METADATA.lock:
                cached_meta = core.MUSIC_METADATA.cache.get(song_id)
            meta = (cached_meta[1] if cached_meta else None) or meta_map.get(song_id) or {}
            song_obj = details_map.get(song_id) or {}
            artists = core._song_artist_names(song_obj) if song_obj else ()
            decade = _song_decade(core._song_summary(song_obj).get("year")) if song_obj else None
            styles = meta.get("styles", [])
            moods = [t for t in meta.get("tags", []) if t in _MOOD_TAGS]
            core.MUSIC_STATE.record_feedback(
                owner, action, song_id=song_id, artists=artists, styles=styles, moods=moods,
                language=meta.get("language"), decade=decade, origin="implicit",
                request_id=request_id, source_agent=clean_agent,
            )
        except (OSError, sqlite3.Error, ValueError):
            return


# ---------------------------------------------------------------------------
# Read-only on-demand decision infrastructure query tools (v5.0.0)
# ---------------------------------------------------------------------------

def _parse_song_id_query(core, params, *, max_items=20, min_items=1):
    ids = []
    if params.get("song_id") not in (None, ""):
        sid = core._positive_int(params.get("song_id"))
        if sid is None:
            return None, {"error": "song_id must be a positive integer"}
        ids.append(sid)
    raw_ids = params.get("song_ids")
    if raw_ids is not None:
        if not isinstance(raw_ids, list) or len(raw_ids) > max_items:
            return None, {"error": f"song_ids must be an array of up to {max_items} positive integers"}
        for v in raw_ids:
            sid = core._positive_int(v)
            if sid is None:
                return None, {"error": "song_ids must contain only positive integers"}
            if sid not in ids:
                ids.append(sid)
    if len(ids) < min_items:
        return None, {"error": f"Provide at least {min_items} valid song_id(s)"}
    return ids[:max_items], None


def _load_history_snapshot(core):
    """Read-only helper collecting user history + owned library + local listening summary."""
    with core._pinned_netease_cookie() as pinned_gen:
        generation = core._account_cache_generation() if pinned_gen is None else pinned_gen
        uid, verified_owner, has_account_context = _resolve_account_identity(core)
        now = time.time()

        weekly_records, all_time_records, liked_ids, recent_records = _fetch_initial_history(
            core, uid, has_account_context,
        )
        history_sources = {
            "weekly": weekly_records is not None,
            "all_time": all_time_records is not None,
            "liked": liked_ids is not None,
            "recent": recent_records is not None,
        }
        taste = _compute_taste_weights(core, weekly_records, all_time_records, recent_records, now)

        local_listening_map = {}
        if verified_owner is not None and os.path.isfile(core.MUSIC_STATE.path):
            try:
                local_listening_map = core.MUSIC_STATE.local_listening_summary(verified_owner)
            except (OSError, sqlite3.Error):
                local_listening_map = {}

        liked_set = set(liked_ids or ())
        if uid and liked_ids:
            cookie, csrf = core._active_cookie_and_csrf()

            def _run_lib(fn):
                with core.using_cookie(cookie, csrf, generation=pinned_gen):
                    return fn()

            sampled_liked_set = set(list(dict.fromkeys(liked_ids))[:1000])
            with ThreadPoolExecutor(max_workers=2) as lib_pool:
                f_ld = lib_pool.submit(_run_lib, lambda: _fetch_liked_details_cached(core, generation, uid, liked_ids))
                f_ow = lib_pool.submit(_run_lib, lambda: _fetch_owned_playlists_cached(core, generation, uid, sampled_liked_set))
                liked_details = f_ld.result()
                owned_ids, owned_songs, owned_song_playlists, owned_ok = f_ow.result()
        elif uid:
            liked_details = {}
            owned_ids, owned_songs, owned_song_playlists, owned_ok = _fetch_owned_playlists_cached(core, generation, uid, liked_set)
        else:
            liked_details = {}
            owned_ids, owned_songs, owned_song_playlists, owned_ok = (set(), {}, {}, False)
        has_history = any(history_sources.values()) or bool(local_listening_map)
        history_index = build_history_index(
            core,
            weekly_songs=taste["weekly_songs"], weekly_counts=taste["weekly_counts"],
            all_songs=taste["all_songs"], all_counts=taste["all_counts"],
            recent_records=recent_records, liked_ids=liked_ids, liked_details=liked_details,
            owned_songs=owned_songs, owned_song_playlists=owned_song_playlists,
            local_listening_map=local_listening_map,
        )
        search_coverage = {
            "netease_weekly": bool(history_sources["weekly"]),
            "netease_all_time": bool(history_sources["all_time"]),
            "liked_songs": bool(history_sources["liked"]),
            "recent_plays": bool(history_sources["recent"]),
            "owned_playlists": bool(owned_ok),
            "local_host_history": bool(verified_owner is not None and os.path.isfile(core.MUSIC_STATE.path)),
            "external_players_visible": False,
        }
        return {
            "uid": uid,
            "verified_owner": verified_owner,
            "now": now,
            "history_sources": history_sources,
            "search_coverage": search_coverage,
            "has_history": has_history,
            "history_index": history_index,
            "taste": taste,
            "recent_records": recent_records,
            "liked_ids": liked_ids,
            "liked_details": liked_details,
            "owned_ids": owned_ids,
            "owned_ok": owned_ok,
        }


def get_listening_evidence(core, params):
    """Read-only: explainable listening history & multi-tier heard match evidence for song ID(s)."""
    song_ids, err = _parse_song_id_query(core, params, max_items=30, min_items=1)
    if err:
        return err
    snap = _load_history_snapshot(core)
    details_by_id = {core._positive_int(s["id"]): s for s in core._song_details(song_ids)}
    stored_entities = {}
    if os.path.isfile(core.MUSIC_STATE.path):
        try:
            stored_entities = core.MUSIC_STATE.get_song_entities(song_ids)
        except (OSError, sqlite3.Error):
            stored_entities = {}

    items = []
    for sid in song_ids:
        song = details_by_id.get(sid) or {"id": sid}
        ident = build_song_identity(core, song, song_id=sid, stored_entity=stored_entities.get(sid))
        ev = evaluate_listening_evidence(
            core, song, history_index=snap["history_index"], has_history=snap["has_history"],
            search_coverage=snap["search_coverage"],
        )
        items.append({
            "song": ident,
            "listening_evidence": ev,
            "resolved": sid in details_by_id,
        })
    return {
        "items": items,
        "history_sources": snap["history_sources"],
        "search_coverage": snap["search_coverage"],
        "owned_library": {"checked": snap["owned_ok"], "known_songs": len(snap["owned_ids"])},
    }


def get_candidate_evidence(core, params):
    """Read-only: full structured candidate_evidence by song_ids, request_id, or recommendation_batch_id."""
    include_relations = params.get("include_relations", True)
    if type(include_relations) is not bool:
        return {"error": "include_relations must be a boolean"}
    request_id = params.get("request_id")
    if request_id is not None and (not isinstance(request_id, str) or len(request_id.strip()) > 80):
        return {"error": "request_id must be a string of up to 80 characters"}
    request_id = request_id.strip() if isinstance(request_id, str) and request_id.strip() else None

    batch_id = params.get("recommendation_batch_id") or params.get("batch_id")
    if batch_id is not None and (not isinstance(batch_id, str) or len(batch_id.strip()) > 80):
        return {"error": "recommendation_batch_id must be a string of up to 80 characters"}
    batch_id = batch_id.strip() if isinstance(batch_id, str) and batch_id.strip() else None

    snap = _load_history_snapshot(core)
    owner = snap["verified_owner"]
    now = snap["now"]

    # Pull any stored retrieval_evidence from rec_exposure_events (by request_id / recommendation_batch_id).
    stored_retrieval = {}
    batch_song_ids = []
    if owner is not None and os.path.isfile(core.MUSIC_STATE.path):
        try:
            hist = core.MUSIC_STATE.get_recommendation_history(
                owner, request_id=request_id, batch_id=batch_id, include_candidates=True, limit=100,
            )
            for ex in hist.get("exposures", []):
                esid = ex.get("song_id")
                if isinstance(esid, int):
                    if esid not in batch_song_ids:
                        batch_song_ids.append(esid)
                    if esid not in stored_retrieval:
                        stored_retrieval[esid] = ex.get("retrieval_evidence") or []
        except (OSError, sqlite3.Error):
            pass

    if params.get("song_id") not in (None, "") or params.get("song_ids") is not None:
        song_ids, err = _parse_song_id_query(core, params, max_items=20, min_items=1)
        if err:
            return err
    elif (request_id or batch_id) and batch_song_ids:
        song_ids = batch_song_ids[:20]
    else:
        return {"error": "Provide song_id/song_ids, or a valid request_id / recommendation_batch_id"}

    details_by_id = {core._positive_int(s["id"]): s for s in core._song_details(song_ids)}
    meta_by_id = core.MUSIC_METADATA.get_many(core._CORE_REF, song_ids)

    memory = {"bandit": {dim: {} for dim in BANDIT_HALF_LIVES}, "impressions": {}}
    stored_entities = {}
    exposure_map = {}
    if os.path.isfile(core.MUSIC_STATE.path):
        try:
            if owner is not None:
                memory = core.MUSIC_STATE.recommendation_memory(owner, now=now, include_quality_metrics=False)
                exposure_map = core.MUSIC_STATE.get_song_exposure_summary(owner, song_ids)
            stored_entities = core.MUSIC_STATE.get_song_entities(song_ids)
        except (OSError, sqlite3.Error):
            pass

    bandit = memory["bandit"]
    rel_inputs = []
    evidence_items = []
    canon_ids = set()
    ident_by_id = {}

    for sid in song_ids:
        song = details_by_id.get(sid) or {"id": sid}
        ident = build_song_identity(core, song, song_id=sid, stored_entity=stored_entities.get(sid))
        ident_by_id[sid] = ident
        canon_ids.add(ident["canonical_id"])

    versions_by_canon = {}
    if canon_ids and os.path.isfile(core.MUSIC_STATE.path):
        try:
            versions_by_canon = core.MUSIC_STATE.get_entity_versions(canon_ids)
        except (OSError, sqlite3.Error):
            versions_by_canon = {}

    for sid in song_ids:
        song = details_by_id.get(sid) or {"id": sid}
        ident = ident_by_id[sid]
        ident["versions"] = [v for v in versions_by_canon.get(ident["canonical_id"], []) if v["song_id"] != sid]
        meta = meta_by_id.get(sid, {})
        feats = extract_music_features(meta, song, now=now)
        listen_ev = evaluate_listening_evidence(
            core, song, history_index=snap["history_index"], has_history=snap["has_history"],
            search_coverage=snap["search_coverage"],
        )
        ret_ev = stored_retrieval.get(sid, [])
        sources = list(dict.fromkeys(r.get("channel") for r in ret_ev if r.get("channel")))
        cand_stub = {
            "id": sid,
            "name": ident["title"],
            "artists": ident["artist"],
            "artist_list": ident["artists"],
            "album": ident["album"],
            "year": ident.get("year"),
            "canonical_id": ident["canonical_id"],
            "sources": sources,
            "metadata": {
                "styles": meta.get("styles", []),
                "moods": [t for t in meta.get("tags", []) if t in _MOOD_TAGS],
                "tags": (meta.get("tags") or [])[:6],
                "language": meta.get("language"),
                "bpm": meta.get("bpm"),
            },
            "music_features": feats,
            "retrieval_evidence": ret_ev,
        }
        learned_score, learned_notes, pref_ev = _candidate_learned_score(cand_stub, meta, bandit)
        rel_inputs.append(cand_stub)
        evidence_items.append({
            "song": ident,
            "retrieval_evidence": ret_ev,
            "listening_evidence": listen_ev,
            "music_features": feats,
            "preference_evidence": pref_ev,
            "learned_score": round(learned_score, 4),
            "learned_notes": learned_notes,
            "exposure_history": exposure_map.get(sid) or {
                "previously_shown": False, "shown_count": 0, "last_shown_at": None,
                "converted_state": "unrated", "latest_stage": None, "feedback_count": 0,
            },
            "resolved": sid in details_by_id,
        })

    out = {
        "algorithm": ALGORITHM_VERSION,
        "items": evidence_items,
        "history_sources": snap["history_sources"],
    }
    if include_relations and len(rel_inputs) >= 2:
        rels, rel_summary = compute_candidate_relations(rel_inputs, top_k=3)
        for item in evidence_items:
            item["relations"] = rels.get(item["song"]["id"], [])
        out["relations_summary"] = rel_summary
    return out


def get_recommendation_history(core, params):
    """Read-only: query historical recommendation batches and exposure lifecycle ledger."""
    owner = core._verified_playback_uid()
    if owner is None:
        return {"error": "An active verified NetEase account is required to read recommendation history."}
    since, err = _parse_timestamp(params.get("since"), name="since")
    if err:
        return err
    until, err = _parse_timestamp(params.get("until"), name="until")
    if err:
        return err
    song_id = None
    if params.get("song_id") not in (None, ""):
        song_id = core._positive_int(params.get("song_id"))
        if song_id is None:
            return {"error": "song_id must be a positive integer"}
    stage = params.get("stage")
    if stage is not None and (not isinstance(stage, str) or stage not in EXPOSURE_STAGES):
        return {"error": f"stage must be one of: {', '.join(EXPOSURE_STAGES)}"}
    unrated_only = params.get("unrated_only", False)
    if type(unrated_only) is not bool:
        return {"error": "unrated_only must be a boolean"}
    include_candidates = params.get("include_candidates", False)
    if type(include_candidates) is not bool:
        return {"error": "include_candidates must be a boolean"}
    source_agent = params.get("source_agent")
    if source_agent is not None and (not isinstance(source_agent, str) or len(source_agent.strip()) > 60):
        return {"error": "source_agent must be a string of up to 60 characters"}
    exclude_source_agent = params.get("exclude_source_agent")
    if exclude_source_agent is not None and (not isinstance(exclude_source_agent, str) or len(exclude_source_agent.strip()) > 60):
        return {"error": "exclude_source_agent must be a string of up to 60 characters"}
    limit = core._bounded_int(params.get("limit"), 20, 1, 100)
    offset = core._bounded_int(params.get("offset"), 0, 0, 10000)

    try:
        res = core.MUSIC_STATE.get_recommendation_history(
            owner, since=since, until=until, song_id=song_id,
            request_id=params.get("request_id"), batch_id=params.get("batch_id"),
            stage=stage, source_agent=source_agent, exclude_source_agent=exclude_source_agent,
            unrated_only=unrated_only, include_candidates=include_candidates,
            limit=limit, offset=offset,
        )
        # Attach cached title/artist from song_entities when present (zero extra network calls).
        exp_ids = [e["song_id"] for e in res.get("exposures", []) if isinstance(e.get("song_id"), int)]
        if exp_ids:
            ents = core.MUSIC_STATE.get_song_entities(exp_ids)
            for e in res["exposures"]:
                ent = ents.get(e["song_id"])
                if ent:
                    e.setdefault("title", ent.get("title"))
                    e.setdefault("artist", ent.get("artist"))
    except (OSError, sqlite3.Error) as exc:
        return {"error": f"Could not read recommendation history ({type(exc).__name__})"}
    return {"algorithm": ALGORITHM_VERSION, "server_version": core.VERSION, **res}


def get_feedback_history(core, params):
    """Read-only: query structured feedback ledger with full audit provenance and pagination."""
    owner = core._verified_playback_uid()
    if owner is None:
        return {"error": "An active verified NetEase account is required to read feedback history."}
    since, err = _parse_timestamp(params.get("since"), name="since")
    if err:
        return err
    until, err = _parse_timestamp(params.get("until"), name="until")
    if err:
        return err
    since_updated_at, err = _parse_timestamp(params.get("since_updated_at"), name="since_updated_at")
    if err:
        return err
    song_id = None
    if params.get("song_id") not in (None, ""):
        song_id = core._positive_int(params.get("song_id"))
        if song_id is None:
            return {"error": "song_id must be a positive integer"}
    action = params.get("action")
    if action is not None and (not isinstance(action, str) or action not in FEEDBACK_WEIGHTS):
        return {"error": f"action must be one of: {', '.join(sorted(FEEDBACK_WEIGHTS))}"}
    origin = params.get("origin")
    if origin is not None and (not isinstance(origin, str) or origin not in ("explicit", "implicit")):
        return {"error": "origin must be explicit or implicit"}
    event_origin = params.get("event_origin")
    if event_origin is not None and (not isinstance(event_origin, str) or event_origin not in EVENT_ORIGINS):
        return {"error": f"event_origin must be one of: {', '.join(sorted(EVENT_ORIGINS))}"}
    since_feedback_id = None
    if params.get("since_feedback_id") not in (None, ""):
        raw_sfid = params.get("since_feedback_id")
        if isinstance(raw_sfid, bool) or not isinstance(raw_sfid, int) or raw_sfid < 0:
            return {"error": "since_feedback_id must be a non-negative integer"}
        since_feedback_id = raw_sfid
    source_agent = params.get("source_agent")
    if source_agent is not None and (not isinstance(source_agent, str) or len(source_agent.strip()) > 60):
        return {"error": "source_agent must be a string of up to 60 characters"}
    exclude_source_agent = params.get("exclude_source_agent")
    if exclude_source_agent is not None and (not isinstance(exclude_source_agent, str) or len(exclude_source_agent.strip()) > 60):
        return {"error": "exclude_source_agent must be a string of up to 60 characters"}
    limit = core._bounded_int(params.get("limit"), 30, 1, 100)
    offset = core._bounded_int(params.get("offset"), 0, 0, 10000)

    try:
        res = core.MUSIC_STATE.get_feedback_history(
            owner, since=since, until=until, since_feedback_id=since_feedback_id,
            since_updated_at=since_updated_at, song_id=song_id,
            request_id=params.get("request_id"), impression_id=params.get("impression_id"),
            action=action, origin=origin, event_origin=event_origin,
            source_agent=source_agent, exclude_source_agent=exclude_source_agent,
            limit=limit, offset=offset,
        )
    except (OSError, sqlite3.Error) as exc:
        return {"error": f"Could not read feedback history ({type(exc).__name__})"}
    return {"algorithm": ALGORITHM_VERSION, "server_version": core.VERSION, **res}


def get_listening_sessions(core, params):
    """Read-only: analyze chronological listening sessions & in-session style shifts honestly."""
    since, err = _parse_timestamp(params.get("since"), name="since")
    if err:
        return err
    until, err = _parse_timestamp(params.get("until"), name="until")
    if err:
        return err
    gap_minutes = core._bounded_int(params.get("gap_minutes"), 30, 5, 120)
    include_events = params.get("include_events", True)
    if type(include_events) is not bool:
        return {"error": "include_events must be a boolean"}
    limit = core._bounded_int(params.get("limit"), 10, 1, 30)
    offset = core._bounded_int(params.get("offset"), 0, 0, 500)

    has_account_context = bool(core.get_uid() or core._parse_cookie(core.current_cookie()).get("MUSIC_U"))
    if not has_account_context:
        return {"error": "An active NetEase account is required to read listening sessions."}
    owner = core._verified_playback_uid()
    recent_records = core._recent_records(core._recent_plays(100))

    raw_events = _build_session_events(core, owner, recent_records, since=since, until=until, limit=200)
    uniq_ids = list(dict.fromkeys(ev["song_id"] for ev in raw_events))[:40]
    meta_by_id = core.MUSIC_METADATA.get_many(core._CORE_REF, uniq_ids) if uniq_ids else {}
    all_sessions = analyze_listening_sessions(raw_events, meta_by_id, gap_seconds=gap_minutes * 60.0, owner=owner)

    total = len(all_sessions)
    page = all_sessions[offset: offset + limit]
    if not include_events:
        page = [{k: v for k, v in s.items() if k != "events"} for s in page]
    has_more = (offset + len(page)) < total

    measured_events = sum(1 for e in raw_events if e.get("actual_play_duration_sec") is not None)
    snapshot_events = len(raw_events) - measured_events
    return {
        "sessions": page,
        "total": total,
        "limit": limit,
        "offset": offset,
        "has_more": has_more,
        "next_offset": (offset + len(page)) if has_more else None,
        "raw_event_counts": {
            "total": len(raw_events),
            "mcp_host_measured": measured_events,
            "netease_recent_snapshot": snapshot_events,
        },
        "data_source_note": (
            "Measured playback duration & skip_status come solely from local host playback events. "
            "NetEase recent_plays snapshots do not provide actual play duration; actual_play_duration is null "
            "and skip_status is 'unknown' for those events."
        ),
    }


def get_candidate_relations(core, params):
    """Read-only: compute Top-K or full pairwise musical relations by song_ids, request_id, or recommendation_batch_id."""
    top_k = core._bounded_int(params.get("top_k"), 5, 1, 20)
    full_matrix = params.get("full_matrix", False)
    if type(full_matrix) is not bool:
        return {"error": "full_matrix must be a boolean"}
    request_id = params.get("request_id")
    batch_id = params.get("recommendation_batch_id") or params.get("batch_id")

    song_ids = []
    retrieval_by_id = {}
    tier_by_id = {}
    if request_id or batch_id:
        owner = core._verified_playback_uid()
        if owner is None:
            return {"error": "An active verified NetEase account is required to load relations by request_id or recommendation_batch_id."}
        try:
            hist = core.MUSIC_STATE.get_recommendation_history(
                owner,
                request_id=(str(request_id).strip() if request_id else None),
                batch_id=(str(batch_id).strip() if batch_id else None),
                include_candidates=True, limit=40,
            )
        except (OSError, sqlite3.Error) as exc:
            return {"error": f"Could not read recommendation batch ({type(exc).__name__})"}
        for ex in hist.get("exposures", []):
            sid = ex.get("song_id")
            if isinstance(sid, int) and sid not in song_ids:
                song_ids.append(sid)
                retrieval_by_id[sid] = ex.get("retrieval_evidence") or []
                if ex.get("tier"):
                    tier_by_id[sid] = ex["tier"]
        if len(song_ids) < 2:
            return {"error": f"No batch with >= 2 songs found for request_id={request_id} batch_id={batch_id}"}
    else:
        song_ids, err = _parse_song_id_query(core, params, max_items=40, min_items=2)
        if err:
            return err

    details_by_id = {core._positive_int(s["id"]): s for s in core._song_details(song_ids)}
    meta_by_id = core.MUSIC_METADATA.get_many(core._CORE_REF, song_ids)
    now = time.time()

    rel_items = []
    songs_brief = []
    for sid in song_ids:
        song = details_by_id.get(sid) or {"id": sid}
        ident = build_song_identity(core, song, song_id=sid)
        meta = meta_by_id.get(sid, {})
        feats = extract_music_features(meta, song, now=now)
        rel_items.append({
            "id": sid,
            "name": ident["title"],
            "artists": ident["artist"],
            "artist_list": ident["artists"],
            "album": ident["album"],
            "canonical_id": ident["canonical_id"],
            "tier": tier_by_id.get(sid, "adjacent"),
            "metadata": {
                "styles": meta.get("styles", []),
                "moods": [t for t in meta.get("tags", []) if t in _MOOD_TAGS],
            },
            "music_features": feats,
            "retrieval_evidence": retrieval_by_id.get(sid, []),
        })
        songs_brief.append({
            "id": sid,
            "canonical_id": ident["canonical_id"],
            "title": ident["title"],
            "artist": ident["artist"],
            "album": ident["album"],
            "styles": meta.get("styles", []),
        })

    relations_by_id, summary = compute_candidate_relations(rel_items, top_k=top_k, full_matrix=full_matrix)
    return {
        "song_count": len(rel_items),
        "top_k": top_k,
        "full_matrix": full_matrix,
        "songs": songs_brief,
        "relations_by_song": {str(k): v for k, v in relations_by_id.items()},
        "summary": summary,
    }


def get_user_taste_profile(core, params):
    """Read-only: complete long-term, short-term, explicit & implicit taste profile + offline eval."""
    top = core._bounded_int(params.get("top"), 10, 1, 30)
    include_sessions = params.get("include_sessions", True)
    if type(include_sessions) is not bool:
        return {"error": "include_sessions must be a boolean"}
    include_offline_eval = params.get("include_offline_eval", True)
    if type(include_offline_eval) is not bool:
        return {"error": "include_offline_eval must be a boolean"}
    include_recent_feedback = params.get("include_recent_feedback", True)
    if type(include_recent_feedback) is not bool:
        return {"error": "include_recent_feedback must be a boolean"}

    snap = _load_history_snapshot(core)
    if not snap["uid"] and snap["verified_owner"] is None:
        return {"error": "Cannot determine user ID (MUSIC_U missing or expired?)"}
    owner = snap["verified_owner"]
    now = snap["now"]

    memory = {
        "bandit": {dim: {} for dim in BANDIT_HALF_LIVES},
        "impressions": {}, "pool_impressions": {}, "category_cooldowns": {},
        "positive_song_ids": [], "negative_song_ids": [],
        "blocked_songs": set(), "blocked_artists": set(),
        "feedback_stats": {"total": 0, "explicit": 0, "implicit": 0, "positive": 0, "negative": 0},
        "quality_metrics": {}, "recent_notes": [], "recent_feedback": [],
    }
    if owner is not None and os.path.isfile(core.MUSIC_STATE.path):
        try:
            memory = core.MUSIC_STATE.recommendation_memory(owner, now=now, recent_limit=top)
        except (OSError, sqlite3.Error):
            pass

    # Build 4-layer stratified profile (reusing same layer logic cleanly).
    taste = snap["taste"]
    weekly_songs, weekly_counts = taste["weekly_songs"], taste["weekly_counts"]
    all_songs, all_counts = taste["all_songs"], taste["all_counts"]
    liked_ids, liked_details = snap["liked_ids"] or [], snap["liked_details"]
    recent_songs_by_id = {}
    for _, rsong in (snap["recent_records"] or [])[:100]:
        sid = core._positive_int(rsong.get("id"))
        if sid is not None and sid not in recent_songs_by_id:
            recent_songs_by_id[sid] = rsong

    exp_pos_ids = list(memory.get("positive_song_ids") or ())[:10]
    exp_neg_ids = list(memory.get("negative_song_ids") or ())[:8]
    missing_fb = [
        sid for sid in (exp_pos_ids + exp_neg_ids)
        if sid not in weekly_songs and sid not in all_songs and sid not in recent_songs_by_id and sid not in liked_details
    ]
    fb_details = {core._positive_int(s["id"]): s for s in core._song_details(missing_fb)} if missing_fb else {}

    profile_entries = {}
    layer_counts = Counter()

    def _add(sid, obj, weight, layer):
        if sid not in profile_entries:
            profile_entries[sid] = (obj, weight)
            layer_counts[layer] += 1

    for sid in exp_pos_ids[:8]:
        _add(sid, weekly_songs.get(sid) or all_songs.get(sid) or recent_songs_by_id.get(sid) or liked_details.get(sid) or fb_details.get(sid), 1.5, "explicit_positive")
    for sid, _ in Counter(weekly_counts).most_common(8):
        _add(sid, weekly_songs.get(sid), 1.2, "recent")
    for sid in list(recent_songs_by_id)[:6]:
        _add(sid, recent_songs_by_id.get(sid), 1.15, "recent")
    for sid in liked_ids[:8]:
        _add(sid, liked_details.get(sid), 0.8, "liked")
    for sid, _ in Counter(all_counts).most_common(6):
        _add(sid, all_songs.get(sid), 0.5, "all_time")

    profile_meta = core.MUSIC_METADATA.get_many(
        core._CORE_REF, list(profile_entries.keys()) + exp_neg_ids,
    ) if (profile_entries or exp_neg_ids) else {}
    profile_songs = [dict(core._song_summary(obj or {}), id=sid) for sid, (obj, _) in profile_entries.items()]
    profile_weights = {sid: w for sid, (_, w) in profile_entries.items()}
    profile = preference_profile(
        profile_songs, profile_meta, weights=profile_weights,
        sample_layers={k: v for k, v in layer_counts.items() if v > 0},
    )
    negative_profile = None
    if exp_neg_ids:
        neg_songs = [
            dict(
                core._song_summary(
                    weekly_songs.get(sid)
                    or all_songs.get(sid)
                    or recent_songs_by_id.get(sid)
                    or liked_details.get(sid)
                    or fb_details.get(sid)
                    or {}
                ),
                id=sid,
            )
            for sid in exp_neg_ids
        ]
        negative_profile = preference_profile(neg_songs, profile_meta)

    learned_summary = _summarize_memory(memory, top=top)
    out = {
        "algorithm": ALGORITHM_VERSION,
        "server_version": core.VERSION,
        "history_sources": snap["history_sources"],
        "owned_library": {"checked": snap["owned_ok"], "known_songs": len(snap["owned_ids"])},
        "top_artists": taste["top_artists"],
        "taste_snapshot": taste["taste_snapshot"],
        "stratified_profile": profile,
        "negative_profile": negative_profile,
        "learned_preferences": learned_summary,
    }
    if include_recent_feedback:
        out["recent_feedback"] = memory["recent_feedback"]
    if include_sessions and (snap["recent_records"] or snap["has_history"]):
        raw_ev = _build_session_events(core, owner, snap["recent_records"], limit=80)
        if raw_ev:
            sess_meta = dict(profile_meta)
            missing_sess_meta = [
                ev["song_id"] for ev in raw_ev[:25]
                if ev["song_id"] not in sess_meta
            ]
            if missing_sess_meta:
                sess_meta.update(core.MUSIC_METADATA.get_many(core._CORE_REF, list(dict.fromkeys(missing_sess_meta))[:15]))
            sessions = analyze_listening_sessions(raw_ev, sess_meta, owner=owner)
            out["recent_sessions_summary"] = [
                {k: v for k, v in s.items() if k != "events"} for s in sessions[:5]
            ]
    if include_offline_eval and owner is not None:
        try:
            out["offline_evaluation"] = evaluate_offline_history(core.MUSIC_STATE, owner, now=now)
        except (OSError, sqlite3.Error):
            out["offline_evaluation"] = None
    return out
