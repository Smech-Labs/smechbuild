"""HTTP front for the service. Put TLS in front of it (nginx, or --tls-cert) in
production; request integrity does not depend on TLS because every request is
signed, but job responses and the repository do.

  GET  /v1/status
  POST /v1/claim  /v1/heartbeat  /v1/finish  /v1/finish-verify
  PUT  /v1/upload/<attempt>/<filename>
  GET  /repo/<path>            read-only static repository
"""

import json
import os
import ssl
import threading
import time
import traceback
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import service as svc
from .errors import SmechbuildError

MAX_JSON = 4 * 1024 * 1024
_STATUS = {svc.AuthError: 401, svc.Forbidden: 403, svc.Conflict: 409, svc.BadRequest: 400}


def make_handler(service):
    cfg = service.cfg
    repo_root = os.path.realpath(cfg.repo)

    class Handler(BaseHTTPRequestHandler):
        server_version = "smechbuild"
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            print(f"{self.address_string()} {fmt % args}", flush=True)

        def _send(self, code, obj):
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _fail(self, exc):
            for cls, code in _STATUS.items():
                if isinstance(exc, cls):
                    return self._send(code, {"error": str(exc)})
            if isinstance(exc, SmechbuildError):
                return self._send(422, {"error": str(exc)})
            print(traceback.format_exc(), flush=True)
            return self._send(500, {"error": "internal error"})

        def _json_body(self):
            try:
                n = int(self.headers.get("Content-Length", ""))
            except ValueError:
                raise svc.BadRequest("Content-Length required") from None
            if not 0 < n <= MAX_JSON:
                raise svc.BadRequest("body too large or empty")
            try:
                obj = json.loads(self.rfile.read(n))
            except ValueError:
                raise svc.BadRequest("body is not JSON") from None
            if not isinstance(obj, dict):
                raise svc.BadRequest("body must be a JSON object")
            return obj

        def do_POST(self):
            routes = {"/v1/claim": service.claim, "/v1/heartbeat": service.heartbeat,
                      "/v1/finish": service.finish, "/v1/finish-verify": service.finish_verify}
            try:
                fn = routes.get(self.path)
                if fn is None:
                    return self._send(404, {"error": "not found"})
                self._send(200, fn(self._json_body()))
            except Exception as e:  # noqa: BLE001 - mapped to a status code in _fail
                self._fail(e)

        def do_PUT(self):
            try:
                parts = urllib.parse.unquote(self.path).split("/")
                if len(parts) != 5 or parts[:3] != ["", "v1", "upload"] or not parts[3].isdigit():
                    return self._send(404, {"error": "not found"})
                h = self.headers
                env = {"builder": h.get("X-Builder", ""), "ts": h.get("X-Timestamp", ""),
                       "nonce": h.get("X-Nonce", ""), "sig": h.get("X-Signature", ""),
                       "sha256": h.get("X-Content-SHA256", "")}
                try:
                    length = int(h.get("Content-Length", ""))
                except ValueError:
                    raise svc.BadRequest("Content-Length required") from None
                self._send(200, service.receive_upload(int(parts[3]), parts[4], env, length, self.rfile))
            except Exception as e:  # noqa: BLE001
                self._fail(e)

        def do_GET(self):
            try:
                path = urllib.parse.unquote(self.path.split("?", 1)[0])
                if path == "/v1/status":
                    return self._send(200, service.status())
                if path.startswith("/repo/"):
                    full = os.path.realpath(os.path.join(repo_root, path[len("/repo/"):]))
                    rel = os.path.relpath(full, repo_root)
                    if (rel.startswith("..") or rel.split(os.sep)[0].startswith(".")
                            or not os.path.isfile(full)):
                        return self._send(404, {"error": "not found"})
                    size = os.path.getsize(full)
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(size))
                    self.end_headers()
                    with open(full, "rb") as f:
                        while chunk := f.read(1 << 20):
                            self.wfile.write(chunk)
                    return None
                self._send(404, {"error": "not found"})
            except Exception as e:  # noqa: BLE001
                self._fail(e)

    return Handler


def create(service, host=None, port=None, tls_cert=None, tls_key=None):
    h, _, p = service.cfg.listen.partition(":")
    srv = ThreadingHTTPServer((host or h, port if port is not None else int(p)), make_handler(service))
    srv.daemon_threads = True
    if tls_cert:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(tls_cert, tls_key)
        srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
    return srv


def housekeeping(service, stop, interval=60, resign_every=6 * 3600, log=print):
    last_sign = 0.0
    while not stop.wait(interval):
        try:
            service.maintain()
            if time.time() - last_sign > resign_every:
                service.resign_index()
                last_sign = time.time()
        except Exception:  # noqa: BLE001 - keep the loop alive, say what happened
            log("housekeeping failed:\n" + traceback.format_exc())


def serve(service, log=print, tls_cert=None, tls_key=None):
    srv = create(service, tls_cert=tls_cert, tls_key=tls_key)
    service.refresh()
    service.resign_index()
    stop = threading.Event()
    threading.Thread(target=housekeeping, args=(service, stop), kwargs={"log": log}, daemon=True).start()
    log(f"smechbuild service listening on {srv.server_address[0]}:{srv.server_address[1]}")
    try:
        srv.serve_forever()
    finally:
        stop.set()
        srv.server_close()
