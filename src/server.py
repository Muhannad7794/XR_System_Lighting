"""
server.py

HTTP interface of the lighting node.

    GET  /status                 state of the node and number of the last result
    GET  /results/<n>/<file>     a file of result <n>
    GET  /results/latest/<file>  a file of the last result
    POST /capture                start a capture
    POST /scan                   start a new scan
    POST /scan?add=1             add a view to the last scan
    POST /scan?sweep=1           scan while the rig moves, until POST /scan/stop

A request that starts a job returns at once with code 202. The progress is read
from /status. While a job is running, further requests are refused with code 409.

There is no password. The node belongs on a trusted local network.
"""

import json
import re
import shutil
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

CONTENT_TYPES = {
    "lights.json": "application/json",
    "report.json": "application/json",
    "sky.exr": "image/x-exr",
    "environment.exr": "image/x-exr",
    "merged_fisheye.exr": "image/x-exr",
    "preview.jpg": "image/jpeg",
}
RESULT_PATH = re.compile(r"^/results/(latest|\d+)/([\w.]+)$")


def make_server(node, port):
    """Returns an HTTP server that forwards requests to the node."""

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = 30

        def do_GET(self):
            path = urlsplit(self.path).path
            if path == "/status":
                return self._send_json(200, node.status())
            match = RESULT_PATH.match(path)
            if match and match.group(2) in CONTENT_TYPES:
                return self._send_file(match.group(1), match.group(2))
            return self._send_json(404, {"error": "unknown address"})

        def do_POST(self):
            # The body is not used, but must be read to keep the connection in
            # a defined state.
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            url = urlsplit(self.path)
            if url.path == "/capture":
                job = node.start_capture()
            elif url.path == "/scan":
                options = parse_qs(url.query)
                add = options.get("add", ["0"])[0] == "1"
                sweep = options.get("sweep", ["0"])[0] == "1"
                job = node.start_scan(add, sweep)
            elif url.path == "/scan/stop":
                node.stop_sweep()
                return self._send_json(200, {"stopped": True})
            else:
                return self._send_json(404, {"error": "unknown address"})
            if job is None:
                return self._send_json(409, {"error": "busy", "job": node.status()["job"]})
            return self._send_json(202, {"job": job})

        def _send_json(self, code, data):
            body = json.dumps(data).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _send_file(self, number, name):
            path = node.result_file(number, name)
            try:
                handle = open(path, "rb") if path is not None else None
            except FileNotFoundError:
                handle = None
            if handle is None:
                return self._send_json(404, {"error": "no such result"})
            with handle:
                size = handle.seek(0, 2)
                handle.seek(0)
                self.send_response(200)
                self.send_header("Content-Type", CONTENT_TYPES[name])
                self.send_header("Content-Length", str(size))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                shutil.copyfileobj(handle, self.wfile)

        def log_message(self, *_args):
            # The renderer asks for the status continuously; logging every
            # request would hide the messages of the node.
            pass

    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    server.daemon_threads = True
    return server
