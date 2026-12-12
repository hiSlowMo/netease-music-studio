"""MCP Apps resource and fixed iPhone song destinations."""

from pathlib import Path
from urllib.parse import urlencode

_APP_ORIGIN = "https://m.music.163.com"
_WEB_ORIGIN = "https://y.music.163.com"
WIDGET_RESOURCE = {
    "uri": "ui://widget/netease-iphone-v1.html",
    "name": "NetEase Music on iPhone",
    "description": "An inline song card with official artwork and a button to open NetEase Music.",
    "mimeType": "text/html;profile=mcp-app",
}
WIDGET_TOOL_META = {
    "ui": {"resourceUri": WIDGET_RESOURCE["uri"], "visibility": ["model"]},
    "openai/outputTemplate": WIDGET_RESOURCE["uri"],
}
HANDOFF_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "target": {"const": "ios"},
        "status": {"const": "awaiting_user"},
        "track": {
            "type": "object",
            "properties": {
                "song_id": {"type": "integer", "minimum": 1},
                "title": {"type": ["string", "null"]},
                "artist": {"type": "string"},
                "album": {"type": "string"},
                "album_id": {"type": "integer", "minimum": 1},
                "cover_url": {"type": "string"},
                "duration_seconds": {"type": "number"},
            },
            "required": ["song_id"],
        },
        "requires_user_action": {"const": True},
        "playback_verified": {"const": False},
        "url": {"type": "string", "format": "uri"},
        "web_url": {"type": "string", "format": "uri"},
        "app_url": {"type": "string", "format": "uri"},
        "note": {"type": "string"},
    },
    "required": ["target", "status", "track", "requires_user_action", "playback_verified",
                 "url", "web_url", "app_url", "note"],
}


def iphone_song_links(song_id):
    app_url = f"orpheus://song/{song_id}"
    query = urlencode({"scheme": app_url})
    return {"url": f"{_APP_ORIGIN}/m/applink/?{query}", "web_url": f"{_WEB_ORIGIN}/m/song?id={song_id}",
            "app_url": app_url}


_WIDGET_HTML_CACHE = None


def read_widget(public_url):
    global _WIDGET_HTML_CACHE
    if _WIDGET_HTML_CACHE is None:
        _WIDGET_HTML_CACHE = Path(__file__).with_name("playback_widget.html").read_text(encoding="utf-8")
    html = _WIDGET_HTML_CACHE
    ui = {"prefersBorder": True, "csp": {"connectDomains": [], "resourceDomains": []}}
    if public_url:
        ui["domain"] = public_url
    return {
        "uri": WIDGET_RESOURCE["uri"], "mimeType": WIDGET_RESOURCE["mimeType"], "text": html,
        "_meta": {
            "ui": ui,
            "openai/ui": {"availableDisplayModes": ["inline"]},
            "openai/widgetDescription": "Shows the selected track and a user-clicked iPhone link. "
                                        "Does not start or confirm playback.",
            "openai/widgetCSP": {"connect_domains": [], "resource_domains": [],
                                 "redirect_domains": [_APP_ORIGIN, _WEB_ORIGIN]},
        },
    }
