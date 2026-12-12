"""Audio playback on the MCP host through a private mpv IPC connection."""

import json
import math
import os
import random
import selectors
import shutil
import socket
import subprocess
import threading
import time
import uuid
from collections import deque


class PlaybackError(Exception):
    """An error safe to expose to an MCP caller."""


class Mpv:
    """Own an mpv process and its inherited Unix socket. Never accept raw IPC commands."""

    def __init__(self, executable, audio_output=""):
        command = shutil.which(executable)
        if not command:
            raise PlaybackError("mpv is unavailable. Install mpv on the MCP server or set MCP_PLAYER_MPV.")
        if os.name != "posix":
            raise PlaybackError("Host playback requires mpv on macOS or Linux.")
        self.socket, child = socket.socketpair()
        self.events = deque(maxlen=64)
        self.buffer = bytearray()
        self.serial = 0
        args = [
            command, "--no-config", "--no-terminal", "--no-video", "--no-ytdl",
            "--no-load-scripts", "--autoload-files=no", "--access-references=no",
            "--input-media-keys=no", "--idle=yes", "--pause=yes", "--volume-max=100",
            "--network-timeout=12", f"--input-ipc-client=fd://{child.fileno()}",
        ]
        if audio_output:
            args.append(f"--ao={audio_output}")
        env = {key: value for key, value in os.environ.items()
               if not key.startswith(("NETEASE_", "MCP_", "TOGETHER_", "COMPANION_"))
               and not key.lower().endswith("_proxy")}
        try:
            self.process = subprocess.Popen(
                args, pass_fds=(child.fileno(),), env=env, stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except (OSError, ValueError):
            self.socket.close()
            raise PlaybackError("Could not start mpv on the MCP server.") from None
        finally:
            child.close()
        self.socket.settimeout(3)
        self._selector = selectors.DefaultSelector()
        self._selector.register(self.socket, selectors.EVENT_READ)

    def close(self):
        try:
            self._selector.close()
        except Exception:
            pass
        self.socket.close()
        try:
            self.process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()

    def _message(self, deadline):
        while (newline := self.buffer.find(b"\n")) < 0:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not self._selector.select(remaining):
                raise TimeoutError
            chunk = self.socket.recv(8192)
            if not chunk or len(self.buffer) > 1 << 18:
                raise OSError
            self.buffer.extend(chunk)
        raw = self.buffer[:newline]
        del self.buffer[:newline + 1]
        return json.loads(raw)

    def command(self, *args, optional=False):
        self.serial += 1
        deadline = time.monotonic() + 4
        try:
            message = {"command": args, "request_id": self.serial}
            self.socket.sendall(json.dumps(message).encode() + b"\n")
            while True:
                reply = self._message(deadline)
                if reply.get("request_id") == self.serial:
                    break
                if "event" in reply:
                    self.events.append(reply)
        except (OSError, ValueError):
            raise PlaybackError("mpv did not respond. Try starting playback again.") from None
        if reply.get("error") == "success":
            return reply.get("data")
        if optional and reply.get("error") == "property unavailable":
            return None
        raise PlaybackError(f"mpv rejected the {args[0]} command.")

    def get(self, name, *, optional=False):
        return self.command("get_property", name, optional=optional)

    def load(self, source, *, start_paused=False):
        self.command("set_property", "pause", True)
        self.events.clear()
        reply = self.command("loadfile", source, "replace")
        entry_id = reply.get("playlist_entry_id") if isinstance(reply, dict) else None
        deadline = time.monotonic() + 22
        try:
            while True:
                event = self.events.popleft() if self.events else self._message(deadline)
                if event.get("event") == "file-loaded":
                    break
                if (event.get("event") == "end-file"
                        and event.get("playlist_entry_id") == entry_id
                        and event.get("reason") != "stop"):
                    raise PlaybackError("mpv could not load audio for this song.")
        except (OSError, ValueError):
            raise PlaybackError("mpv timed out while loading audio.") from None
        deadline = time.monotonic() + 3
        while not self.get("audio-out-params", optional=True):
            if self.get("idle-active") or time.monotonic() >= deadline:
                raise PlaybackError("mpv could not initialize a host audio output for this song.")
            time.sleep(0.05)
        if not start_paused:
            self.command("set_property", "pause", False)

    def state(self):
        volume = self.get("volume")
        if self.get("idle-active"):
            ended = next((event for event in reversed(self.events)
                          if event.get("event") == "end-file"), {})
            return {"status": "idle", "volume": volume, "end_reason": ended.get("reason")}
        paused = self.get("pause")
        seeking = self.get("seeking", optional=True)
        buffering = self.get("paused-for-cache", optional=True)
        return {
            "status": "paused" if paused else "buffering" if seeking or buffering else "playing",
            "position_seconds": self.get("time-pos", optional=True),
            "duration_seconds": self.get("duration", optional=True),
            "volume": volume,
        }


class HostPlayer:
    """Serialize tool and end-of-track transitions around one actual audio process."""

    def __init__(self, source_for, generation_for, *, executable="mpv", audio_output="", record=None):
        self.source_for = source_for
        self.generation_for = generation_for
        self.executable = executable
        self.audio_output = audio_output
        self.record = record
        self.lock = threading.RLock()
        self.closed = threading.Event()
        self.worker = None
        self.backend = None
        self.queue = []
        self.order = []
        self.cursor = -1
        self.generation = generation_for()
        self.owner = None
        self.volume = 70
        self.repeat = "off"
        self.shuffle = False
        self.active = False
        self.status = "idle"
        self.error = None
        self.session = None
        self._op_seq = 0

    def _close_backend(self):
        if self.backend:
            self.backend.close()
            self.backend = None
        self.active = False
        self.session = None

    def close(self):
        self.closed.set()
        with self.lock:
            self._op_seq += 1
            try:
                self._capture(flush=True)
            except PlaybackError:
                pass
            self._close_backend()
        if self.worker and self.worker is not threading.current_thread():
            self.worker.join(timeout=2)

    def _check_account(self):
        generation = self.generation_for()
        if generation != self.generation:
            self._op_seq += 1
            self._close_backend()
            self.generation = generation
            self.owner = None
            self.queue.clear()
            self.order.clear()
            self.cursor = -1
            self.status = "idle"
            self.error = None

    def _fail(self, error):
        self._close_backend()
        self.status = "error"
        self.error = str(error)
        return {"error": self.error, "status": self.status}

    def _prepare_transition(self):
        try:
            self._capture(flush=True)
        except PlaybackError:
            self._close_backend()
        if self.backend and self.active:
            try:
                self.backend.command("set_property", "pause", True)
            except PlaybackError:
                self._close_backend()
        self.active = False
        self.session = None

    def _load_resolved(self, track, source, media, *, start_paused=False):
        if self.closed.is_set():
            raise PlaybackError("Host playback is shutting down.")
        if self.generation_for() != self.generation:
            self._check_account()
            raise PlaybackError("NetEase credentials changed while resolving audio. Start playback again.")
        if not self.backend:
            self.backend = Mpv(self.executable, self.audio_output)
            self.backend.command("set_property", "volume", self.volume)
        self.backend.load(source, start_paused=start_paused)
        if self.generation_for() != self.generation:
            self._check_account()
            raise PlaybackError("NetEase credentials changed while loading. Start playback again.")
        state = self.backend.state()
        if state["status"] == "idle" and state.get("end_reason") != "eof":
            raise PlaybackError("mpv stopped before it could play the song.")
        self.status = state["status"]
        self.error = None
        self.active = True
        track.update(media)
        self.session = None
        if self.owner and self.record:
            self.session = {"id": uuid.uuid4().hex, "started_at": time.time(),
                            "played_seconds": 0.0, "sample": None, "saved_seconds": None,
                            "duration": state.get("duration_seconds")}
        self._sample(track, state, flush=True)
        if self.worker is None:
            self.worker = threading.Thread(target=self._monitor, name="netease-playback", daemon=True)
            self.worker.start()
        return state

    def _start(self, track, *, start_paused=False):
        if self.closed.is_set():
            raise PlaybackError("Host playback is shutting down.")
        source, media = self.source_for(track["song_id"], track["level"])
        return self._load_resolved(track, source, media, start_paused=start_paused)

    def _track(self):
        return self.queue[self.order[self.cursor]] if self.cursor >= 0 else None

    def _pack(self, state):
        result = {key: value for key, value in state.items() if key != "end_reason"}
        result.update(track=dict(self._track()) if self._track() else None,
                      queue_size=len(self.queue), repeat=self.repeat, shuffle=self.shuffle,
                      output="mcp_host", backend="mpv")
        if self.error:
            result["error"] = self.error
        return result

    def _sample(self, track, state, *, flush=False):
        if self.session is None:
            return
        now = time.monotonic()
        position = state.get("position_seconds")
        if state.get("end_reason") == "eof":
            position = self.session["duration"]
        previous = self.session["sample"]
        if previous and type(position) in (int, float) and math.isfinite(position):
            elapsed = now - previous[0]
            delta = position - previous[1]
            if 0 < delta <= elapsed + 0.25 and elapsed <= 5:
                self.session["played_seconds"] += min(delta, elapsed)
        self.session["sample"] = ((now, position) if state["status"] == "playing"
                                  and type(position) in (int, float) and math.isfinite(position) else None)
        total, saved = self.session["played_seconds"], self.session["saved_seconds"]
        first_sample = state["status"] == "playing" and saved is None
        update_due = saved is not None and (total >= saved + 5 or
                                             ((flush or state["status"] == "idle") and total > saved))
        if first_sample or update_due:
            if self.record(self.owner, self.session["id"], track["song_id"],
                           self.session["started_at"], total):
                self.session["saved_seconds"] = total

    def _capture(self, *, flush=False):
        if not self.active:
            return {"status": self.status, "volume": self.volume}
        state = self.backend.state()
        self.status = state["status"]
        self._sample(self._track(), state, flush=flush)
        return state

    def active_status(self):
        with self.lock:
            self._check_account()
            if not self.active or self.status not in ("playing", "paused"):
                return None
            return self.status

    def has_queue(self):
        with self.lock:
            self._check_account()
            return bool(self.queue)

    def _neighbor(self, offset):
        target = self.cursor + offset
        if 0 <= target < len(self.order):
            return target
        if self.order and self.repeat == "queue":
            return target % len(self.order)
        return None

    def _monitor(self):
        while not self.closed.wait(0.5):
            next_track = None
            op_seq = None
            gen = None
            with self.lock:
                self._check_account()
                if not self.active:
                    continue
                try:
                    state = self._capture()
                    if state["status"] != "idle":
                        continue
                    self.active = False
                    self.session = None
                    self.status = "idle"
                    if state.get("end_reason") == "error":
                        self._fail(PlaybackError("The audio stream ended with an mpv error."))
                        continue
                    if state.get("end_reason") != "eof":
                        continue
                    target = self.cursor if self.repeat == "song" else self._neighbor(1)
                    if target is not None:
                        self.cursor = target
                        self._op_seq += 1
                        op_seq = self._op_seq
                        gen = self.generation
                        next_track = self._track()
                except PlaybackError as error:
                    self._fail(error)
                    continue
            if next_track is None:
                continue
            try:
                source, media = self.source_for(next_track["song_id"], next_track["level"])
            except PlaybackError as error:
                with self.lock:
                    self._check_account()
                    if self._op_seq == op_seq and self.generation == gen:
                        self._fail(error)
                continue
            with self.lock:
                self._check_account()
                if self.closed.is_set() or self._op_seq != op_seq or self.generation != gen:
                    continue
                try:
                    self._load_resolved(next_track, source, media)
                except PlaybackError as error:
                    self._fail(error)

    def play(self, tracks, *, owner=None, expected_generation=None, start_paused=False):
        with self.lock:
            self._check_account()
            if expected_generation is not None and self.generation != expected_generation:
                return {"error": "NetEase credentials changed before playback. Try again."}
            if self.closed.is_set():
                return self._fail(PlaybackError("Host playback is shutting down."))
            self._prepare_transition()
            self.owner = owner
            self.queue = list(tracks)
            self.order = list(range(len(tracks)))
            self.cursor = 0
            self._order_remaining()
            self._op_seq += 1
            op_seq = self._op_seq
            gen = self.generation
            first_track = self.queue[self.order[0]]
        try:
            source, media = self.source_for(first_track["song_id"], first_track["level"])
        except PlaybackError as error:
            with self.lock:
                self._check_account()
                if self._op_seq != op_seq:
                    return {"error": "Playback request was superseded.", "status": self.status}
                return self._fail(error)
        with self.lock:
            self._check_account()
            if self.generation != gen:
                return {"error": "NetEase credentials changed while resolving audio. Start playback again.",
                        "status": self.status}
            if self._op_seq != op_seq:
                return {"error": "Playback request was superseded.", "status": self.status}
            try:
                state = self._load_resolved(first_track, source, media, start_paused=start_paused)
            except PlaybackError as error:
                return self._fail(error)
            return self._pack(state)

    def _order_remaining(self):
        pending = self.order[self.cursor + 1:]
        if self.shuffle:
            random.shuffle(pending)
        else:
            pending.sort()
        self.order[self.cursor + 1:] = pending

    def enqueue(self, tracks, *, owner=None, expected_generation=None):
        with self.lock:
            self._check_account()
            if expected_generation is not None and self.generation != expected_generation:
                return {"error": "NetEase credentials changed before queueing. Try again."}
            if len(self.queue) + len(tracks) > 500:
                return {"error": "The playback queue is limited to 500 entries."}
            if not self.queue:
                self.owner = owner
            self.order.extend(range(len(self.queue), len(self.queue) + len(tracks)))
            self.queue.extend(tracks)
            self._order_remaining()
            return self.queue_state()

    def queue_state(self):
        with self.lock:
            self._check_account()
            return {"queue": [dict(self.queue[index]) for index in self.order],
                    "current_index": self.cursor if self.cursor >= 0 else None,
                    "repeat": self.repeat, "shuffle": self.shuffle}

    def state(self):
        with self.lock:
            self._check_account()
            try:
                return self._pack(self._capture())
            except PlaybackError as error:
                return self._fail(error)

    def step(self, offset):
        with self.lock:
            self._check_account()
            target = self._neighbor(offset)
            if target is None:
                return {"error": "There is no song in that direction in the queue."}
            if self.closed.is_set():
                return self._fail(PlaybackError("Host playback is shutting down."))
            self._prepare_transition()
            self.cursor = target
            self._op_seq += 1
            op_seq = self._op_seq
            gen = self.generation
            target_track = self.queue[self.order[target]]
        try:
            source, media = self.source_for(target_track["song_id"], target_track["level"])
        except PlaybackError as error:
            with self.lock:
                self._check_account()
                if self._op_seq != op_seq:
                    return {"error": "Playback request was superseded.", "status": self.status}
                return self._fail(error)
        with self.lock:
            self._check_account()
            if self.generation != gen:
                return {"error": "NetEase credentials changed while resolving audio. Start playback again.",
                        "status": self.status}
            if self._op_seq != op_seq:
                return {"error": "Playback request was superseded.", "status": self.status}
            try:
                state = self._load_resolved(target_track, source, media)
            except PlaybackError as error:
                return self._fail(error)
            return self._pack(state)

    def stop(self):
        with self.lock:
            self._check_account()
            self._op_seq += 1
            try:
                self._capture(flush=True)
            except PlaybackError:
                pass
            self._close_backend()
            self.status = "idle"
            self.error = None
            return self._pack({"status": self.status, "volume": self.volume})

    def pause(self, paused):
        with self.lock:
            self._check_account()
            if not self.active:
                return {"error": "No song is loaded."}
            try:
                self.backend.command("set_property", "pause", paused)
                return self._pack(self._capture(flush=True))
            except PlaybackError as error:
                return self._fail(error)

    def seek(self, seconds):
        with self.lock:
            self._check_account()
            if not self.active:
                return {"error": "No song is loaded."}
            try:
                before = self._capture(flush=True)
                duration = before.get("duration_seconds")
                if before["status"] == "idle":
                    return {"error": "No song is loaded."}
                if isinstance(duration, (int, float)) and seconds >= duration:
                    return {"error": "position_seconds must be before the end of the song.",
                            "duration_seconds": duration}
                if self.session:
                    self.session["sample"] = None
                self.backend.command("seek", seconds, "absolute+exact")
                deadline = time.monotonic() + 2
                while self.backend.get("seeking", optional=True) and time.monotonic() < deadline:
                    time.sleep(0.05)
                return dict(self._pack(self._capture(flush=True)), requested_position_seconds=seconds)
            except PlaybackError as error:
                return self._fail(error)

    def set_volume(self, volume):
        with self.lock:
            self._check_account()
            try:
                if self.backend:
                    self.backend.command("set_property", "volume", volume)
                    volume = self.backend.get("volume")
                self.volume = volume
                return self._pack(self._capture())
            except PlaybackError as error:
                return self._fail(error)

    def set_mode(self, repeat, shuffle):
        with self.lock:
            self._check_account()
            if repeat is not None:
                self.repeat = repeat
            if shuffle is not None and self.shuffle != shuffle:
                self.shuffle = shuffle
                self._order_remaining()
            return self.queue_state()
