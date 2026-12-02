"""LRC parsing: which lyric lines are around the current playback position."""
import re
from bisect import bisect_left, bisect_right

_TAG = re.compile(r'\[(\d{1,6}):(\d{1,2})(?:[.:](\d{1,6}))?\]')
_OFFSET = re.compile(r'^\[offset:\s*([+-]?\d{1,7})\]\s*$', re.MULTILINE | re.IGNORECASE)
_YRC_LINE = re.compile(r'^\[(\d{1,10}),(\d{1,10})\]')
_YRC_WORD = re.compile(r'\((\d{1,10}),(\d{1,10}),(?:-?\d{1,10})\)')


def parse_lrc(text):
    """'[01:02.30]line' -> sorted [(ms, line)]. Metadata/empty lines are dropped."""
    lines = []
    if not isinstance(text, str):
        return lines
    offset_match = _OFFSET.search(text)
    offset = int(offset_match[1]) if offset_match else 0
    for raw in text.splitlines():
        raw = raw.lstrip("\ufeff \t")
        position = 0
        tags = []
        while match := _TAG.match(raw, position):
            tags.append(match)
            position = match.end()
        words = raw[position:].strip()
        if not words:
            continue
        for t in tags:
            frac = t.group(3) or '0'
            ms = int(t.group(1)) * 60000 + int(t.group(2)) * 1000 + int(frac.ljust(3, '0')[:3])
            lines.append((max(0, ms + offset), words))
    lines.sort(key=lambda item: item[0])
    return lines


def parse_yrc(text):
    """Read millisecond line and word timings returned by NetEase lyric/v1."""
    output = []
    for raw in text.splitlines() if isinstance(text, str) else []:
        header = _YRC_LINE.match(raw)
        if not header:
            continue
        content = raw[header.end():]
        markers = list(_YRC_WORD.finditer(content))
        words = []
        for index, marker in enumerate(markers):
            end = markers[index + 1].start() if index + 1 < len(markers) else len(content)
            if marker.end() < end:
                words.append({"start_ms": int(marker[1]), "duration_ms": int(marker[2]),
                              "text": content[marker.end():end]})
        plain = "".join(word["text"] for word in words).strip() if words else content.strip()
        if plain:
            output.append({"start_ms": int(header[1]), "duration_ms": int(header[2]),
                           "text": plain, "words": words})
    return sorted(output, key=lambda line: line["start_ms"])


def timed_lines(original, translation, word_timed, word_translation):
    """Prefer YRC and pair each translated line once with its closest original cue."""
    word_lines = parse_yrc(word_timed)
    lines = word_lines or [{"start_ms": ms, "text": text} for ms, text in parse_lrc(original)]
    translated = [(line["start_ms"], line["text"]) for line in parse_yrc(word_translation)]
    translated = translated or parse_lrc(word_translation) or parse_lrc(translation)
    times = [line["start_ms"] for line in lines]
    claimed = set()
    for translated_time, text in translated:
        after = bisect_left(times, translated_time)
        nearest = min((index for index in (after - 1, after) if 0 <= index < len(times)
                       and index not in claimed), key=lambda index: abs(times[index] - translated_time),
                      default=None)
        if nearest is not None and abs(times[nearest] - translated_time) <= 750:
            lines[nearest]["translation"] = text
            claimed.add(nearest)
    return lines, "word" if any(line.get("words") for line in word_lines) else "line"


def lines_at(lines, position_ms, before, after):
    """Find the current line and word, with adjacent cues."""
    index = bisect_right([line["start_ms"] for line in lines], position_ms) - 1
    current = lines[index] if index >= 0 else None
    if current and "duration_ms" in current and position_ms >= current["start_ms"] + current["duration_ms"]:
        current = None
    words = current.get("words", []) if current else []
    current_word = next((word for word in reversed(words)
                         if word["start_ms"] <= position_ms < word["start_ms"] + word["duration_ms"]), None)
    return current, current_word, lines[max(0, index - before):max(0, index + after + 1)]


def merge_translation(lines, translated):
    """Attach translation lines (same timestamps) as 'original / translation'."""
    by_ms = dict(translated or [])
    return [(ms, f"{words} / {by_ms[ms]}" if by_ms.get(ms) and by_ms[ms] != words else words) for ms, words in lines]


def lines_near(lines, progress_ms, before=2, after=4):
    """The current line (marked) with a few lines of context on each side."""
    if not lines:
        return []
    current = -1
    for i, (ms, _) in enumerate(lines):
        if ms <= progress_ms:
            current = i
        else:
            break
    start = max(0, current - before) if current >= 0 else 0
    end = (current + after + 1) if current >= 0 else after
    out = []
    for i in range(start, min(end, len(lines))):
        ms, words = lines[i]
        out.append(('> ' if i == current else '  ') + f"[{ms // 60000:02d}:{ms // 1000 % 60:02d}] {words}")
    return out
