"""Forward only playback tool calls over a private loopback-to-loopback tunnel."""

import argparse
import hmac
import http.client
import http.server
import json
import os
import re
import sys

PLAYBACK_TOOLS = frozenset({
    "play_song", "pause_song", "resume_song", "next_song", "previous_song", "stop_song",
    "seek_song", "set_volume", "get_playback_state", "get_playback_queue", "queue_songs",
    "set_playback_mode", "get_current_lyrics",
})
MAX_CALL_BYTES = 16 * 1024
MAX_RESULT_BYTES = 4 * 1024 * 1024
_BRIDGE_PATH = "/playback"


class BridgeError(Exception):
    """A transport failure that never includes credentials or raw upstream data."""


def bridge_token(path):
    with open(os.path.expanduser(path), "rb") as source:
        if os.fstat(source.fileno()).st_mode & 0o077:
            raise ValueError("The playback bridge token file must be private (mode 0600).")
        token = source.read(256).strip()
    if not re.fullmatch(rb"[A-Za-z0-9_-]{32,128}", token):
        raise ValueError("Use a random URL-safe playback bridge token of at least 32 characters.")
    return token.decode("ascii")


def is_playback_call(name, arguments):
    return (isinstance(name, str) and name in PLAYBACK_TOOLS and isinstance(arguments, dict)
            and arguments.get("target", "macos") in ("macos", "mcp_host"))


def _post(port, path, token, payload, timeout):
    body = json.dumps(payload, ensure_ascii=True).encode("ascii")
    if len(body) > MAX_CALL_BYTES:
        raise BridgeError("The playback request is too large.")
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        connection.request("POST", path, body=body, headers={"Authorization": "Bearer " + token,
                           "Content-Type": "application/json", "Accept": "application/json"})
        response = connection.getresponse()
        if response.status != 200:
            raise BridgeError("The paired Mac did not accept the playback request.")
        document = response.read(MAX_RESULT_BYTES + 1)
        if len(document) > MAX_RESULT_BYTES:
            raise BridgeError("The paired Mac returned too much playback data.")
        value = json.loads(document)
    except (OSError, http.client.HTTPException, ValueError, RecursionError):
        raise BridgeError("The paired Mac did not respond. Check the Mac and its playback connection before retrying.") from None
    finally:
        connection.close()
    if not isinstance(value, dict):
        raise BridgeError("The paired Mac returned an invalid playback response.")
    return value


def _unpack_result(result):
    content = result.get("content") if isinstance(result, dict) else None
    if not isinstance(content, list) or not content or not isinstance(content[0], dict):
        raise BridgeError("The paired Mac returned an invalid playback response.")
    try:
        payload = json.loads(content[0]["text"])
    except (KeyError, TypeError, ValueError, RecursionError):
        raise BridgeError("The paired Mac returned an invalid playback response.") from None
    if content[0].get("type") != "text" or not isinstance(payload, dict):
        raise BridgeError("The paired Mac returned an invalid playback response.")
    return payload


class PlaybackBridge:
    def __init__(self, port, token):
        self.port = port
        self.token = token

    def call(self, name, arguments):
        if not is_playback_call(name, arguments):
            raise BridgeError("Only Mac and mpv playback can use the private bridge.")
        result = _post(self.port, _BRIDGE_PATH, self.token, {"name": name, "arguments": arguments}, timeout=30)
        payload = dict(_unpack_result(result), playback_host="paired_mac")
        result["content"][0]["text"] = json.dumps(payload, ensure_ascii=False)
        if "structuredContent" in result:
            result["structuredContent"] = payload
        return result


def relay_server(port, token, mcp_port, mcp_token):
    """Keep the Mac's full MCP credential local and expose a separate, narrow relay."""

    class Handler(http.server.BaseHTTPRequestHandler):
        def setup(self):
            self.request.settimeout(30)
            super().setup()

        def log_message(self, *args):
            pass

        def _respond(self, status, value):
            data = json.dumps(value, ensure_ascii=True).encode("ascii")
            if len(data) > MAX_RESULT_BYTES:
                status, data = 502, b'{"error":"Playback response exceeded the size limit."}'
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            try:
                self.wfile.write(data)
            except OSError:
                pass

        def do_POST(self):
            if self.path != _BRIDGE_PATH:
                return self._respond(404, {"error": "Unknown playback route."})
            auth = self.headers.get_all("Authorization", [])
            if (len(auth) != 1 or not auth[0].isascii()
                    or not hmac.compare_digest(auth[0], "Bearer " + token)):
                return self._respond(401, {"error": "Playback bridge authentication required."})
            length = self.headers.get_all("Content-Length", [])
            if (bool(self.headers.get_all("Transfer-Encoding")) or len(length) != 1
                    or not re.fullmatch(r"[0-9]{1,5}", length[0]) or not 0 < int(length[0]) <= MAX_CALL_BYTES):
                return self._respond(400, {"error": "Invalid playback request length."})
            try:
                request = json.loads(self.rfile.read(int(length[0])))
            except (OSError, ValueError, RecursionError):
                return self._respond(400, {"error": "Invalid playback request."})
            if not isinstance(request, dict) or not is_playback_call(request.get("name"), request.get("arguments")):
                return self._respond(403, {"error": "Only Mac and mpv playback tools may use this bridge."})
            try:
                answer = _post(mcp_port, "/mcp", mcp_token, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                               "params": {"name": request["name"], "arguments": request["arguments"]}}, timeout=28)
                result = answer.get("result")
                _unpack_result(result)
            except BridgeError:
                return self._respond(502, {"error": "Mac MCP playback unavailable or not confirmed."})
            return self._respond(200, result)

    return http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler)


def _read_local_mcp_config(env_path=None):
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = [os.path.abspath(os.path.expanduser(env_path))] if env_path else [
        os.path.join(os.path.dirname(os.path.dirname(here)), ".env"),
        os.path.join(here, ".env"),
    ]
    file_env = {}
    for path in candidates:
        if os.path.isfile(path):
            try:
                with open(path, encoding="utf-8") as f:
                    for raw_line in f.read().split("\n"):
                        line = raw_line.strip()
                        if not line or line.startswith("#") or "=" not in line:
                            continue
                        k, _, v = line.partition("=")
                        k, v = k.strip(), v.strip()
                        if len(v) >= 2 and v[0] == v[-1] and v[0] in ('"', "'"):
                            v = v[1:-1]
                        if k:
                            file_env[k] = v
            except OSError:
                pass
            break
    auth_token = (
        os.environ.get("MCP_AUTH_TOKEN")
        or os.environ.get("MCP_ACCESS_TOKEN")
        or file_env.get("MCP_AUTH_TOKEN")
        or file_env.get("MCP_ACCESS_TOKEN")
        or ""
    ).strip()
    try:
        mcp_port = int(os.environ.get("MCP_PORT") or file_env.get("MCP_PORT") or "3456")
    except ValueError:
        mcp_port = 3456
    return auth_token, mcp_port


def main():
    parser = argparse.ArgumentParser(description="Local NetEase Music Studio playback relay")
    parser.add_argument("--listen-port", type=int, required=True)
    parser.add_argument("--token-file", required=True)
    parser.add_argument("--env", default=None, help="Optional .env file for local MCP token/port")
    parser.add_argument("--mcp-port", type=int, default=None, help="Optional local MCP port override")
    options = parser.parse_args()
    if sys.platform != "darwin":
        parser.error("The local playback relay must run on the Mac.")
    auth_token, configured_port = _read_local_mcp_config(options.env)
    mcp_port = options.mcp_port if options.mcp_port is not None else configured_port

    if not auth_token or not 1024 <= options.listen_port <= 65535 or options.listen_port == mcp_port:
        parser.error("Use a separate loopback port and configure a static token on the local MCP.")
    try:
        token = bridge_token(options.token_file)
        if hmac.compare_digest(token.encode(), auth_token.encode()):
            parser.error("Use a separate playback bridge token, not the Mac MCP token.")
        with relay_server(options.listen_port, token, mcp_port, auth_token) as listener:
            listener.serve_forever()
    except (OSError, ValueError):
        parser.error("Could not open the local relay or its private token file.")


if __name__ == "__main__":
    main()
