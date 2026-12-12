"""Structured music evidence, unified song identity, provenance features, relations, and sessions.

Pure Python, zero third-party dependencies. Never fabricates measured audio DSP features,
ISRC codes, or play durations when upstream providers do not return them.
"""

import hashlib
import math
import re
import time
import unicodedata
from collections import Counter

from listening import event_timestamp
from music_metadata import _MOOD_TAGS

_NON_WORD_RE = re.compile(r"[\W_]+", re.UNICODE)
_INSTRUMENTAL_VARIANT_RE = re.compile(
    r"(?:(?:[\(\[（【]\s*|\s*[-–—]\s*)"
    r"(?:伴奏|纯伴奏|伴奏版|消音|卡拉\s*ok|instrumental|off\s*vocal|karaoke|minus\s*one)"
    r"(?:\s*[\)\]）】]|\s*$))"
    r"|(?:type\s*beat\b|free\s*beat\b|已售断?|已买断)",
    re.IGNORECASE,
)
_VERSION_PATTERNS = (
    ("instrumental", re.compile(r"(?:伴奏|纯伴奏|消音|卡拉\s*ok|instrumental|off\s*vocal|karaoke)", re.IGNORECASE)),
    ("live", re.compile(r"(?:\blive\b|现场版?|演唱会|unplugged\s+live)", re.IGNORECASE)),
    ("remaster", re.compile(r"(?:remaster(?:ed)?|重制版?|重置版?)", re.IGNORECASE)),
    ("acoustic", re.compile(r"(?:acoustic|不插电|吉他版|钢琴版|清唱版?)", re.IGNORECASE)),
    ("remix", re.compile(r"(?:remix|dj版?|speed\s*up|slowed|reverb|mashup)", re.IGNORECASE)),
    ("demo", re.compile(r"(?:\bdemo\b|小样)", re.IGNORECASE)),
    # Only radio/single/short edits are 'edit'; Album Version / Single Version / 完整版 remain standard 'studio'.
    ("edit", re.compile(r"(?:radio\s*edit|single\s*edit|short\s*edit|clean\s*edit|(?<![a-z])edit\b)", re.IGNORECASE)),
)
_VARIANT_STRIP_PAREN_RE = re.compile(
    r"\s*[\(\[（【]\s*(?:"
    r"(?:(?:19|20)\d{2}\s+)?(?:"
    r"feat\.?|ft\.?|with\s+|live\b|remaster(?:ed)?|acoustic|demo|remix|radio\s*edit|edit\b|"
    r"dj版?|伴奏|纯伴奏|伴奏版|消音|卡拉\s*ok|instrumental|off\s*vocal|karaoke|"
    r"现场|吉他版|钢琴版|清唱|纯音乐|完整版|原版|重制|重置|中文版|国语版|粤语版|英文版|日文版|speed\s*up|"
    r"ver(?:sion)?\.?|explicit|clean|bonus\s*track|single\s*version|album\s*version|ost|主题曲|片尾曲|插曲|推广曲"
    r")[^)\]）】]*"
    r"|[^)\]）】]{0,36}?(?:演唱会|巡演|音乐节|现场版?|live版?|主题曲|片尾曲|插曲|推广曲|\bost\b|重置版?|重制版?|粤语版|国语版)"
    r")\s*[\)\]）】]\s*$",
    re.IGNORECASE,
)
_VARIANT_STRIP_DASH_RE = re.compile(
    r"\s*[-–—]\s*(?:(?:19|20)\d{2}\s+)?(?:"
    r"live\b|remaster(?:ed)?|acoustic|demo|remix|radio\s*edit|dj版?|speed\s*up|"
    r"伴奏|纯伴奏|伴奏版|instrumental|off\s*vocal|karaoke|现场|完整版|原版|重制|"
    r"ver(?:sion)?\.?|explicit|clean|bonus\s*track|feat\.?|ft\.?"
    r").*$",
    re.IGNORECASE,
)

# Transparent tag lexicons for low-confidence heuristic inference (explicitly tagged as inferred).
_HIGH_ENERGY_TAGS = frozenset({"兴奋", "激昂", "活力", "运动", "酒吧", "劲爆", "躁", "燃"})
_LOW_ENERGY_TAGS = frozenset({"安静", "平静", "放松", "午休", "治愈", "夜晚", "轻音乐", "舒缓", "柔和"})
_HIGH_ENERGY_STYLES = frozenset({"朋克", "金属", "重金属", "硬摇滚", "电子-dubstep", "电子-brostep", "说唱", "嘻哈说唱"})
_LOW_ENERGY_STYLES = frozenset({"轻音乐", "新世纪", "氛围", "民谣", "古典", "爵士-冷爵士", "嘻哈说唱-低保真嘻哈", "嘻哈说唱-弛放嘻哈"})
_POSITIVE_VALENCE_TAGS = frozenset({"快乐", "欢快", "甜蜜", "温暖", "治愈", "清新", "浪漫", "活力", "自信", "阳光"})
_NEGATIVE_VALENCE_TAGS = frozenset({"悲伤", "伤感", "忧郁", "孤独", "思念", "emo", "怀旧", "阴郁", "心碎"})
_ACOUSTIC_HINTS = ("民谣", "不插电", "acoustic", "吉他", "钢琴", "古典", "原声", "轻音乐", "爵士", "古风", "弦乐")
_ELECTRONIC_HINTS = ("电子", "电音", "蒸汽波", "合成器", "edm", "dubstep", "brostep", "house", "techno", "synth", "trap")
_DANCE_STYLES = ("放克", "funk", "disco", "r&b", "电子", "house", "舞曲", "嘻哈说唱", "流行", "拉丁", "雷鬼")
_INSTRUMENT_KEYWORDS = (
    ("钢琴", ("钢琴", "piano")),
    ("吉他", ("吉他", "guitar", "原声吉他", "电吉他")),
    ("贝斯", ("贝斯", "bass")),
    ("鼓组", ("鼓", "drum", "节奏")),
    ("合成器", ("合成器", "synth", "蒸汽波", "电子")),
    ("弦乐", ("弦乐", "提琴", "violin", "cello", "交响")),
    ("萨克斯/管乐", ("萨克斯", "sax", "小号", "管乐", "爵士")),
    ("民乐", ("古筝", "二胡", "笛子", "琵琶", "古风")),
)
_VOCAL_LANGUAGES = frozenset({"华语", "国语", "中文", "粤语", "英语", "日语", "韩语", "法语", "西班牙语", "葡萄牙语", "德语", "俄语", "泰语", "意大利语"})
_CTRL_WS_RE = re.compile(r"[\x00-\x1f\x7f]+")
_ASCII_WORD_RE = re.compile(r"^[a-z0-9&+\-]+$")
_HINT_PATTERNS = {}


def _sanitize_str(text, *, max_len=160):
    if not isinstance(text, str):
        return ""
    cleaned = " ".join(_CTRL_WS_RE.sub(" ", text).split())
    return cleaned[:max_len]


def _match_hint(haystack, token):
    if not token:
        return False
    if _ASCII_WORD_RE.fullmatch(token):
        pat = _HINT_PATTERNS.get(token)
        if pat is None:
            pat = re.compile(rf"(?<![a-z0-9]){re.escape(token)}(?![a-z0-9])", re.IGNORECASE)
            _HINT_PATTERNS[token] = pat
        return bool(pat.search(haystack))
    return token in haystack


def strip_accents(text):
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")


def canonical_title(title):
    if not isinstance(title, str):
        return ""
    text = unicodedata.normalize("NFKC", title).strip()
    if not text or text == "?":
        return ""
    raw_folded = _NON_WORD_RE.sub("", strip_accents(text).casefold())
    cur = text
    for _ in range(4):
        nxt = _VARIANT_STRIP_PAREN_RE.sub("", cur).strip()
        nxt = _VARIANT_STRIP_DASH_RE.sub("", nxt).strip()
        if nxt == cur or not nxt:
            break
        cur = nxt
    cleaned = _NON_WORD_RE.sub("", strip_accents(cur).casefold())
    return cleaned or raw_folded


def canonical_artist(name):
    if not isinstance(name, str):
        return ""
    text = unicodedata.normalize("NFKC", name).strip()
    if not text or text == "?":
        return ""
    return _NON_WORD_RE.sub("", strip_accents(text).casefold())


def detect_version_tag(title, *, origin_cover_type=None):
    if isinstance(title, str) and title.strip():
        for tag, pattern in _VERSION_PATTERNS:
            if pattern.search(title):
                return tag
    if origin_cover_type == 2:
        return "cover"
    return "studio"


def compute_canonical_id(title, artist_list, *, song_id=None, isrc=None):
    if isinstance(isrc, str) and isrc.strip():
        return "isrc:" + isrc.strip().upper()
    ct = canonical_title(title)
    norm_artists = [a for raw in (artist_list or ()) if (a := canonical_artist(raw))]
    if ct and norm_artists and not (len(ct) == 1 and ct.isascii()):
        digest = hashlib.sha256(f"{ct}|{norm_artists[0]}".encode("utf-8")).hexdigest()[:12]
        return f"canon_{digest}"
    return f"netease_{song_id}" if song_id is not None else "canon_unknown"


def extract_aliases(song):
    if not isinstance(song, dict):
        return []
    out, seen = [], set()
    for field in ("alia", "alias", "tns"):
        vals = song.get(field)
        if isinstance(vals, list):
            for item in vals:
                if isinstance(item, str) and item.strip():
                    clean = _sanitize_str(item, max_len=120)
                    if clean and clean.casefold() not in seen:
                        seen.add(clean.casefold())
                        out.append(clean)
    return out[:6]


def build_song_identity(core, song, *, song_id=None, stored_entity=None, versions=()):
    """Build unified song entity payload with honest ISRC/alias/version fields."""
    sid = song_id if song_id is not None else core._positive_int((song or {}).get("id"))
    summary = dict(core._song_summary(song or {}), id=sid)
    artist_list = [
        clean for raw in core._song_artist_names(song or {})
        if (clean := _sanitize_str(raw, max_len=80))
    ]
    if not artist_list and stored_entity and stored_entity.get("artist"):
        artist_list = [
            clean for a in str(stored_entity["artist"]).split(",")
            if (clean := _sanitize_str(a, max_len=80))
        ]
    title = _sanitize_str(summary.get("name") or (stored_entity.get("title") if stored_entity else "?") or "?", max_len=160) or "?"
    album = _sanitize_str(summary.get("album") or (stored_entity.get("album") if stored_entity else "?") or "?", max_len=160) or "?"
    duration_ms = (song or {}).get("dt") or (song or {}).get("duration")
    try:
        duration_ms = int(duration_ms) if duration_ms is not None else None
    except (TypeError, ValueError):
        duration_ms = None
    if duration_ms is not None and duration_ms <= 0:
        duration_ms = None
    if duration_ms is None and stored_entity:
        duration_ms = stored_entity.get("duration_ms")

    # NetEase /v3/song/detail does NOT expose ISRC; preserve only if explicitly stored from a verified source.
    isrc = (stored_entity.get("isrc") if stored_entity else None) or None
    aliases = extract_aliases(song)
    if stored_entity and stored_entity.get("aliases"):
        for a in stored_entity["aliases"]:
            clean_a = _sanitize_str(a, max_len=120)
            if clean_a and clean_a.casefold() not in {x.casefold() for x in aliases}:
                aliases.append(clean_a)
    origin_cover = (song or {}).get("originCoverType")
    origin_simple = (song or {}).get("originSongSimpleData")
    origin_song_id = core._positive_int(origin_simple.get("songId")) if isinstance(origin_simple, dict) else None
    version_tag = detect_version_tag(title, origin_cover_type=origin_cover)
    canon_id = compute_canonical_id(title, artist_list, song_id=sid, isrc=isrc)

    return {
        "id": sid,
        "canonical_id": canon_id,
        "title": title,
        "artist": ", ".join(artist_list) if artist_list else (_sanitize_str(summary.get("artists") or "?", max_len=160) or "?"),
        "artists": artist_list,
        "album": album,
        "duration_ms": duration_ms,
        "year": summary.get("year"),
        "isrc": isrc,
        "aliases": aliases,
        "version_tag": version_tag,
        "origin_song_id": origin_song_id,
        "versions": list(versions),
    }


_SOURCE_TRUST_TIER = {
    "dsp_measured": "high",
    "third_party_db": "medium_high",
    "netease_wiki": "medium",
    "inferred_from_tags": "low",
    "inferred_from_tags_and_bpm": "low",
    "inferred_from_metadata": "low",
    "llm_inferred": "unverified",
}


def _provenance_field(value, source, confidence, updated_at):
    if value is None or value == [] or value == "":
        return None
    return {
        "value": value,
        "source": source,
        "trust_tier": _SOURCE_TRUST_TIER.get(source, "low"),
        "confidence": round(float(confidence), 3),
        "updated_at": int(round(float(updated_at))),
    }


def extract_music_features(meta, song=None, *, now=None):
    """Build provenance-tagged music feature dict. Never fabricates measured DSP values."""
    ts = float(time.time() if now is None else now)
    meta = meta if isinstance(meta, dict) else {}
    song = song if isinstance(song, dict) else {}
    styles = list(meta.get("styles") or ())
    tags = list(meta.get("tags") or ())
    moods = [t for t in tags if t in _MOOD_TAGS]
    language = meta.get("language")
    bpm = meta.get("bpm") if isinstance(meta.get("bpm"), (int, float)) and 0 < meta.get("bpm") <= 400 else None
    title = str(song.get("name") or "")

    genre_primary = None
    subgenres = []
    for st in styles:
        if "-" in st:
            g, sub = st.split("-", 1)
            if not genre_primary and g.strip():
                genre_primary = g.strip()
            if sub.strip() and sub.strip() not in subgenres:
                subgenres.append(sub.strip())
        elif not genre_primary:
            genre_primary = st.strip()

    # 1. Provider-sourced fields (NetEase Music Encyclopedia).
    tempo_field = _provenance_field(int(round(bpm)), "netease_wiki", 0.88, ts) if bpm is not None else None
    genre_field = _provenance_field(genre_primary, "netease_wiki", 0.72, ts) if genre_primary else None
    subgenre_field = _provenance_field(subgenres, "netease_wiki", 0.68, ts) if subgenres else None
    mood_field = _provenance_field(moods, "netease_wiki", 0.70, ts) if moods else None
    language_field = _provenance_field(language, "netease_wiki", 0.85, ts) if language else None

    # 2. Transparent low-confidence tag/BPM heuristic inferences (NEVER disguised as audio analysis!).
    tags_lower = {t.casefold() for t in (*tags, *styles)}
    styles_lower = {s.casefold() for s in styles}
    style_fams = {s.split("-", 1)[0].split("/", 1)[0].strip().casefold() for s in styles if s}

    # Instrumentalness
    inst_field = None
    if language == "纯音乐" or "纯音乐" in tags_lower or "轻音乐" in style_fams or _INSTRUMENTAL_VARIANT_RE.search(title):
        inst_field = _provenance_field(0.90, "inferred_from_tags", 0.68, ts)
    elif language and any(v in language for v in _VOCAL_LANGUAGES):
        inst_field = _provenance_field(0.08, "inferred_from_tags", 0.55, ts)

    # Energy (only inferred if BPM or explicit energy/calm tag/style exists; else None!)
    energy_signals = []
    if bpm is not None:
        # Map 60..165 BPM smoothly into 0.2..0.9.
        energy_signals.append(max(0.15, min(0.92, (bpm - 50.0) / 120.0)))
    if _HIGH_ENERGY_TAGS.intersection(tags) or _HIGH_ENERGY_STYLES.intersection(styles_lower | style_fams):
        energy_signals.append(0.80)
    if _LOW_ENERGY_TAGS.intersection(tags) or _LOW_ENERGY_STYLES.intersection(styles_lower | style_fams):
        energy_signals.append(0.26)
    energy_field = None
    if energy_signals:
        val = round(sum(energy_signals) / len(energy_signals), 3)
        conf = 0.44 if (bpm is not None and len(energy_signals) >= 2) else 0.34
        energy_field = _provenance_field(val, "inferred_from_tags_and_bpm", conf, ts)

    # Valence (only inferred if explicit positive/negative mood tags exist; else None!)
    pos_hits = len(_POSITIVE_VALENCE_TAGS.intersection(tags))
    neg_hits = len(_NEGATIVE_VALENCE_TAGS.intersection(tags))
    valence_field = None
    if pos_hits or neg_hits:
        raw_v = 0.5 + 0.35 * ((pos_hits - neg_hits) / (pos_hits + neg_hits))
        conf = min(0.46, 0.32 + 0.06 * (pos_hits + neg_hits))
        valence_field = _provenance_field(round(max(0.1, min(0.9, raw_v)), 3), "inferred_from_tags", conf, ts)

    # Acousticness (only inferred if explicit acoustic vs electronic style/tag hints exist; else None!)
    haystack_text = " ".join((*styles, *tags, title)).casefold()
    ac_hit = any(_match_hint(haystack_text, h) for h in _ACOUSTIC_HINTS)
    el_hit = any(_match_hint(haystack_text, h) for h in _ELECTRONIC_HINTS)
    acoustic_field = None
    if ac_hit and not el_hit:
        acoustic_field = _provenance_field(0.75, "inferred_from_tags", 0.38, ts)
    elif el_hit and not ac_hit:
        acoustic_field = _provenance_field(0.18, "inferred_from_tags", 0.38, ts)
    elif ac_hit and el_hit:
        acoustic_field = _provenance_field(0.45, "inferred_from_tags", 0.28, ts)

    # Danceability (only inferred when groove style or dance-band BPM signal exists; else None!)
    dance_style_hit = any(_match_hint(haystack_text, d) for d in _DANCE_STYLES)
    dance_field = None
    if dance_style_hit or (bpm is not None and 94 <= bpm <= 132):
        score_d = 0.68 if (dance_style_hit and bpm is not None and 94 <= bpm <= 132) else (0.58 if dance_style_hit else 0.52)
        if _LOW_ENERGY_TAGS.intersection(tags) and not dance_style_hit:
            score_d -= 0.18
        dance_field = _provenance_field(
            round(max(0.15, min(0.88, score_d)), 3),
            "inferred_from_tags_and_bpm",
            0.38 if (dance_style_hit and bpm is not None) else 0.28,
            ts,
        )

    # Instrumentation hints (only if explicit instrument keywords exist)
    instruments = [label for label, kws in _INSTRUMENT_KEYWORDS if any(_match_hint(haystack_text, kw) for kw in kws)]
    instrumentation_field = _provenance_field(instruments, "inferred_from_metadata", 0.42, ts) if instruments else None

    return {
        "tempo": tempo_field,
        "energy": energy_field,
        "valence": valence_field,
        "danceability": dance_field,
        "acousticness": acoustic_field,
        "instrumentalness": inst_field,
        "loudness": None,  # NetEase does not provide calibrated LUFS loudness measurements.
        # Reserved perceptual acoustic slots — NEVER conflated with BPM or tag-inferred energy!
        "perceived_loudness": None,
        "arrangement_density": None,
        "dynamic_range": None,
        "timbral_intensity": None,
        "mood": mood_field,
        "genre": genre_field,
        "subgenre": subgenre_field,
        "language": language_field,
        "instrumentation": instrumentation_field,
    }


_COVERAGE_WEIGHTS = (
    ("netease_all_time", 0.25),
    ("netease_weekly", 0.15),
    ("liked_songs", 0.20),
    ("recent_plays", 0.12),
    ("owned_playlists", 0.15),
    ("local_host_history", 0.05),
)


def _normalize_search_coverage(search_coverage, *, has_history=True):
    if isinstance(search_coverage, dict):
        cov = {
            "netease_weekly": bool(search_coverage.get("netease_weekly")),
            "netease_all_time": bool(search_coverage.get("netease_all_time")),
            "liked_songs": bool(search_coverage.get("liked_songs")),
            "recent_plays": bool(search_coverage.get("recent_plays")),
            "owned_playlists": bool(search_coverage.get("owned_playlists")),
            "local_host_history": bool(search_coverage.get("local_host_history")),
            "external_players_visible": False,
        }
    elif has_history:
        cov = {
            "netease_weekly": True,
            "netease_all_time": True,
            "liked_songs": True,
            "recent_plays": True,
            "owned_playlists": False,
            "local_host_history": False,
            "external_players_visible": False,
        }
    else:
        cov = {
            "netease_weekly": False,
            "netease_all_time": False,
            "liked_songs": False,
            "recent_plays": False,
            "owned_playlists": False,
            "local_host_history": False,
            "external_players_visible": False,
        }
    searched = [key for key, _ in _COVERAGE_WEIGHTS if cov.get(key)]
    # Cap negative_match_confidence at 0.92 because external players are never observable!
    neg_conf = round(min(0.92, sum(w for key, w in _COVERAGE_WEIGHTS if cov.get(key))), 3)
    return cov, searched, neg_conf


def evaluate_listening_evidence(core, song, *, history_index, has_history=True, search_coverage=None):
    """Explainable multi-tier heard-status evaluation with rigorous positive vs negative confidence.

    Distinguishes exact_id, isrc_match, canonical_match, title_artist_match,
    version_match (e.g. live/remaster/instrumental vs studio), probable_match, unheard, and unknown.
    Never treats title-only coincidence across different artists as heard, and NEVER assigns
    match_confidence=1.0 to 'unheard' (reports match_confidence=None + bounded negative_match_confidence).
    """
    song_id = core._positive_int(song.get("id"))
    title = song.get("name") or "?"
    artists = core._song_artist_names(song)
    version_tag = detect_version_tag(title, origin_cover_type=song.get("originCoverType"))
    canon_t = canonical_title(title)
    norm_artists = [a for raw in artists if (a := canonical_artist(raw))]
    primary_artist = norm_artists[0] if norm_artists else ""
    aliases = [canonical_title(a) for a in extract_aliases(song) if canonical_title(a)]
    isrc = song.get("isrc")

    cov, searched_sources, base_neg_conf = _normalize_search_coverage(search_coverage, has_history=has_history)

    if not has_history or not searched_sources:
        return {
            "match_status": "unknown",
            "match_confidence": None,
            "negative_match_confidence": 0.0,
            "match_method": None,
            "matched_song_id": None,
            "matched_title": None,
            "matched_artist": None,
            "play_count": 0,
            "last_played_at": None,
            "liked": False,
            "in_user_playlists": [],
            "version_consistent": None,
            "search_coverage": cov,
            "searched_sources": searched_sources,
            "unresolved_match_candidates": [],
        }

    by_id = history_index.get("by_id") or {}
    by_isrc = history_index.get("by_isrc") or {}
    by_work = history_index.get("by_work") or {}
    by_alias = history_index.get("by_alias") or {}
    by_title = history_index.get("by_title") or {}

    def _pack(status, conf, method, rec, version_consistent):
        return {
            "match_status": status,
            "match_confidence": round(float(conf), 3),
            "negative_match_confidence": None,
            "match_method": method,
            "matched_song_id": rec["song_id"],
            "matched_title": rec.get("title"),
            "matched_artist": rec.get("artist"),
            "play_count": int(rec.get("play_count") or 0),
            "last_played_at": rec.get("last_played_at"),
            "liked": bool(rec.get("liked")),
            "in_user_playlists": list(rec.get("playlists") or ()),
            "version_consistent": version_consistent,
            "search_coverage": cov,
            "searched_sources": searched_sources,
            "unresolved_match_candidates": [],
        }

    # 1. Exact catalog ID match.
    if song_id is not None and song_id in by_id:
        return _pack("exact_id", 1.0, "catalog_song_id", by_id[song_id], True)

    # 2. ISRC match (when available).
    if isinstance(isrc, str) and isrc.strip() and isrc.strip().upper() in by_isrc:
        rec = by_isrc[isrc.strip().upper()]
        return _pack("isrc_match", 0.99, "isrc", rec, rec.get("version_tag") == version_tag)

    # 3. Canonical (normalized title + primary artist) match: distinguish same-version vs version_match!
    if canon_t and primary_artist and not (len(canon_t) == 1 and canon_t.isascii()):
        work_key = (canon_t, primary_artist)
        if work_key in by_work:
            rec = by_work[work_key]
            rec_ver = rec.get("version_tag", "studio")
            if rec_ver == version_tag:
                raw_same = (title.strip().casefold() == str(rec.get("title") or "").strip().casefold())
                if raw_same:
                    return _pack("title_artist_match", 0.95, "normalized_title_and_artist", rec, True)
                return _pack("canonical_match", 0.92, "canonical_title_and_artist", rec, True)
            # Different recording version (e.g. Live / Remaster / Acoustic / Instrumental vs Studio)
            return _pack("version_match", 0.84, f"same_work_different_version:{rec_ver}_vs_{version_tag}", rec, False)

        # 4. Alias + primary artist match (e.g. translated title vs original title by the SAME artist).
        for al in aliases:
            if (al, primary_artist) in by_work:
                rec = by_work[(al, primary_artist)]
                same_v = rec.get("version_tag", "studio") == version_tag
                return _pack("canonical_match" if same_v else "version_match", 0.86 if same_v else 0.78,
                             "alias_and_artist", rec, same_v)
        if work_key in by_alias:
            rec = by_alias[work_key]
            same_v = rec.get("version_tag", "studio") == version_tag
            return _pack("probable_match", 0.78, "history_alias_and_artist", rec, same_v)

        # 5. Secondary artist overlap with exact canonical title (e.g. collab credit order reversed).
        for other_art in norm_artists[1:]:
            if (canon_t, other_art) in by_work:
                rec = by_work[(canon_t, other_art)]
                same_v = rec.get("version_tag", "studio") == version_tag
                return _pack("probable_match", 0.76, "canonical_title_secondary_artist", rec, same_v)

    # Record same-title-different-artist entries transparently as unresolved (NEVER promoted to heard!).
    unresolved = []
    if canon_t and not (len(canon_t) == 1 and canon_t.isascii()):
        for rec in (by_title.get(canon_t) or ())[:3]:
            unresolved.append({
                "song_id": rec["song_id"],
                "title": rec.get("title"),
                "artist": rec.get("artist"),
                "reason": "same_title_different_artist",
            })
    neg_conf = round(max(0.05, base_neg_conf - (0.08 if unresolved else 0.0)), 3)

    return {
        "match_status": "unheard",
        "match_confidence": None,
        "negative_match_confidence": neg_conf,
        "match_method": None,
        "matched_song_id": None,
        "matched_title": None,
        "matched_artist": None,
        "play_count": 0,
        "last_played_at": None,
        "liked": False,
        "in_user_playlists": [],
        "version_consistent": None,
        "search_coverage": cov,
        "searched_sources": searched_sources,
        "unresolved_match_candidates": unresolved,
    }


def build_history_index(core, *, weekly_songs, weekly_counts, all_songs, all_counts,
                        recent_records, liked_ids, liked_details, owned_songs,
                        owned_song_playlists, local_listening_map=None):
    """Build unified lookup index powering explainable listening_evidence."""
    by_id = {}
    by_isrc = {}
    by_work = {}
    by_alias = {}
    by_title = {}
    liked_set = set(liked_ids or ())
    local_map = local_listening_map or {}

    def _ensure(sid):
        entry = by_id.get(sid)
        if entry is None:
            entry = {
                "song_id": sid,
                "title": None,
                "artist": None,
                "artists": [],
                "version_tag": "studio",
                "play_count": 0,
                "last_played_at": None,
                "liked": sid in liked_set,
                "playlists": [],
            }
            by_id[sid] = entry
        return entry

    def _merge_song(sid, song_obj, *, plays=0, last_at=None, liked=False, playlist_info=None):
        entry = _ensure(sid)
        if liked:
            entry["liked"] = True
        if plays:
            entry["play_count"] = max(entry["play_count"], int(plays))
        if last_at is not None:
            if entry["last_played_at"] is None or float(last_at) > entry["last_played_at"]:
                entry["last_played_at"] = round(float(last_at), 3)
        if playlist_info and playlist_info not in entry["playlists"]:
            entry["playlists"].append(playlist_info)
        if isinstance(song_obj, dict):
            isrc_val = song_obj.get("isrc")
            if isinstance(isrc_val, str) and isrc_val.strip():
                by_isrc.setdefault(isrc_val.strip().upper(), entry)
            name = song_obj.get("name")
            if name and (not entry["title"] or entry["title"] == "?"):
                entry["title"] = name
                entry["version_tag"] = detect_version_tag(name, origin_cover_type=song_obj.get("originCoverType"))
            arts = core._song_artist_names(song_obj)
            if arts and not entry["artists"]:
                entry["artists"] = arts
                entry["artist"] = ", ".join(arts)
            if entry["title"] and entry["artists"]:
                ct = canonical_title(entry["title"])
                norm_entry_arts = [ca for raw_a in entry["artists"][:3] if (ca := canonical_artist(raw_a))]
                if ct and norm_entry_arts and not (len(ct) == 1 and ct.isascii()):
                    for idx_a, ca in enumerate(norm_entry_arts):
                        prev = by_work.get((ct, ca))
                        if prev is None or (
                            idx_a == 0 and (
                                (prev["version_tag"] != "studio" and entry["version_tag"] == "studio")
                                or entry["play_count"] > prev["play_count"]
                            )
                        ):
                            by_work[(ct, ca)] = entry
                    bucket = by_title.setdefault(ct, [])
                    if all(b["song_id"] != entry["song_id"] for b in bucket) and len(bucket) < 5:
                        bucket.append(entry)
                    for al in extract_aliases(song_obj):
                        cal = canonical_title(al)
                        if cal:
                            for ca in norm_entry_arts:
                                by_alias.setdefault((cal, ca), entry)

    for sid, song in (weekly_songs or {}).items():
        _merge_song(sid, song, plays=weekly_counts.get(sid, 1))
    for sid, song in (all_songs or {}).items():
        _merge_song(sid, song, plays=all_counts.get(sid, 1))
    for record, song in (recent_records or [])[:100]:
        sid = core._positive_int(song.get("id"))
        if sid is not None:
            ts = event_timestamp(record) if isinstance(record, dict) else None
            _merge_song(sid, song, plays=1, last_at=ts)
    for sid in liked_set:
        _merge_song(sid, (liked_details or {}).get(sid), liked=True)
    for sid, song in (owned_songs or {}).items():
        pls = (owned_song_playlists or {}).get(sid) or ()
        for pl in pls:
            _merge_song(sid, song, playlist_info=pl)
        if not pls:
            _merge_song(sid, song)
    for sid, pls in (owned_song_playlists or {}).items():
        for pl in pls:
            _merge_song(sid, (owned_songs or {}).get(sid) or (liked_details or {}).get(sid), playlist_info=pl)
    local_ent_by_id = {}
    missing_local_meta = [
        sid for sid in local_map
        if sid not in (weekly_songs or {}) and sid not in (all_songs or {})
        and sid not in (liked_details or {}) and sid not in (owned_songs or {})
    ]
    state = getattr(core, "MUSIC_STATE", None)
    if missing_local_meta and state is not None and hasattr(state, "get_song_entities"):
        try:
            for sid_k, ent in state.get_song_entities(missing_local_meta[:500]).items():
                title_e = ent.get("title")
                art_e = ent.get("artist") or ""
                arts_e = [a.strip() for a in str(art_e).split(",") if a.strip() and a.strip() != "?"]
                if title_e and title_e != "?" and arts_e:
                    local_ent_by_id[int(sid_k)] = {
                        "id": int(sid_k),
                        "name": title_e,
                        "ar": [{"name": a} for a in arts_e],
                        "alia": ent.get("aliases") or [],
                    }
        except Exception:
            local_ent_by_id = {}
    for sid, (plays, last_at) in local_map.items():
        _merge_song(sid, local_ent_by_id.get(sid), plays=plays, last_at=last_at)

    return {"by_id": by_id, "by_isrc": by_isrc, "by_work": by_work, "by_alias": by_alias, "by_title": by_title}


def compute_candidate_relations(items, *, top_k=3, full_matrix=False):
    """Compute pairwise musical relations among candidates and return Top-K neighbors + cluster summary."""
    if not items:
        return {}, {
            "avg_pairwise_similarity": 0.0,
            "intra_list_diversity": None,
            "genre_clusters": {},
            "repeated_artists": {},
            "bridge_candidates": [],
        }

    def _feat_val(item, key):
        feats = item.get("music_features") or {}
        entry = feats.get(key)
        return entry["value"] if isinstance(entry, dict) and "value" in entry else None

    def _pair_rel(a, b):
        rels = []
        sim = 0.0
        a_arts = {x.casefold() for x in (a.get("artist_list") or ())}
        b_arts = {x.casefold() for x in (b.get("artist_list") or ())}
        if a_arts and b_arts and a_arts.intersection(b_arts):
            rels.append("same_artist")
            sim += 0.40
        a_alb = (a.get("album") or "").strip().casefold()
        b_alb = (b.get("album") or "").strip().casefold()
        if a_alb and a_alb != "?" and a_alb == b_alb:
            rels.append("same_album")
            sim += 0.25
        if a.get("canonical_id") and a.get("canonical_id") == b.get("canonical_id") and a["id"] != b["id"]:
            rels.append("recording_version")
            sim += 0.45

        a_styles = [s.casefold() for s in ((a.get("metadata") or {}).get("styles") or ())]
        b_styles = [s.casefold() for s in ((b.get("metadata") or {}).get("styles") or ())]
        a_fams = {s.split("-", 1)[0].split("/", 1)[0].strip() for s in a_styles if s}
        b_fams = {s.split("-", 1)[0].split("/", 1)[0].strip() for s in b_styles if s}
        if a_styles and b_styles and set(a_styles).intersection(b_styles):
            rels.append("same_subgenre")
            sim += 0.28
        elif a_fams and b_fams and a_fams.intersection(b_fams):
            rels.append("same_genre")
            sim += 0.16

        a_moods = set((a.get("metadata") or {}).get("moods") or ())
        b_moods = set((b.get("metadata") or {}).get("moods") or ())
        if a_moods and b_moods:
            jacc = len(a_moods & b_moods) / len(a_moods | b_moods)
            if jacc >= 0.25:
                rels.append("similar_mood")
                sim += 0.20 * jacc

        # Shared NetEase similar seed or direct similar link
        a_seeds = {ev.get("source_song_id") for ev in (a.get("retrieval_evidence") or ()) if ev.get("source_song_id")}
        b_seeds = {ev.get("source_song_id") for ev in (b.get("retrieval_evidence") or ()) if ev.get("source_song_id")}
        if (a_seeds and b_seeds and a_seeds.intersection(b_seeds)) or (a["id"] in b_seeds) or (b["id"] in a_seeds):
            rels.append("similar_song_link")
            sim += 0.24

        # Feature proximity (BPM / energy / valence when available)
        feat_sims = []
        ta, tb = _feat_val(a, "tempo"), _feat_val(b, "tempo")
        if isinstance(ta, (int, float)) and isinstance(tb, (int, float)):
            feat_sims.append(math.exp(-(((ta - tb) / 22.0) ** 2)))
        for fk in ("energy", "valence"):
            va, vb = _feat_val(a, fk), _feat_val(b, fk)
            if isinstance(va, (int, float)) and isinstance(vb, (int, float)):
                feat_sims.append(max(0.0, 1.0 - abs(va - vb)))
        if feat_sims:
            avg_f = sum(feat_sims) / len(feat_sims)
            if avg_f >= 0.72:
                rels.append("similar_features")
                sim += 0.16 * avg_f

        return round(min(1.0, sim), 3), rels

    neighbors_by_id = {}
    full_edges_by_id = {}
    all_sims = []
    n = len(items)
    for i in range(n):
        a = items[i]
        edges = []
        for j in range(n):
            if i == j:
                continue
            b = items[j]
            sim, rels = _pair_rel(a, b)
            if j > i:
                all_sims.append(sim)
            if rels and sim > 0.0:
                edges.append({
                    "song_id": b["id"],
                    "title": b.get("name") or b.get("title"),
                    "artist": b.get("artists") if isinstance(b.get("artists"), str) else ", ".join(b.get("artist_list") or ()),
                    "similarity": sim,
                    "relations": rels,
                })
        edges.sort(key=lambda e: (-e["similarity"], e["song_id"]))
        full_edges_by_id[a["id"]] = edges
        neighbors_by_id[a["id"]] = edges if full_matrix else edges[:top_k]

    # Summarize artist concentration, genre clusters, and bridge pairs (verified anchor -> adjacent discovery).
    genre_clusters = Counter()
    artist_concentration = Counter()
    tier_by_id = {item["id"]: item.get("tier", "adjacent") for item in items}
    bridges = []
    for item in items:
        styles = (item.get("metadata") or {}).get("styles") or ()
        if styles:
            genre_clusters[styles[0].split("-", 1)[0].strip()] += 1
        if item.get("artist_list"):
            artist_concentration[item["artist_list"][0]] += 1
        if item.get("tier") == "verified":
            for nb in full_edges_by_id.get(item["id"], []):
                if tier_by_id.get(nb["song_id"]) == "adjacent" and nb["similarity"] >= 0.25:
                    bridges.append({
                        "anchor_song_id": item["id"],
                        "anchor_title": item.get("name"),
                        "adjacent_song_id": nb["song_id"],
                        "adjacent_title": nb["title"],
                        "similarity": nb["similarity"],
                        "via": nb["relations"],
                    })
                    break

    avg_sim = round(sum(all_sims) / len(all_sims), 4) if all_sims else 0.0
    ild = round(max(0.0, 1.0 - avg_sim), 4) if n >= 2 else None
    summary = {
        "avg_pairwise_similarity": avg_sim,
        "intra_list_diversity": ild,
        "genre_clusters": dict(genre_clusters.most_common(8)),
        "repeated_artists": {k: v for k, v in artist_concentration.items() if v > 1},
        "bridge_candidates": bridges[:6],
    }
    return neighbors_by_id, summary


def analyze_listening_sessions(raw_events, metadata_by_id, *, gap_seconds=1800.0, owner=None):
    """Group chronological playback events into sessions without fabricating missing durations.

    Each input event dict should contain:
      song_id, title, artists, event_timestamp, track_duration_ms (optional),
      actual_play_duration_sec (float if measured, else None), source ('mcp_host_measured'|'netease_recent_snapshot'),
      playback_context (optional).
    """
    valid = [e for e in (raw_events or ()) if isinstance(e.get("event_timestamp"), (int, float))]
    if not valid:
        return []
    valid.sort(key=lambda e: (float(e["event_timestamp"]), int(e["song_id"])))

    # Deduplicate overlapping measured + snapshot events from different sources for the same song within 90s (prefer measured!).
    # Preserve consecutive same-source events (e.g., a 10s local skip followed by a 180s local replay).
    merged = []
    for ev in valid:
        if merged:
            prev = merged[-1]
            if (
                prev["song_id"] == ev["song_id"]
                and prev.get("source") != ev.get("source")
                and abs(ev["event_timestamp"] - prev["event_timestamp"]) <= 90.0
            ):
                if prev.get("actual_play_duration_sec") is None and ev.get("actual_play_duration_sec") is not None:
                    merged[-1] = ev
                continue
        merged.append(ev)

    groups = []
    current = [merged[0]]
    for ev in merged[1:]:
        if (ev["event_timestamp"] - current[-1]["event_timestamp"]) <= gap_seconds:
            current.append(ev)
        else:
            groups.append(current)
            current = [ev]
    groups.append(current)

    owner_prefix = f"{owner}:" if owner is not None and str(owner) != "" else ""
    sessions = []
    for grp in groups:
        start_ts = float(grp[0]["event_timestamp"])
        end_ts = float(grp[-1]["event_timestamp"])
        sess_hash = hashlib.sha256(
            f"{owner_prefix}{int(start_ts)}:{grp[0]['song_id']}".encode("utf-8")
        ).hexdigest()[:12]
        session_id = f"sess_{sess_hash}"

        song_counts = Counter(ev["song_id"] for ev in grp)
        enriched_events = []
        style_seq = []
        mood_counter = Counter()
        measured_cnt = 0

        for idx, ev in enumerate(grp):
            sid = ev["song_id"]
            dur_ms = ev.get("track_duration_ms")
            actual_sec = ev.get("actual_play_duration_sec")
            completion_ratio = None
            skip_status = "unknown"
            if actual_sec is not None:
                measured_cnt += 1
                if isinstance(dur_ms, (int, float)) and dur_ms > 0:
                    completion_ratio = round(min(1.5, float(actual_sec) / (float(dur_ms) / 1000.0)), 3)
                if actual_sec < 20.0 and (completion_ratio is None or completion_ratio < 0.2):
                    skip_status = "early_skip"
                elif actual_sec >= 90.0 or (completion_ratio is not None and completion_ratio >= 0.75):
                    skip_status = "completed"
                else:
                    skip_status = "partial"
            next_gap = (
                round(float(grp[idx + 1]["event_timestamp"]) - float(ev["event_timestamp"]), 1)
                if idx + 1 < len(grp) else None
            )
            meta = metadata_by_id.get(sid, {})
            styles = list(meta.get("styles") or ())
            if styles:
                style_seq.append(styles[0].split("-", 1)[0].strip())
            for tag in (meta.get("tags") or ()):
                if tag in _MOOD_TAGS:
                    mood_counter[tag] += 1
            enriched_events.append({
                "song_id": sid,
                "title": ev.get("title") or "?",
                "artists": ev.get("artists") or [],
                "event_timestamp": round(float(ev["event_timestamp"]), 3),
                "session_id": session_id,
                "track_duration_ms": dur_ms,
                "actual_play_duration": round(float(actual_sec), 2) if actual_sec is not None else None,
                "completion_ratio": completion_ratio,
                "repeat_count": song_counts[sid],
                "next_track_gap": next_gap,
                "skip_status": skip_status,
                "playback_context": ev.get("playback_context"),
                "source": ev.get("source", "netease_recent_snapshot"),
                "styles": styles,
            })

        style_counts = Counter(style_seq)
        dominant_styles = [s for s, _ in style_counts.most_common(3)]

        # Detect in-session style shift when >= 4 metadata-bearing tracks split cleanly across two halves.
        transition = None
        if len(style_seq) >= 4:
            mid = len(style_seq) // 2
            first_top = Counter(style_seq[:mid]).most_common(1)[0]
            second_top = Counter(style_seq[mid:]).most_common(1)[0]
            if first_top[0] != second_top[0] and first_top[1] >= 2 and second_top[1] >= 2:
                transition = {
                    "detected": True,
                    "from_style": first_top[0],
                    "to_style": second_top[0],
                    "confidence": round(min(0.85, 0.45 + 0.10 * min(first_top[1], second_top[1])), 2),
                }

        # Conservative session context classification (never guess "studying" solely from timestamp!).
        context_label = "insufficient_evidence"
        context_conf = 0.15
        if len(grp) >= 3 and dominant_styles:
            top_share = style_counts[dominant_styles[0]] / max(1, len(style_seq))
            top_mood = mood_counter.most_common(1)[0][0] if mood_counter else None
            if transition:
                context_label = f"style_shift:{transition['from_style']}->{transition['to_style']}"
                context_conf = transition["confidence"]
            elif top_share >= 0.65:
                context_label = f"focused_{dominant_styles[0]}" + (f"_{top_mood}" if top_mood else "")
                context_conf = round(min(0.82, 0.38 + 0.30 * top_share + 0.04 * min(len(style_seq), 5)), 2)
            else:
                context_label = f"mixed_listening" + (f"_{top_mood}" if top_mood else "")
                context_conf = round(min(0.65, 0.30 + 0.04 * min(len(grp), 6)), 2)

        sessions.append({
            "session_id": session_id,
            "started_at": round(start_ts, 3),
            "ended_at": round(end_ts, 3),
            "duration_seconds": round(max(0.0, end_ts - start_ts), 1),
            "track_count": len(grp),
            "measured_count": measured_cnt,
            "unique_songs": len(song_counts),
            "repeated_songs": [sid for sid, cnt in song_counts.items() if cnt > 1],
            "dominant_styles": dominant_styles,
            "top_moods": [m for m, _ in mood_counter.most_common(3)],
            "style_transition": transition,
            "context_label": context_label,
            "context_confidence": context_conf,
            "events": enriched_events,
        })

    # Return newest sessions first.
    sessions.reverse()
    return sessions
