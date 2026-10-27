"""Builder-side API client: signs every request with the builder's key."""

import hashlib
import json
import os
import secrets
import time
import urllib.error
import urllib.request

from . import signing
from .errors import SmechbuildError
from .service import canonical, payload_sha256


class ClientError(SmechbuildError):
    pass


class Client:
    def __init__(self, server, name, key_path, archive_pubkey=None, timeout=60, clock=time.time):
        self.base = server.rstrip("/")
        self.name = name
        self.key = key_path
        self.pubkey = archive_pubkey
        self.timeout = timeout
        self.clock = clock

    def _env(self, purpose, *extra):
        ts, nonce = int(self.clock()), secrets.token_hex(16)
        sig = signing.sign(self.key, signing.message(purpose, self.name, ts, nonce, *extra))
        return {"builder": self.name, "ts": ts, "nonce": nonce, "sig": sig}

    def _request(self, req):
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            try:
                msg = json.loads(e.read()).get("error", "")
            except ValueError:
                msg = ""
            # 409 means our lease is gone and 4xx means we are wrong: retrying the
            # same request will not help. 5xx may pass.
            raise ClientError(f"server said {e.code}: {msg}", transient=e.code >= 500) from None
        except OSError as e:
            raise ClientError(f"cannot reach the service: {e}", transient=True) from None

    def _post(self, path, body):
        req = urllib.request.Request(self.base + path, data=json.dumps(body).encode(), method="POST",
                                     headers={"Content-Type": "application/json"})
        return self._request(req)

    # -- calls ------------------------------------------------------------------
    def claim(self, arches):
        env = self._env("claim", ",".join(sorted(arches)))
        resp = self._post("/v1/claim", {**env, "arches": list(arches)})
        job = resp.get("job")
        if job is None:
            return None
        if self.pubkey:
            sig = resp.get("sig", "")
            if not signing.verify(self.pubkey, signing.message("job", canonical(job)), sig):
                raise ClientError("the job response is not signed by the archive key")
        if job.get("nonce") != env["nonce"]:
            raise ClientError("the job response answers a different request (replay?)")
        return job

    def heartbeat(self, kind, ident):
        env = self._env("heartbeat", kind, ident)
        return self._post("/v1/heartbeat", {**env, "kind": kind, "id": ident})

    def upload(self, attempt, path, filename=None):
        filename = filename or os.path.basename(path)
        size = os.path.getsize(path)
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        sha = h.hexdigest()
        env = self._env("upload", attempt, filename, size, sha)
        with open(path, "rb") as f:
            req = urllib.request.Request(
                f"{self.base}/v1/upload/{attempt}/{filename}", data=f, method="PUT",
                headers={"Content-Length": str(size), "X-Content-SHA256": sha, "X-Builder": env["builder"],
                         "X-Timestamp": str(env["ts"]), "X-Nonce": env["nonce"], "X-Signature": env["sig"]})
            self._request(req)
        return sha

    def finish(self, attempt, result, payload):
        env = self._env("finish", attempt, result, payload_sha256(payload))
        return self._post("/v1/finish", {**env, "attempt": attempt, "result": result, "payload": payload})

    def finish_verify(self, verification, payload):
        env = self._env("finish-verify", verification, payload_sha256(payload))
        return self._post("/v1/finish-verify", {**env, "verification": verification, "payload": payload})
