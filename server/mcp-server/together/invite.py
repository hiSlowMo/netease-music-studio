"""Find a fresh Listen Together invitation in private messages.

An invitation is a private message of type 23 whose JSON payload carries a
`nativeUrl` like orpheus://...listenTogether...?roomId=...&inviterId=...
"""
import json
import math
import re
import time
import urllib.parse

INVITE_MAX_AGE_MS = 5 * 60 * 1000
INVITE_CLOCK_SKEW_MS = 60 * 1000
_SAFE_ID_RE = re.compile(r'^[A-Za-z0-9_-]{1,64}$')


def _decode(value):
    for _ in range(3):
        decoded = urllib.parse.unquote(value)
        if decoded == value:
            break
        value = decoded
    return value


def _find_native_url(value, depth=0):
    if depth > 6:
        return None
    if isinstance(value, list):
        for item in value:
            found = _find_native_url(item, depth + 1)
            if found:
                return found
    elif isinstance(value, dict):
        for key, child in value.items():
            if key.lower() == 'nativeurl' and isinstance(child, str) and child:
                return child
            found = _find_native_url(child, depth + 1)
            if found:
                return found
    return None


def _find_messages(value, depth=0):
    if depth > 5:
        return []
    if isinstance(value, list):
        if any(isinstance(i, dict) and 'msg' in i and ('time' in i or 'type' in i) for i in value):
            return value
        for item in value:
            found = _find_messages(item, depth + 1)
            if found:
                return found
    elif isinstance(value, dict):
        for key in ('msgs', 'messages', 'data'):
            if key in value:
                found = _find_messages(value[key], depth + 1)
                if found:
                    return found
    return []


def parse_latest_invite(history, contact_uid, now_ms=None, own_uid=None):
    """Newest invitation younger than five minutes, as {room_id, inviter_id, time_ms}, or None."""
    now_ms = now_ms if now_ms is not None else int(time.time() * 1000)
    messages = []
    for msg in _find_messages(history):
        if not isinstance(msg, dict) or msg.get('type') not in (None, 23, '23'):
            continue
        from_user = msg.get('fromUser')
        if isinstance(from_user, dict) and from_user.get('userId') not in (None, ''):
            if own_uid is not None and str(from_user.get('userId')) == str(own_uid):
                continue
        try:
            timestamp = float(msg.get('time') or 0)
        except (TypeError, ValueError, OverflowError):
            continue
        if 0 < timestamp < 10_000_000_000:
            timestamp *= 1000
        if math.isfinite(timestamp) and now_ms - INVITE_MAX_AGE_MS <= timestamp <= now_ms + INVITE_CLOCK_SKEW_MS:
            messages.append((timestamp, msg))
    for timestamp, msg in sorted(messages, key=lambda message: message[0], reverse=True):
        try:
            payload = json.loads(msg.get('msg') or '')
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict) or payload.get('type') not in (None, 23, '23'):
            continue
        url = _find_native_url(payload)
        if not url or not re.search('listenTogether', url, re.I):
            continue
        url = _decode(url)
        room = re.search(r'[?&]roomId=([^&#]+)', url, re.I)
        inviter = re.search(r'[?&]inviterId=([^&#]+)', url, re.I)
        if not room:
            continue
        room_id = _decode(room.group(1)).strip()
        inviter_id = (_decode(inviter.group(1)) if inviter else str(contact_uid)).strip()
        if not _SAFE_ID_RE.match(room_id) or not _SAFE_ID_RE.match(inviter_id):
            continue
        return {'room_id': room_id,
                'inviter_id': inviter_id,
                'time_ms': int(timestamp)}
    return None


def collect_contact_ids(value, own_uid, limit=10):
    """User ids found in a recent-contacts response, excluding our own."""
    found = []
    keys = {'userid', 'uid', 'fromuserid', 'touserid'}

    def visit(node, depth):
        if depth > 7:
            return
        if isinstance(node, list):
            for item in node:
                visit(item, depth + 1)
        elif isinstance(node, dict):
            for key, child in node.items():
                if key.lower() in keys and child not in (None, ''):
                    uid = str(child)
                    if uid != str(own_uid) and uid not in found:
                        found.append(uid)
                if isinstance(child, (dict, list)):
                    visit(child, depth + 1)

    visit(value, 0)
    return found[:limit]
