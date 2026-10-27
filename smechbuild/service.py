"""The central service: wanna-build's role plus the dak upload queue.

Pure Python with no HTTP in it, so it is testable on its own; server.py puts
HTTP in front. Every request is signed by a registered builder; see
docs/PROTOCOL.md for the message formats.
"""

import hashlib
import json
import os
import re
import shutil
import threading
import time
from contextlib import contextmanager

from . import buildd, errors, graph, ingest, recipe, registry, repo, signing, state
from .errors import SmechbuildError

CLOCK_WINDOW_S = 120
_FNAME = re.compile(r"^[A-Za-z0-9_.+~-]+$")


class AuthError(SmechbuildError):
    pass


class Forbidden(SmechbuildError):
    pass


class Conflict(SmechbuildError):
    pass


class BadRequest(SmechbuildError):
    pass


def canonical(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"))


def payload_sha256(payload) -> str:
    return hashlib.sha256(canonical(payload).encode()).hexdigest()


class Service:
    def __init__(self, cfg, reg=None, clock=time.time):
        self.cfg = cfg
        self.reg = reg or registry.Registry(cfg.builders)
        self.clock = clock
        self._refresh_lock = threading.Lock()
        for d in (cfg.incoming, cfg.logs):
            os.makedirs(d, exist_ok=True)

    @contextmanager
    def _st(self):
        st = state.State(self.cfg.db, clock=self.clock)
        try:
            yield st
        finally:
            st.close()

    # -- authentication ------------------------------------------------------
    def _auth(self, st, env, purpose, *extra):
        """Verify a signed request envelope; returns the registered Builder."""
        for k in ("builder", "ts", "nonce", "sig"):
            if not isinstance(env.get(k), (str, int)) or env.get(k) == "":
                raise BadRequest(f"missing {k}")
        b = self.reg.get(str(env["builder"]))
        if b is None or not b.enabled:
            raise AuthError("unknown or disabled builder")
        try:
            ts = int(env["ts"])
        except (TypeError, ValueError):
            raise BadRequest("bad ts") from None
        if abs(self.clock() - ts) > CLOCK_WINDOW_S:
            raise AuthError("timestamp outside the accepted window (check the builder's clock)")
        if not isinstance(env["nonce"], str) or not 8 <= len(env["nonce"]) <= 64 or "\n" in env["nonce"]:
            raise BadRequest("bad nonce")
        msg = signing.message(purpose, b.name, ts, env["nonce"], *extra)
        if not signing.verify(b.pubkey, msg, str(env["sig"])):
            raise AuthError("bad signature")
        if not st.see_nonce(f"{b.name}:{env['nonce']}", CLOCK_WINDOW_S):
            raise AuthError("replayed request")
        return b

    def _sign_job(self, job, nonce):
        body = dict(job, nonce=nonce)
        out = {"job": body}
        if self.cfg.archive_key:
            out["sig"] = signing.sign(self.cfg.archive_key, signing.message("job", canonical(body)))
        return out

    # -- planning ---------------------------------------------------------------
    def refresh(self):
        with self._refresh_lock, self._st() as st:
            return buildd.refresh(self.cfg, st)

    def maintain(self):
        """Periodic housekeeping: expire dead leases, replan, re-sign the index."""
        with self._st() as st:
            st.reap(self.cfg.max_transient_attempts)
        self.refresh()

    def resign_index(self):
        if self.cfg.archive_key:
            with repo.lock(self.cfg.repo):
                repo.write_indexes(self.cfg.repo, self.cfg.archive_key)

    # -- builder protocol -----------------------------------------------------
    def claim(self, req):
        arches = req.get("arches")
        if not isinstance(arches, list) or not arches or not all(isinstance(a, str) for a in arches):
            raise BadRequest("arches must be a non-empty list")
        with self._st() as st:
            b = self._auth(st, req, "claim", ",".join(sorted(arches)))
            if not set(arches) <= set(b.arches):
                raise Forbidden(f"{b.name} is not allowed to build {sorted(set(arches) - set(b.arches))}")
            st.reap(self.cfg.max_transient_attempts)
            job = st.claim(b.name, arches, self.cfg.lease_seconds)
            if job is not None:
                job["kind"] = "build"
                return self._sign_job(job, req["nonce"])
            v = st.claim_verification(b.name, arches, self.cfg.lease_seconds)
            if v is None:
                return {"job": None}
            bi = repo.load_buildinfo(self.cfg.repo, v["name"], v["binary_version"])
            if bi is None:
                st.finish_verification(v["id"], b.name, "error", "original buildinfo is missing")
                return {"job": None}
            return self._sign_job({
                "kind": "verify", "verification": v["id"], "name": v["name"], "arch": v["arch"],
                "version": v["version"], "binary_version": v["binary_version"], "binnmu": v["binnmu"],
                "recipe_digest": bi["recipe_digest"], "build_depends": bi["build_depends"],
                "lease_seconds": self.cfg.lease_seconds}, req["nonce"])

    def heartbeat(self, req):
        kind, ident = req.get("kind"), req.get("id")
        if kind not in ("build", "verify") or not isinstance(ident, int):
            raise BadRequest("kind must be build|verify and id an integer")
        with self._st() as st:
            b = self._auth(st, req, "heartbeat", kind, ident)
            try:
                if kind == "build":
                    st.heartbeat(ident, b.name, self.cfg.lease_seconds)
                else:
                    st.heartbeat_verification(ident, b.name, self.cfg.lease_seconds)
            except state.StateError as e:
                raise Conflict(str(e)) from None
        return {"ok": True}

    def receive_upload(self, attempt_id, filename, env, length, stream):
        """Store one uploaded file. `env` carries the signed envelope plus
        'sha256'; the file's bytes are hashed while they stream to disk."""
        if not _FNAME.match(filename) or not (filename.endswith(".spkg") or filename == "build.log"):
            raise BadRequest("only *.spkg files and build.log can be uploaded")
        limit = self.cfg.max_log if filename == "build.log" else self.cfg.max_upload
        if not 0 < length <= limit:
            raise BadRequest(f"size must be between 1 and {limit} bytes")
        sha = str(env.get("sha256", ""))
        if not re.fullmatch(r"[0-9a-f]{64}", sha):
            raise BadRequest("sha256 must be 64 lowercase hex digits")
        with self._st() as st:
            b = self._auth(st, env, "upload", attempt_id, filename, length, sha)
            try:
                st.holds(attempt_id, b.name)
            except state.StateError as e:
                raise Conflict(str(e)) from None
        d = os.path.join(self.cfg.incoming, str(attempt_id))
        os.makedirs(d, exist_ok=True)
        part = os.path.join(d, filename + ".part")
        h, remaining = hashlib.sha256(), length
        try:
            with open(part, "wb") as f:
                while remaining:
                    chunk = stream.read(min(1 << 20, remaining))
                    if not chunk:
                        raise BadRequest("connection closed before the full body arrived")
                    h.update(chunk)
                    f.write(chunk)
                    remaining -= len(chunk)
            if h.hexdigest() != sha:
                raise BadRequest("body does not match X-Content-SHA256")
            os.replace(part, os.path.join(d, filename))
        finally:
            if os.path.exists(part):
                os.unlink(part)
        return {"ok": True, "sha256": sha}

    def finish(self, req):
        payload = req.get("payload")
        result = req.get("result")
        attempt_id = req.get("attempt")
        if not isinstance(payload, dict) or not isinstance(attempt_id, int):
            raise BadRequest("need integer attempt and object payload")
        if result not in ("ok", "permanent", "transient"):
            raise BadRequest("result must be ok|permanent|transient")
        with self._st() as st:
            b = self._auth(st, req, "finish", attempt_id, result, payload_sha256(payload))
            try:
                a = st.holds(attempt_id, b.name)
            except state.StateError as e:
                raise Conflict(str(e)) from None
            row = st.get(a["name"], a["arch"])
            inc = os.path.join(self.cfg.incoming, str(attempt_id))
            log_path = log_sha = None
            logf = os.path.join(inc, "build.log")
            if os.path.isfile(logf):
                log_path = os.path.join(self.cfg.logs, f"{attempt_id}.log")
                shutil.copyfile(logf, log_path)
                with open(log_path, "rb") as f:
                    log_sha = hashlib.sha256(f.read()).hexdigest()
            reason = str(payload.get("reason", ""))[:2000]
            outcome, detail = result, reason
            bver = None
            if result == "ok":
                try:
                    recipes = recipe.load_all(self.cfg.pkgs)
                    ingest.ingest_build(self.cfg, row, a, payload, inc, recipes)
                    bver = payload["buildinfo"]["version"]
                except ingest.IngestRejected as e:
                    outcome, detail = "rejected", str(e)
                except SmechbuildError as e:
                    outcome, detail = "rejected", f"ingest failed: {e}"
            how = st.finish_attempt(attempt_id, b.name, outcome, detail, binary_version=bver,
                                    log_path=log_path, log_sha256=log_sha,
                                    max_transient=self.cfg.max_transient_attempts)
            if outcome == "ok" and self.cfg.verify_builds:
                st.queue_verification(st.attempt(attempt_id), bver)
        shutil.rmtree(inc, ignore_errors=True)
        self.refresh()
        return {"outcome": outcome, "state": how, "detail": detail}

    def finish_verify(self, req):
        vid, payload = req.get("verification"), req.get("payload")
        if not isinstance(vid, int) or not isinstance(payload, dict):
            raise BadRequest("need integer verification and object payload")
        with self._st() as st:
            b = self._auth(st, req, "finish-verify", vid, payload_sha256(payload))
            v = st.get_verification(vid)
            if v is None or v["state"] != "running" or v["verifier"] != b.name:
                raise Conflict("verification is not running under this builder")
            if payload.get("error"):
                st.finish_verification(vid, b.name, "error", str(payload["error"])[:2000])
                return {"state": "error"}
            bi = repo.load_buildinfo(self.cfg.repo, v["name"], v["binary_version"])
            got = payload.get("outputs")
            if bi is None or not isinstance(got, dict):
                st.finish_verification(vid, b.name, "error", "no original buildinfo or no outputs")
                return {"state": "error"}
            want = {o["name"]: o["sha256"] for o in bi["outputs"]}
            diff = sorted(n for n in want if got.get(n) != want[n])
            if diff:
                st.finish_verification(vid, b.name, "mismatch",
                                       f"{b.name} rebuilt {v['binary_version']} and differs in: {', '.join(diff)}")
                return {"state": "mismatch", "differs": diff}
            st.finish_verification(vid, b.name, "ok", f"reproduced by {b.name}")
            return {"state": "ok"}

    # -- read-only ------------------------------------------------------------
    def status(self):
        with self._st() as st:
            rows = st.all()
            counts = {}
            for r in rows:
                counts[r["state"]] = counts.get(r["state"], 0) + 1
            ver = {}
            for v in st.verifications():
                ver[v["state"]] = ver.get(v["state"], 0) + 1
            return {"sources": counts, "verifications": ver,
                    "attention": [{"name": r["name"], "state": r["state"], "reason": r["reason"][:200]}
                                  for r in rows if r["state"] in ("failed", "blocked")]}
