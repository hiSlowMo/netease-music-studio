import importlib.util
import http.client
import json
import os
import sys
import threading
from contextlib import contextmanager
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SERVER_DIR = os.path.join(ROOT, 'server', 'mcp-server')
if SERVER_DIR not in sys.path:
    sys.path.insert(0, SERVER_DIR)

def load_server(env=None):
    """Load a fresh module with fixture credentials and no local dotenv settings."""
    settings = {'NETEASE_COOKIE': 'MUSIC_U=test_u; __csrf=test_csrf', 'LOG_LEVEL': 'CRITICAL'}
    settings.update(env or {})
    real_isfile = os.path.isfile

    def isfile(path):
        return os.path.basename(path) != '.env' and real_isfile(path)

    with patch.dict(os.environ, settings, clear=True), patch('os.path.isfile', side_effect=isfile):
        spec = importlib.util.spec_from_file_location(
            'ncm_server_under_test', os.path.join(SERVER_DIR, 'server.py'))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module


@contextmanager
def serve_local(server):
    """Run an HTTP server fixture on a background thread for the context."""
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()
        worker.join()


def rpc_call(port, name, arguments=None, token=None):
    """Call one registered MCP tool through the HTTP transport."""
    message = {"jsonrpc": "2.0", "id": 7, "method": "tools/call",
               "params": {"name": name, "arguments": arguments or {}}}
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    try:
        conn.request("POST", "/mcp", json.dumps(message), headers)
        response = conn.getresponse()
        body = json.loads(response.read())
    finally:
        conn.close()
    if response.status != 200:
        raise AssertionError(f"Unexpected MCP status {response.status}: {body}")
    result = body["result"]
    return json.loads(result["content"][0]["text"]), result.get("isError", False)
