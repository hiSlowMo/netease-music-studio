"""Song sketch extension (optional; SKETCH_ENABLED=true). One tool, song_sketch: fetch a song's
audio into memory, measure key, tempo, energy arc, brightness and quiet stretches, return a
few lines of text, and drop the audio. Needs numpy and miniaudio (pip install numpy miniaudio);
without them the tool is simply not listed.

Nothing is written to disk and nothing is cached: each call holds one song in memory while it
is measured, and only one song is measured at a time.
"""
import gc
import json
import logging
import threading
import time
import urllib.request

logger = logging.getLogger('netease-mcp')

MAX_AUDIO_BYTES = 25 * 1024 * 1024
MAX_DOWNLOAD_SECONDS = 45.0
MAX_DURATION_S = 900
STATE = {}
_busy = threading.Lock()

TOOL = {
    "name": "song_sketch",
    "description": ("Listen to a song's audio once and sketch how it is built: key (major/minor), tempo, "
                    "energy arc across the song, brighter or darker sound, quiet stretches, plus NetEase's own "
                    "style/tag/BPM/chorus notes. Takes a few seconds; one song at a time."),
    "inputSchema": {"type": "object", "properties": {"song_id": {"type": "integer", "description": "Song ID"}},
                    "required": ["song_id"]},
    "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
}


def _audio_url(core, song_id):
    r = core.netease_weapi('/song/enhance/player/url/v1',
                           {'ids': json.dumps([int(song_id)]), 'level': 'standard', 'encodeType': 'mp3'})
    item = ((r or {}).get('data') or [{}])[0] if isinstance(r, dict) else {}
    return item.get('url'), bool(item.get('freeTrialInfo'))


def _download(url, core=None):
    req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0', 'Referer': 'https://music.163.com/'})
    if core is not None and hasattr(core, '_media_urlopen'):
        opener = core._media_urlopen
    elif core is not None and getattr(core, 'ALLOW_PRIVATE_MEDIA', False):
        opener = urllib.request.urlopen
    else:
        raise ValueError('secure media opener required')
    deadline = time.monotonic() + MAX_DOWNLOAD_SECONDS
    chunks = bytearray()
    with opener(req, timeout=20) as resp:
        raw_len = resp.headers.get('Content-Length') if getattr(resp, 'headers', None) else None
        if raw_len:
            try:
                if int(raw_len) > MAX_AUDIO_BYTES:
                    raise ValueError('audio larger than expected')
            except ValueError as exc:
                if 'larger than expected' in str(exc):
                    raise
        while True:
            if time.monotonic() > deadline:
                raise TimeoutError('audio download timed out')
            piece = resp.read(65536)
            if not piece:
                break
            chunks.extend(piece)
            if len(chunks) > MAX_AUDIO_BYTES:
                raise ValueError('audio larger than expected')
    return bytes(chunks)


def _netease_notes(core, song_id):
    try:
        from together.songinfo import describe, parse_chorus, parse_wiki
        info = parse_wiki(core.netease_eapi('/api/song/play/about/block/page', {'songId': str(song_id)}))
        chorus = parse_chorus(core.netease_eapi('/api/song/chorus', {'ids': json.dumps([str(song_id)])}), song_id)
        if chorus:
            info['chorus'] = chorus
        return describe(info)
    except Exception:
        return None


def _title(core, song_id):
    try:
        r = core.netease_request('/api/v3/song/detail', data={'c': json.dumps([{'id': int(song_id)}])})
        s = (r.get('songs') or [{}])[0]
        from together.api import _clean   # drops invisible direction marks NetEase leaves in names
        artists = ' / '.join(_clean(a.get('name')) or '?' for a in s.get('ar') or [])
        return f"《{_clean(s.get('name'))}》— {artists}" if s.get('name') else None
    except Exception:
        return None


def song_sketch(params):
    core, np, miniaudio = STATE['core'], STATE['np'], STATE['miniaudio']
    raw_song_id = params.get('song_id')
    if raw_song_id in (None, ''):
        return {"error": "song_id required"}
    song_id = core._positive_song_id(raw_song_id)
    if song_id is None:
        return {"error": "song_id must be a positive integer"}
    if not _busy.acquire(blocking=False):
        return {"error": "正在听另一首，等几秒再试"}
    try:
        url, trial = _audio_url(core, song_id)
        if not url:
            return {"error": "拿不到这首歌的音频（可能需要会员、已下架或地区限制）", "song_id": song_id}
        from .analysis import SAMPLE_RATE, analyse, describe
        # title and NetEase's notes are fetched while the audio downloads
        side = {}
        helper = threading.Thread(target=lambda: side.update(song=_title(core, song_id), notes=_netease_notes(core, song_id)),
                                  daemon=True)
        helper.start()
        data = _download(url, core)
        decoded = miniaudio.decode(data, output_format=miniaudio.SampleFormat.FLOAT32,
                                   nchannels=1, sample_rate=SAMPLE_RATE)
        del data
        raw_samples = np.frombuffer(decoded.samples, dtype=np.float32)
        samples = np.array(raw_samples[:MAX_DURATION_S * SAMPLE_RATE], dtype=np.float32, copy=True)
        del raw_samples, decoded
        result = analyse(samples, SAMPLE_RATE)
        del samples
        helper.join(timeout=20)
        out = {"song": side.get('song'), "sketch": describe(result, trial)}
        if side.get('notes'):
            out["netease"] = side['notes']
        return out
    except Exception as e:
        logger.warning("song_sketch failed for %s: %s", song_id, type(e).__name__)
        return {"error": f"这首没听成（{type(e).__name__}）", "song_id": song_id}
    finally:
        gc.collect()
        _busy.release()


def setup(core):
    """Called by the core server when SKETCH_ENABLED is on."""
    try:
        import numpy
        import miniaudio
    except ImportError as e:
        logger.warning("Song sketch: %s is not installed (pip install numpy miniaudio); song_sketch not listed", e.name)
        return False
    STATE.update(core=core, np=numpy, miniaudio=miniaudio)
    core.TOOLS.append(TOOL)
    core.TOOL_DISPATCH['song_sketch'] = song_sketch
    return True
