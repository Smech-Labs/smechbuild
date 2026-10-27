"""A builder host: claims work from the service, builds, uploads. The remote
counterpart of buildd.py; many of these can run against one service."""

import hashlib
import os
import shutil
import threading
import time
import traceback

from . import build as build_mod
from . import client as client_mod
from . import errors, mirror
from . import recipe as recipe_mod
from .errors import SmechbuildError


def _heartbeats(client, kind, ident, period, lost):
    def loop(stop):
        while not stop.wait(period):
            try:
                client.heartbeat(kind, ident)
            except client_mod.ClientError as e:
                if not e.transient:      # the service took the work away
                    lost.set()
                    return
    stop = threading.Event()
    t = threading.Thread(target=loop, args=(stop,), daemon=True)
    t.start()
    return stop


def _view(cfg):
    pub = None
    if cfg.archive_pubkey:
        with open(cfg.archive_pubkey) as f:
            pub = f.read()
    return mirror.HttpView(cfg.server.rstrip("/") + "/repo", cfg.mirror_cache, archive_pubkey=pub,
                           allow_unsigned=cfg.allow_unsigned)


def do_build(cfg, client, job, log):
    attempt = job["attempt"]
    lost = threading.Event()
    hb = _heartbeats(client, "build", attempt, max(5, job["lease_seconds"] // 3), lost)
    workname = f"{job['name']}_a{attempt}"
    wd = os.path.join(cfg.work, workname)
    try:
        recipes = recipe_mod.load_all(cfg.pkgs)
        r = recipes.get(job["name"])
        if r is None or recipe_mod.digest(r) != job["digest"]:
            client.finish(attempt, "transient", {"reason": "this builder's recipe checkout differs from "
                                                           "the service's; update it and it will be retried"})
            return
        try:
            outputs, buildinfo, log_path = build_mod.build(cfg, r, _view(cfg), binnmu=job["binnmu"],
                                                           log=log, workname=workname)
        except SmechbuildError as e:
            _upload_log(client, attempt, os.path.join(wd, "build.log"))
            client.finish(attempt, errors.classify(e), {"reason": str(e)[:2000]})
            log(f"[{job['name']}] FAILED ({errors.classify(e)}): {e}")
            return
        files = {}
        for p in outputs:
            files[os.path.basename(p)] = client.upload(attempt, p)
        _upload_log(client, attempt, log_path)
        if lost.is_set():
            log(f"[{job['name']}] lease was lost during the build; the result will be refused")
        res = client.finish(attempt, "ok", {"files": files, "buildinfo": buildinfo})
        log(f"[{job['name']}] {res['outcome']}: {res['detail'] or buildinfo['version']}")
        if res["outcome"] == "ok":
            shutil.rmtree(wd, ignore_errors=True)
    except Exception as e:  # noqa: BLE001 - report a builder-side bug instead of vanishing
        if isinstance(e, SmechbuildError) and e.transient:
            raise
        tb = traceback.format_exc()
        log(f"[{job['name']}] builder error:\n{tb}")
        try:
            client.finish(attempt, "transient", {"reason": "builder error: " + tb[-1500:]})
        except client_mod.ClientError:
            pass
    finally:
        hb.set()


def _upload_log(client, attempt, path):
    if os.path.isfile(path) and os.path.getsize(path) > 0:
        try:
            client.upload(attempt, path, "build.log")
        except client_mod.ClientError:
            pass  # a lost log must not turn a result into a different result


def do_verify(cfg, client, job, log):
    vid = job["verification"]
    lost = threading.Event()
    hb = _heartbeats(client, "verify", vid, max(5, job["lease_seconds"] // 3), lost)
    workname = f"verify_{job['name']}_v{vid}"
    try:
        recipes = recipe_mod.load_all(cfg.pkgs)
        r = recipes.get(job["name"])
        if r is None or recipe_mod.digest(r) != job["recipe_digest"]:
            client.finish_verify(vid, {"error": "this builder's recipe checkout differs from the original build's"})
            return
        try:
            _outs, buildinfo, _lp = build_mod.build(cfg, r, _view(cfg), binnmu=job["binnmu"],
                                                    pinned=job["build_depends"], log=log, workname=workname)
        except SmechbuildError as e:
            client.finish_verify(vid, {"error": str(e)[:1500]})
            return
        res = client.finish_verify(vid, {"outputs": {o["name"]: o["sha256"] for o in buildinfo["outputs"]}})
        log(f"[{job['name']}] verification of {job['binary_version']}: {res['state']}")
        shutil.rmtree(os.path.join(cfg.work, workname), ignore_errors=True)
    finally:
        hb.set()


def run(cfg, once=False, poll=30, log=print, stop=None):
    if not (cfg.server and cfg.builder_name and cfg.builder_key):
        raise ValueError("builder needs server, builder_name and builder_key in the config")
    pub = None
    if cfg.archive_pubkey:
        with open(cfg.archive_pubkey) as f:
            pub = f.read()
    client = client_mod.Client(cfg.server, cfg.builder_name, cfg.builder_key, archive_pubkey=pub)
    while not (stop and stop.is_set()):
        try:
            job = client.claim([cfg.arch])
        except client_mod.ClientError as e:
            log(f"claim failed: {e}")
            if once:
                return 1
            time.sleep(poll)
            continue
        if job is None:
            if once:
                return 0
            time.sleep(poll)
            continue
        log(f"claimed {job['kind']} {job['name']} {job.get('binary_version') or job['version']}")
        try:
            (do_build if job["kind"] == "build" else do_verify)(cfg, client, job, log)
        except client_mod.ClientError as e:
            log(f"could not report: {e}")
        if once:
            return 0
    return 0
