"""Read-only browser source for the primary live subtitles."""

import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from time import monotonic


_HOST = "127.0.0.1"
_EMPTY_CAPTION = {"original": "", "translation": ""}


class _BrowserSourceHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.headers.get("Host") != f"{_HOST}:{self.server.server_port}":
            self.send_error(400)
            return
        if self.path == "/":
            content = self.server.page
            content_type = "text/html"
        elif self.path == "/caption":
            content = json.dumps(self.server.snapshot(), ensure_ascii=False).encode("utf-8")
            content_type = "application/json"
        else:
            self.send_error(404)
            return

        self.send_response(200)
        self.send_header("Content-Type", f"{content_type}; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        try:
            self.end_headers()
            self.wfile.write(content)
        except (BrokenPipeError, ConnectionResetError):
            # OBS may unload the page when the scene changes.
            pass

    def log_message(self, *_):
        # A browser source polls even while there is no speech.
        pass


class _BrowserSourceHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = os.name != "nt"

    def __init__(self, port, snapshot):
        self.page = Path(__file__).with_name("obs_subtitles.html").read_bytes()
        self.snapshot = snapshot
        super().__init__((_HOST, port), _BrowserSourceHandler)


class ObsSubtitleServer:
    def __init__(self, port=8766):
        self._port = port
        self._server = None
        self._lock = threading.Lock()
        self._show_original = True
        self._hide_after = 5
        self._last_id = 0
        self._caption = None

    def configure(self, show_original, hide_after):
        with self._lock:
            self._show_original = show_original
            self._hide_after = hide_after

    def start(self, after_msg_id=0):
        """Start or reuse the listener from the GUI thread."""
        with self._lock:
            if self._server is None:
                server = _BrowserSourceHTTPServer(self._port, self._snapshot)
                self._last_id = after_msg_id
                self._server = server
                threading.Thread(
                    target=server.serve_forever,
                    kwargs={"poll_interval": 0.1},
                    name="OBS browser source",
                    daemon=True,
                ).start()
            return f"http://{_HOST}:{self._server.server_port}/"

    def stop(self):
        with self._lock:
            server = self._server
            self._server = None
            self._caption = None
        if server is not None:
            server.shutdown()
            server.server_close()

    def publish(self, msg_id, original, translation):
        if not translation:
            return
        with self._lock:
            # Translation jobs can finish out of order. Keep the latest utterance.
            if self._server is not None and msg_id > self._last_id:
                self._last_id = msg_id
                self._caption = (original, translation, monotonic())

    def _snapshot(self):
        with self._lock:
            if self._caption is None:
                return _EMPTY_CAPTION
            original, translation, published_at = self._caption
            if self._hide_after > 0 and monotonic() - published_at >= self._hide_after:
                self._caption = None
                return _EMPTY_CAPTION
            return {
                "original": original if self._show_original and original != translation else "",
                "translation": translation,
            }
