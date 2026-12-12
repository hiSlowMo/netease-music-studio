"""Optional bridge to a companion relay (the backend of a self-hosted chat frontend).

Room events go in through POST /app/send with a reply_route
{"channel": "netease", "account": <our uid>, "peer": <roomId>}. The relay saves them
into its chat history and hands them to the AI. Its replies carry the
same reply_route plus in_reply_to; we read them back from /app/history and say them in
the room.
"""
import json
import logging
import os
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from .realtime import MAX_CHAT_TEXT

logger = logging.getLogger("mcp-netease.together")

CHANNEL = 'netease'
STALE_EVENT_S = 10 * 60
_MAX_RELAY_JSON_BYTES = 4 * 1024 * 1024
_SYSTEM_CA_FILES = ('/etc/ssl/cert.pem', '/etc/ssl/certs/ca-certificates.crt')


def _default_ssl_context(ca_file=None):
    ctx = ssl.create_default_context(cafile=ca_file) if ca_file else ssl.create_default_context()
    if not ca_file and not ctx.cert_store_stats().get('x509_ca'):
        for path in _SYSTEM_CA_FILES:
            if os.path.isfile(path):
                try:
                    ctx.load_verify_locations(cafile=path)
                    break
                except OSError:
                    continue
    return ctx


def split_reply(text, limit=MAX_CHAT_TEXT):
    """One chat bubble per non-empty line, long lines cut to the room's limit."""
    parts = []
    for line in (text or '').replace('\r', '').split('\n'):
        line = line.strip()
        while len(line) > limit:
            parts.append(line[:limit])
            line = line[limit:].strip()
        if line:
            parts.append(line)
    return parts


def _origin(url, *, allow_query=True):
    if not isinstance(url, str) or not url or any(ord(ch) <= 0x20 or ord(ch) == 0x7f for ch in url):
        raise ValueError('invalid relay URL')
    parsed = urllib.parse.urlsplit(url)
    port = parsed.port
    if (parsed.scheme not in ('http', 'https') or not parsed.hostname
            or parsed.username is not None or parsed.password is not None
            or '@' in parsed.netloc or parsed.netloc.endswith(':')
            or (port is not None and not 1 <= port <= 65535)):
        raise ValueError('invalid relay URL')
    if not allow_query and (parsed.query or parsed.fragment or '?' in url or '#' in url):
        raise ValueError('invalid relay URL')
    resolved_port = port if port is not None else (443 if parsed.scheme == 'https' else 80)
    return parsed.scheme, parsed.hostname.lower(), resolved_port


class _RelayRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        try:
            allowed = _origin(resolved) == _origin(req.full_url)
        except ValueError:
            allowed = False
        if not allowed:
            if fp is not None:
                try:
                    fp.close()
                except Exception:
                    pass
            raise urllib.error.URLError('refused redirect outside the relay origin')
        return super().redirect_request(req, fp, code, msg, headers, resolved)


class RelayClient:
    def __init__(self, url, secret, ca_file=None):
        self.url, self.secret = url.rstrip('/'), secret
        _origin(self.url, allow_query=False)
        context = _default_ssl_context(ca_file)
        opener = urllib.request.OpenerDirector()
        for handler in (
            urllib.request.ProxyHandler(),
            urllib.request.HTTPHandler(),
            urllib.request.HTTPSHandler(context=context),
            _RelayRedirectHandler(),
            urllib.request.HTTPDefaultErrorHandler(),
            urllib.request.HTTPErrorProcessor(),
            urllib.request.UnknownHandler(),
        ):
            opener.add_handler(handler)
        self.opener = opener

    def call(self, path, body=None):
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode()
        req = urllib.request.Request(self.url + path, data=data, method='GET' if body is None else 'POST', headers={
            'Authorization': 'Bearer ' + self.secret, 'Content-Type': 'application/json'})
        with self.opener.open(req, timeout=15) as resp:
            raw = resp.read(_MAX_RELAY_JSON_BYTES + 1)
        if len(raw) > _MAX_RELAY_JSON_BYTES:
            raise ValueError('relay response exceeded size limit')
        return json.loads(raw.decode())

    def ready(self):
        """The relay speaks the bridge protocol and its one desktop body is connected."""
        caps = self.call('/app/bridge-capabilities')
        return (caps.get('protocol') == 1 and int(caps.get('body_protocol') or 0) >= 1
                and caps.get('body_connected') is True and caps.get('brain') == 'desktop')


class RelayBridge:
    def __init__(self, client, store, worker, session=''):
        self.client, self.store, self.worker, self.session = client, store, worker, session
        self.status = {'state': 'starting', 'last_error': None}
        self.stop_event = threading.Event()
        self._thread = None

    # called by the worker for every room event
    def accept(self, event):
        if not event.get('account'):
            return
        route = {'channel': CHANNEL, 'account': event['account'], 'peer': event['room_id']}
        attachments = [] if event['kind'] == 'chat' else [{'poke': True, 'line': event['line']}]
        payload = {'text': event['text'], 'attachments': attachments, 'route': route}
        if attachments and event.get('wake') is False:
            payload['quiet'] = True   # a relay that knows "quiet" keeps it without waking the AI
        self.store.add_event(event['key'], payload)

    def start(self):
        self._thread = threading.Thread(target=self._loop, name='together-relay', daemon=True)
        self._thread.start()

    def stop(self):
        self.stop_event.set()
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout=2)
        try:
            self.store.close()
        except Exception:
            pass

    def _loop(self):
        while not self.stop_event.is_set():
            try:
                self.cycle()
                self.status['last_error'] = None
            except (urllib.error.URLError, OSError, ValueError) as e:
                self.status.update(state='relay_unreachable', last_error=f'{type(e).__name__}: {e}'[:200])
            except Exception as e:
                self.status.update(state='error', last_error=f'{type(e).__name__}: {e}'[:200])
                logger.exception("relay cycle failed")
            self.stop_event.wait(2)

    def cycle(self):
        if self.store.get('relay_cursor') is None:
            # Start from now: older history is not ours to answer.
            rows = self.client.call('/app/history?tail=1').get('messages') or []
            self.store.put('relay_cursor', rows[-1]['id'] if rows else 0)
        ready = self.client.ready()
        self.status['state'] = 'ok' if ready else 'waiting_body'
        self.store.drop_stale_events(STALE_EVENT_S)
        forward_error = None
        if ready:
            try:
                self.forward()
            except Exception as exc:
                forward_error = exc
        self.collect()
        self.deliver_one()
        if forward_error is not None:
            raise forward_error

    def forward(self):
        for key, payload in self.store.pending_events():
            try:
                result = self.client.call('/app/send', {
                    'text': payload['text'], 'attachments': payload['attachments'], 'api_session': self.session,
                    'reply_route': payload['route'], 'client_message_id': key,
                    **({'quiet': True} if payload.get('quiet') else {})})
                self.store.mark_forwarded(key, result['id'])
            except urllib.error.HTTPError as e:
                if 400 <= e.code < 500 and e.code not in (401, 403, 408, 429):
                    logger.warning("relay rejected event %s with HTTP %s; dropping", key, e.code)
                    self.store.drop_event(key)
                    continue
                raise

    def collect(self):
        cursor = int(self.store.get('relay_cursor', 0))
        rows = self.client.call('/app/history?' + urllib.parse.urlencode({'since': cursor, 'limit': 500})).get('messages') or []
        for row in rows:
            if not isinstance(row, dict) or 'id' not in row:
                continue
            meta = row.get('meta') if isinstance(row.get('meta'), dict) else {}
            route = meta.get('reply_route') if isinstance(meta.get('reply_route'), dict) else {}
            ids = meta.get('in_reply_to')
            if (row.get('from') == 'ai' and row.get('kind') == 'reply' and route.get('channel') == CHANNEL
                    and (meta.get('api_session') or '') == self.session and isinstance(row.get('text'), str)
                    and row['text'].strip() and isinstance(ids, list) and ids
                    and all(type(message_id) is int and self.store.matches_ingress_route(message_id, route)
                            for message_id in ids)):
                self.store.add_reply(row['id'], row['text'], str(route.get('peer')))
            cursor = max(cursor, int(row['id']))
        self.store.put('relay_cursor', cursor)

    def deliver_one(self):
        reply = self.store.next_reply()
        if not reply:
            return
        if reply['room_id'] != self.worker.room_id:
            # Never say a reply in a different room than the one it answers.
            self.store.finish_reply(reply['message_id'], 'skipped', 'room changed')
            return
        parts = split_reply(reply['text'])
        for i in range(reply['sent_parts'], len(parts)):
            result = self.worker.send_chat(parts[i], room_id=reply['room_id'])
            if result.get('ok'):
                self.store.reply_progress(reply['message_id'], i + 1)
                time.sleep(0.8)
                continue
            if result.get('retryable') and time.time() - float(reply.get('created') or 0) < STALE_EVENT_S:
                return
            # A timeout may still have gone out: do not retry it and risk saying it twice.
            state = 'uncertain' if result.get('uncertain') else 'failed'
            self.store.finish_reply(reply['message_id'], state, result.get('error'))
            return
        self.store.finish_reply(reply['message_id'], 'sent')
