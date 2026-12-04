"""MCP over HTTP: a real server on a random local port."""
import http.client
import json
import threading
import unittest

from helpers import load_server


class TransportTest(unittest.TestCase):
    token = ''

    @classmethod
    def setUpClass(cls):
        cls.s = load_server()
        cls.s.AUTH_TOKEN = cls.token
        cls.s.ALLOWED_ORIGINS = {'https://chat.example.com'}
        cls.s.TOOL_DISPATCH['echo'] = lambda params: {'echo': params.get('x')}
        cls.server = cls.s.ThreadedHTTPServer(('127.0.0.1', 0), cls.s.MCPHandler)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        h = {'Content-Type': 'application/json'}
        if self.token:
            h['Authorization'] = 'Bearer ' + self.token
        h.update(headers or {})
        conn.request(method, path, body=None if body is None else json.dumps(body), headers=h)
        resp = conn.getresponse()
        raw = resp.read()
        conn.close()
        return resp.status, dict(resp.getheaders()), (json.loads(raw) if raw else None)

    def rpc(self, method, params=None, req_id=1, headers=None):
        msg = {'jsonrpc': '2.0', 'method': method, 'params': params or {}}
        if req_id is not None:
            msg['id'] = req_id
        return self.request('POST', '/mcp', msg, headers)

    def test_root_and_unknown_paths_are_404(self):
        self.assertEqual(self.request('POST', '/', {'jsonrpc': '2.0', 'id': 1, 'method': 'ping'})[0], 404)
        self.assertEqual(self.request('GET', '/nope')[0], 404)

    def test_initialize_issues_session_and_negotiates_version(self):
        status, headers, body = self.rpc('initialize', {'protocolVersion': '2025-06-18'})
        self.assertEqual(status, 200)
        self.assertTrue(headers.get('Mcp-Session-Id'))
        self.assertEqual(body['result']['protocolVersion'], '2025-06-18')
        _, _, body = self.rpc('initialize', {'protocolVersion': '1999-01-01'})
        self.assertEqual(body['result']['protocolVersion'], self.s.LATEST_PROTOCOL_VERSION)

    def test_initialize_with_non_object_params(self):
        status, _, body = self.request('POST', '/mcp', {
            'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': [1]})
        self.assertEqual((status, body['error']['code']), (200, -32602))

    def test_open_mode_accepts_any_bearer_header(self):
        if self.token:
            self.skipTest('open mode only')
        status, _, body = self.rpc('ping', headers={'Authorization': 'Bearer placeholder'})
        self.assertEqual((status, body['result']), (200, {}))

    def test_session_lifecycle(self):
        sid = self.rpc('initialize', {'protocolVersion': '2025-06-18'})[1]['Mcp-Session-Id']
        self.assertEqual(self.rpc('ping', headers={'Mcp-Session-Id': sid})[0], 200)
        self.assertEqual(self.request('DELETE', '/mcp', headers={'Mcp-Session-Id': sid})[0], 204)
        self.assertEqual(self.rpc('ping', headers={'Mcp-Session-Id': sid})[0], 404)

    def test_notification_gets_202(self):
        status, _, body = self.rpc('notifications/initialized', req_id=None)
        self.assertEqual((status, body), (202, None))

    def test_batch(self):
        batch = [{'jsonrpc': '2.0', 'id': 1, 'method': 'ping'},
                 {'jsonrpc': '2.0', 'method': 'notifications/initialized'},
                 {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call', 'params': {'name': 'echo', 'arguments': {'x': 'hi'}}}]
        status, _, body = self.request('POST', '/mcp', batch)
        self.assertEqual(status, 200)
        self.assertEqual([r['id'] for r in body], [1, 2])
        self.assertEqual(json.loads(body[1]['result']['content'][0]['text']), {'echo': 'hi'})

    def test_only_successful_initialization_creates_session(self):
        invalid = {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': []}
        before = set(self.s._sessions)
        for payload in (invalid, [invalid]):
            _, headers, body = self.request('POST', '/mcp', payload)
            response = body[0] if isinstance(body, list) else body
            self.assertEqual(response['error']['code'], -32602)
            self.assertNotIn('Mcp-Session-Id', headers)
            self.assertEqual(set(self.s._sessions), before)
        valid = dict(invalid, id=2, params={})
        _, headers, body = self.request('POST', '/mcp', [valid, invalid])
        self.assertIn('result', body[0])
        self.assertIn(headers['Mcp-Session-Id'], self.s._sessions)

    def test_errors(self):
        self.assertEqual(self.rpc('tools/call', {'name': 'nope'})[2]['error']['code'], -32602)
        self.assertEqual(self.rpc('tools/call', {'name': {}, 'arguments': {}})[2]['error']['code'], -32602)
        self.assertEqual(self.rpc('no/such/method')[2]['error']['code'], -32601)
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        try:
            conn.request('POST', '/mcp', body='{oops', headers={'Content-Type': 'application/json',
                                                                'Authorization': 'Bearer ' + self.token})
            resp = conn.getresponse()
            self.assertEqual((resp.status, json.loads(resp.read())['error']['code']), (400, -32700))
        finally:
            conn.close()
        self.assertEqual(self.rpc('ping', headers={'MCP-Protocol-Version': '1999-01-01'})[0], 400)
        self.assertEqual(self.rpc('ping', headers={'MCP-Protocol-Version': '2026-07-28'})[0], 200)

    def test_empty_list_params_and_arguments_are_rejected(self):
        status, _, body = self.request('POST', '/mcp', {
            'jsonrpc': '2.0', 'id': 1, 'method': 'ping', 'params': []})
        self.assertEqual((status, body['error']['code']), (200, -32602))
        status, _, body = self.request('POST', '/mcp', {
            'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call',
            'params': {'name': 'echo', 'arguments': []}})
        self.assertEqual((status, body['error']['code']), (200, -32602))

    def test_get_mcp_is_405(self):
        self.assertEqual(self.request('GET', '/mcp')[0], 405)

    def test_origin_checks(self):
        self.assertEqual(self.rpc('ping', headers={'Origin': 'https://evil.example'})[0], 403)
        for bad in ('file://localhost', 'http://user@localhost', 'http://localhost:99999', 'null'):
            with self.subTest(origin=bad):
                self.assertEqual(self.rpc('ping', headers={'Origin': bad})[0], 403)
        status, headers, _ = self.rpc('ping', headers={'Origin': 'http://localhost:5173'})
        self.assertEqual((status, headers.get('Access-Control-Allow-Origin')), (200, 'http://localhost:5173'))
        self.assertEqual(self.rpc('ping', headers={'Origin': 'https://chat.example.com'})[0], 200)

    def test_chunked_and_malformed_body_framing(self):
        import socket
        auth_line = f'Authorization: Bearer {self.token}\r\n' if self.token else ''
        payload = json.dumps({'jsonrpc': '2.0', 'id': 9, 'method': 'ping'}).encode()
        chunked = (
            f'POST /mcp HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Type: application/json\r\n'
            f'{auth_line}Transfer-Encoding: chunked\r\nConnection: close\r\n\r\n'
            f'{len(payload):x}\r\n'
        ).encode() + payload + b'\r\n0\r\n\r\n'
        with socket.create_connection(('127.0.0.1', self.port), 5) as sock:
            sock.sendall(chunked)
            with sock.makefile('rb') as stream:
                raw = stream.read()
        head, body = raw.split(b'\r\n\r\n', 1)
        self.assertEqual(int(head.split()[1]), 200)
        self.assertEqual(json.loads(body), {'jsonrpc': '2.0', 'id': 9, 'result': {}})

        # Smuggling / malformed framing must be rejected with 400 / 501.
        cases = [
            (400, '', b'{}'),
            (400, f'Content-Length: 2\r\nTransfer-Encoding: chunked\r\n', b'{}'),
            (501, f'Transfer-Encoding: gzip\r\n', b''),
            (400, f'Content-Length: -5\r\n', b''),
            (400, f'Content-Length: 2\r\nContent-Length: 4\r\n', b'{}'),
        ]
        for expected_status, extra_hdrs, body_bytes in cases:
            with self.subTest(expected_status=expected_status, extra_hdrs=extra_hdrs), \
                    socket.create_connection(('127.0.0.1', self.port), 5) as sock:
                req = (
                    f'POST /mcp HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Type: application/json\r\n'
                    f'{auth_line}{extra_hdrs}Connection: close\r\n\r\n'
                ).encode() + body_bytes
                sock.sendall(req)
                with sock.makefile('rb') as stream:
                    resp_head = stream.readline()
                self.assertEqual(int(resp_head.split()[1]), expected_status)

    def test_empty_mcp_body_is_rejected(self):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        try:
            headers = {'Content-Type': 'application/json'}
            if self.token:
                headers['Authorization'] = 'Bearer ' + self.token
            conn.request('POST', '/mcp', body=b'', headers=headers)
            resp = conn.getresponse()
            body = json.loads(resp.read())
            self.assertEqual(resp.status, 400)
            self.assertEqual(body['error']['code'], -32600)
        finally:
            conn.close()

    def test_health_is_open(self):
        status, _, body = self.request('GET', '/health', headers={'Authorization': ''})
        self.assertEqual((status, body['status']), (200, 'ok'))
        head_status, _, head_body = self.request('HEAD', '/health', headers={'Authorization': ''})
        self.assertEqual((head_status, head_body), (200, None))

    def test_legacy_sse(self):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        conn.request('GET', '/sse', headers={'Authorization': 'Bearer ' + self.token})
        stream = conn.getresponse()
        self.assertEqual(stream.status, 200)
        stream.readline()
        endpoint = stream.readline().decode().split('data: ', 1)[1].strip()
        self.assertTrue(endpoint.startswith('/message?sessionId='))
        stream.readline()
        status, _, _ = self.request('POST', endpoint, {'jsonrpc': '2.0', 'id': 7, 'method': 'ping'})
        self.assertEqual(status, 202)
        self.assertEqual(stream.readline().decode().strip(), 'event: message')
        msg = json.loads(stream.readline().decode().split('data: ', 1)[1])
        self.assertEqual((msg['id'], msg['result']), (7, {}))
        conn.close()


class AuthTransportTest(TransportTest):
    token = 's3cret-token'

    def test_missing_or_wrong_token_is_401(self):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        try:
            conn.request('POST', '/mcp', body='{}', headers={'Content-Type': 'application/json'})
            resp = conn.getresponse()
            resp.read()
            self.assertEqual(resp.status, 401)
        finally:
            conn.close()
        self.assertEqual(self.rpc('ping', headers={'Authorization': 'Bearer wrong'})[0], 401)


class EnvironmentTest(unittest.TestCase):
    def test_access_token_is_an_alias_for_auth_token(self):
        s = load_server({'MCP_AUTH_TOKEN': '', 'MCP_ACCESS_TOKEN': 'alias-token'})
        self.assertEqual(s.AUTH_TOKEN, 'alias-token')


if __name__ == '__main__':
    unittest.main()
