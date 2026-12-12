"""Period and listening calculations for NetEase snapshots and measured host playback."""

import math
import re
from collections import Counter
from datetime import datetime, timedelta, timezone


def period_bounds(period, date, offset):
    """Get the previous, current and next calendar boundaries in the configured timezone."""
    try:
        tz = timezone(timedelta(hours=offset))
    except (ValueError, OverflowError):
        tz = timezone.utc
    now = datetime.now(tz)
    fmt = "%Y-%m" if period == "month" else "%Y"
    if date is None:
        date = now.strftime(fmt)
    pattern = r"[0-9]{4}-[0-9]{2}" if period == "month" else r"[0-9]{4}"
    if not isinstance(date, str) or not re.fullmatch(pattern, date):
        raise ValueError(f"date must be in {'YYYY-MM' if period == 'month' else 'YYYY'} format")
    current = datetime.strptime(date, fmt).replace(tzinfo=tz)
    if not 2 <= current.year <= 9998:
        raise ValueError("date is outside the supported calendar range")
    if period == "year":
        previous = current.replace(year=current.year - 1)
        end = current.replace(year=current.year + 1)
    else:
        previous = (current - timedelta(days=1)).replace(day=1)
        end = (current + timedelta(days=32)).replace(day=1)
    return previous, current, end


def event_timestamp(record):
    """Normalize a recent-play timestamp to epoch seconds, excluding missing or invalid values."""
    for key in ("playTime", "time", "updateTime", "lastPlayTime"):
        raw = record.get(key)
        if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
            continue
        try:
            value = float(raw)
        except (ValueError, OverflowError):
            continue
        if value > 1e11:
            value /= 1000
        if math.isfinite(value) and 0 < value < 253370764800:
            return value
    return None


def summarize(events, tz, metadata, top, *, measured=False):
    """Aggregate observations, keeping unknown styles and missing durations explicit."""
    artists, albums, tracks, styles, weekdays = (Counter() for _ in range(5))
    hours = [0] * 24
    titles = {}
    duration = 0.0
    for event in events:
        song_id = event["song_id"]
        tracks[song_id] += 1
        if event["name"] and (song_id not in titles or titles[song_id] in ("?", f"Song {song_id}")):
            titles[song_id] = event["name"]
        elif song_id not in titles:
            titles[song_id] = event["name"] or f"Song {song_id}"
        artists.update(event["artists"])
        if event["album"]:
            albums[event["album"]] += 1
        song_styles = metadata.get(song_id, {}).get("styles", [])
        if song_styles:
            styles[song_styles[0]] += 1
        at = datetime.fromtimestamp(event["at"], tz)
        hours[at.hour] += 1
        weekdays[at.isoweekday()] += 1
        if measured:
            duration += event["seconds"]
    total = len(events)
    return {
        "observations": total,
        "unique_songs": len(tracks),
        "observed_playback_seconds": round(duration, 2) if measured else None,
        "top_artists": [{"name": name, "observations": count} for name, count in artists.most_common(top)],
        "top_albums": [{"name": name, "observations": count} for name, count in albums.most_common(top)],
        "top_songs": [{"song_id": song_id, "name": titles[song_id], "observations": count}
                      for song_id, count in tracks.most_common(top)],
        "repeated_songs": [{"song_id": song_id, "name": titles[song_id], "observations": count}
                           for song_id, count in tracks.most_common(top) if count > 1],
        "style_distribution": [{"name": name, "observations": count, "share": round(count / total, 4)}
                               for name, count in styles.most_common()],
        "unclassified_style_observations": total - sum(styles.values()),
        "by_hour": hours,
        "by_iso_weekday": [weekdays[day] for day in range(1, 8)],
    }, artists


def artist_change(current, previous, current_count, previous_count, top):
    """Compare each artist's share of observed rows in successive periods."""
    if not current_count or not previous_count:
        return []
    rows = []
    for name in current.keys() | previous.keys():
        change = current[name] / current_count - previous[name] / previous_count
        if abs(change) >= 0.00005:
            rows.append({"name": name, "current_observations": current[name],
                         "previous_observations": previous[name], "share_change": round(change, 4)})
    return sorted(rows, key=lambda entry: (-abs(entry["share_change"]), entry["name"]))[:top]
