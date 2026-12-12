"""Control the official Mac app through Orpheus and read its Now Playing state."""

import base64
import json
import os
import re
import stat
import subprocess
import sys
import threading
import time
import unicodedata
from pathlib import Path

from music_metadata import catalog_id, playback_track
from playback import PlaybackError

_BUNDLE_ID = "com.netease.163music"
_TARGET = {"target": "macos", "output": "mcp_host_mac", "backend": "netease_app",
           "application": "NetEase Music"}
_DISPATCH_NOTE = "macOS accepted the request, but the NetEase app did not confirm its effect."
_QUEUE_PATH = Path("Documents/storage/file_storage/webdata/file/playingList")
_QUEUE_MAX_BYTES = 8 * 1024 * 1024
_NOW_PLAYING_SCRIPT = """
ObjC.import('Foundation');
ObjC.import('AppKit');
function run() {
    const bundle = 'com.netease.163music';
    const running = $.NSRunningApplication.runningApplicationsWithBundleIdentifier(bundle).count > 0;
    const result = {running};
    if (!running) return JSON.stringify(result);
    try {
        $.NSBundle.bundleWithPath('/System/Library/PrivateFrameworks/MediaRemote.framework').load;
        const request = $.NSClassFromString('MRNowPlayingRequest');
        const isNetEase = () => {
            const path = request.localNowPlayingPlayerPath;
            return path && !path.isNil() && ObjC.unwrap(path.client.bundleIdentifier) === bundle;
        };
        if (!isNetEase()) return JSON.stringify(result);
        const item = request.localNowPlayingItem;
        if (!item || item.isNil() || !isNetEase()) return JSON.stringify(result);
        const info = item.nowPlayingInfo;
        const fields = {Title: 'title', Artist: 'artist', Album: 'album',
                        PlaybackRate: 'rate', Duration: 'duration_seconds'};
        const sample = {};
        for (const [suffix, key] of Object.entries(fields)) {
            const value = info.objectForKey('kMRMediaRemoteNowPlayingInfo' + suffix);
            if (value && !value.isNil()) sample[key] = ObjC.unwrap(value);
        }
        sample.position_seconds = item.metadata.calculatedPlaybackPosition;
        if (isNetEase()) Object.assign(result, sample);
    } catch (error) {}
    return JSON.stringify(result);
}
"""


def _require_mac():
    if sys.platform != "darwin":
        raise PlaybackError("The macOS target requires the MCP server to run on the Mac with NetEase Music.")


def _open_mac(payload, *, background=False):
    _require_mac()
    encoded = base64.b64encode(json.dumps(payload, separators=(",", ":")).encode()).decode("ascii")
    command = ["/usr/bin/open", *(["-g"] if background else []), "-b", _BUNDLE_ID, "orpheus://" + encoded]
    try:
        subprocess.run(command, check=True, timeout=8, env={}, stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise PlaybackError("The Mac did not confirm dispatch. Check NetEase Music before retrying.") from None
    except (OSError, subprocess.CalledProcessError):
        raise PlaybackError(
            "Could not open NetEase Music. Install the official Mac app and run MCP in the signed-in desktop session."
        ) from None


def open_mac_song(song_id):
    _require_mac()
    if type(song_id) is not int or catalog_id(song_id) is None:
        raise PlaybackError("song_id must be a positive integer")
    _open_mac({"type": "song", "id": song_id, "cmd": "play"})


def _read_now_playing():
    try:
        process = subprocess.run(["/usr/bin/osascript", "-l", "JavaScript", "-"],
                                 input=_NOW_PLAYING_SCRIPT, text=True, capture_output=True,
                                 check=True, timeout=2, env={})
        value = json.loads(process.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        return {}
    if not isinstance(value, dict):
        return {}
    result = {}
    if type(value.get("running")) is bool:
        result["running"] = value["running"]
    if not result.get("running"):
        return result
    for field in ("title", "artist", "album"):
        text = value.get(field)
        if isinstance(text, str) and text.strip():
            result[field] = text[:512]
    for field in ("rate", "duration_seconds", "position_seconds"):
        number = value.get(field)
        if type(number) in (int, float) and 0 <= number <= 86400:
            result[field] = number
    if "duration_seconds" in result and "position_seconds" in result:
        result["position_seconds"] = min(result["position_seconds"], result["duration_seconds"])
    return result


def _read_queue():
    path = Path.home() / "Library" / "Application Support" / _BUNDLE_ID / _QUEUE_PATH
    try:
        def open_snapshot(filename, flags):
            return os.open(filename, flags | os.O_NOFOLLOW | os.O_NONBLOCK)

        with open(path, "rb", opener=open_snapshot) as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > _QUEUE_MAX_BYTES:
                return None
            data = source.read(_QUEUE_MAX_BYTES + 1)
        if len(data) > _QUEUE_MAX_BYTES:
            return None
        document = json.loads(data)
    except (OSError, ValueError, RecursionError):
        return None
    rows = document.get("list") if isinstance(document, dict) else None
    if not isinstance(rows, list) or len(rows) > 4000:
        return None
    tracks = []
    for row in rows:
        song = row.get("track") if isinstance(row, dict) else None
        track = playback_track(song) if isinstance(song, dict) else {}
        tracks.append(track or {"title": None})
    return tracks


_ARTIST_SPLIT_RE = re.compile(r"\s*(?:,|/|、|;|\s+&\s+)\s*")


def _track_key(value):
    return (" ".join(unicodedata.normalize("NFKC", value).casefold().split())
            if isinstance(value, str) else "")


def _artist_key(value):
    norm = _track_key(value)
    if not norm:
        return ""
    tokens = [part for part in _ARTIST_SPLIT_RE.split(norm) if part]
    if len(tokens) <= 1:
        return norm
    return " / ".join(sorted(dict.fromkeys(tokens)))


def _field_key(field, value):
    return _artist_key(value) if field == "artist" else _track_key(value)


def _same_track(first, second):
    if not isinstance(first, dict) or not isinstance(second, dict):
        return False
    title = _track_key(first.get("title"))
    if not title or title != _track_key(second.get("title")):
        return False
    matching = False
    for field in ("artist", "album"):
        left, right = _field_key(field, first.get(field)), _field_key(field, second.get(field))
        if left and right:
            if left != right:
                return False
            matching = True
    left, right = first.get("duration_seconds"), second.get("duration_seconds")
    return matching and (left is None or right is None or abs(left - right) <= 2)


def _observed_track_change(before, after):
    for field in ("title", "artist", "album"):
        left, right = _field_key(field, before.get(field)), _field_key(field, after.get(field))
        if left and right and left != right:
            return True
    return False


def _sample_status(sample):
    if sample.get("running") is False:
        return "idle"
    if "title" not in sample or "rate" not in sample:
        return "unavailable"
    return "paused" if sample["rate"] == 0 else "playing"


def _queue_match(sample, tracks):
    return [(index, track) for index, track in enumerate(tracks or []) if _same_track(track, sample)]


def _pack(sample, tracks):
    status = _sample_status(sample)
    track = None
    matches = _queue_match(sample, tracks)
    if "title" in sample:
        track = {field: sample[field] for field in ("title", "artist", "album", "duration_seconds")
                 if field in sample}
        matched_ids = {item.get("song_id") for _, item in matches}
        if len(matched_ids) == 1 and None not in matched_ids:
            track.update(matches[0][1])
    result = {**_TARGET, "status": status, "track": track, "position_seconds": sample.get("position_seconds"),
              "duration_seconds": sample.get("duration_seconds"), "playback_verified": status != "unavailable"}
    if tracks is not None:
        result.update(queue_size=len(tracks), current_index=matches[0][0] if len(matches) == 1 else None)
    if status == "unavailable":
        result["note"] = "NetEase Music is not reporting the Mac's Now Playing state. No other app was queried."
    return result


def _wait_for(predicate, seconds):
    deadline = time.monotonic() + seconds
    while True:
        sample = _read_now_playing()
        if predicate(sample):
            return sample
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.15)


def _receipt(**fields):
    return {**_TARGET, "status": "dispatched", "playback_verified": False, "note": _DISPATCH_NOTE, **fields}


class NetEaseMacPlayer:
    """Serialize app-local commands and separate dispatch receipts from observed effects."""

    def __init__(self):
        self.lock = threading.RLock()

    def play(self, track):
        with self.lock:
            open_mac_song(track["song_id"])
            if not track.get("title"):
                return _receipt(track=track)
            sample = _wait_for(lambda item: _sample_status(item) == "playing" and _same_track(track, item), 3)
            if sample:
                tracks = _read_queue()
                result = _pack(sample, tracks)
                if result["track"].get("song_id") == track["song_id"]:
                    result["track"] = {**track, **result["track"]}
                    return result
                if not _queue_match(sample, tracks) and all(
                    _field_key(field, track.get(field))
                    and _field_key(field, track[field]) == _field_key(field, sample.get(field))
                    for field in ("artist", "album")
                ):
                    result["track"] = {**track, **result["track"]}
                    return dict(result, match_basis="now_playing_metadata")
            return _receipt(track=track)

    def state(self):
        _require_mac()
        with self.lock:
            sample = _read_now_playing()
            return _pack(sample, _read_queue() if sample.get("running") else None)

    def queue_state(self, offset, limit):
        _require_mac()
        with self.lock:
            sample = _read_now_playing()
            if not sample.get("running"):
                raise PlaybackError("Open NetEase Music on the Mac before reading its playback queue.")
            tracks = _read_queue()
            if tracks is None:
                raise PlaybackError("This version of NetEase Music has not provided a readable queue snapshot.")
            matches = _queue_match(sample, tracks)
            return {**_TARGET, "queue": tracks[offset:offset + limit], "queue_size": len(tracks),
                    "current_index": matches[0][0] if len(matches) == 1 else None, "offset": offset,
                    "next_offset": offset + limit if offset + limit < len(tracks) else None,
                    "queue_source": "netease_app_snapshot", "order": "app_display"}

    def control(self, command, value=None):
        _require_mac()
        with self.lock:
            before = _read_now_playing()
            if not before.get("running"):
                raise PlaybackError("Open NetEase Music on the Mac before sending playback controls.")
            if command == "stop":
                return self._stop(before)
            if command == "volume" and type(value) in (int, float) and 0 <= value <= 100:
                _open_mac({"cmd": "volume", "value": round(value)}, background=True)
                return _receipt(requested_volume=round(value))
            if command == "mode" and value in ("order", "single", "cycle", "random"):
                _open_mac({"cmd": "mode", "value": value}, background=True)
                return _receipt(requested_mode=value)
            if command == "seek" and type(value) in (int, float) and 0 <= value <= 86400:
                return self._seek(before, value)
            if command in ("pause", "resume"):
                return self._pause(before, command)
            if command in ("next", "previous"):
                _open_mac({"cmd": command}, background=True)
                sample = _wait_for(lambda item: "title" in before and _sample_status(item) == "playing"
                                   and _observed_track_change(before, item), 2)
                return _pack(sample, _read_queue()) if sample else _receipt()
            raise PlaybackError("Unsupported NetEase Music app playback command.")

    def _pause(self, before, command):
        status = "paused" if command == "pause" else "playing"
        if _sample_status(before) == status:
            return _pack(before, _read_queue())
        _open_mac({"cmd": command}, background=True)
        sample = _wait_for(lambda item: _sample_status(item) == status
                           and ("title" not in before or _same_track(before, item)), 2)
        return _pack(sample, _read_queue()) if sample else _receipt()

    def _seek(self, before, value):
        duration = before.get("duration_seconds")
        if duration is not None and value >= duration:
            raise PlaybackError("position_seconds must be before the end of the song.")
        _open_mac({"cmd": "seek", "value": value}, background=True)
        started = time.monotonic()

        def reached(sample):
            position = sample.get("position_seconds")
            status = _sample_status(sample)
            elapsed = time.monotonic() - started if status == "playing" else 0
            return (status in ("playing", "paused") and _same_track(before, sample) and position is not None
                    and value - 0.5 <= position <= value + 0.5 + elapsed)

        sample = _wait_for(reached, 2)
        result = _pack(sample, _read_queue()) if sample else _receipt()
        return dict(result, requested_position_seconds=value)

    def _stop(self, before):
        paused = self._pause(before, "pause")
        if paused["status"] != "paused":
            return dict(paused, note="Pause could not be confirmed, so the app was not rewound.")
        sample = _read_now_playing()
        if _sample_status(sample) != "paused" or not paused.get("track") or not _same_track(paused["track"], sample):
            return _receipt(note="The NetEase app changed state before it could be rewound.")
        return dict(self._seek(sample, 0), stop_behavior="pause_and_rewind")
