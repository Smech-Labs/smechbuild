"""A self-contained service environment for protocol tests. The build itself is
faked (a real .spkg is produced without podman) so these tests exercise the
trust boundary, not the compiler."""

import json
import os
import tempfile
import threading
from unittest import mock

from smechbuild import build as build_mod
from smechbuild import config, recipe, repo, server, service, signing, spkg
from tests.helpers import write_recipe


class Env:
    def __init__(self, verify_builds=True):
        self.tmp = tempfile.TemporaryDirectory()
        t = self.tmp.name
        self.t = t
        self.pkgs = os.path.join(t, "pkgs")
        os.makedirs(self.pkgs)
        write_recipe(self.pkgs, "libfoo", packages={"libfoo1": ["usr/share/libfoo1/*"]})
        write_recipe(self.pkgs, "app", build_depends="libfoo1", packages={"app": ["usr/share/app/*"]})
        self.keys = os.path.join(t, "keys")
        for k in ("archive", "b1", "b2", "b3"):
            signing.generate_key(os.path.join(self.keys, k))
        with open(os.path.join(t, "builders.toml"), "w") as f:
            f.write('[builders.b1]\npubkey = "keys/b1.pub"\n'
                    '[builders.b2]\npubkey = "keys/b2.pub"\n'
                    '[builders.b4]\npubkey = "keys/b3.pub"\nenabled = false\n'
                    '[builders.arm]\npubkey = "keys/b3.pub"\narches = ["aarch64"]\n')
        with open(os.path.join(t, "smechbuild.toml"), "w") as f:
            f.write(f'pkgs = "pkgs"\nrepo = "repo"\nwork = "work"\ncache = "cache"\ndb = "q.db"\n'
                    f'archive_key = "keys/archive"\narchive_pubkey = "keys/archive.pub"\n'
                    f'listen = "127.0.0.1:0"\nverify_builds = {str(verify_builds).lower()}\n'
                    f'mirror_cache = "mirror"\nserver = "http://127.0.0.1:1"\n')
        self.cfg = config.load(os.path.join(t, "smechbuild.toml"))
        self.svc = service.Service(self.cfg)
        self.svc.refresh()
        self.svc.resign_index()
        self.archive_pub = signing.read_text(os.path.join(self.keys, "archive.pub"))
        self.srv = None

    def key(self, name):
        return os.path.join(self.keys, name)

    def start_http(self):
        self.srv = server.create(self.svc, host="127.0.0.1", port=0)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        return f"http://127.0.0.1:{self.srv.server_address[1]}"

    def close(self):
        if self.srv:
            self.srv.shutdown()
            self.srv.server_close()
        self.tmp.cleanup()

    # -- a signed request, built by hand so tests can break it -----------------
    def envelope(self, builder, purpose, *extra, key=None, ts=None, nonce=None):
        import secrets, time
        ts = int(time.time()) if ts is None else ts
        nonce = nonce or secrets.token_hex(16)
        sig = signing.sign(self.key(key or builder), signing.message(purpose, builder, ts, nonce, *extra))
        return {"builder": builder, "ts": ts, "nonce": nonce, "sig": sig}

    def claim(self, builder="b1", arches=("x86_64",), **kw):
        env = self.envelope(builder, "claim", ",".join(sorted(arches)), **kw)
        return self.svc.claim({**env, "arches": list(arches)})


def fake_build(env, salt=""):
    """Stands in for build.build: a real, deterministic .spkg per package."""
    def build(cfg, r, view, binnmu=0, pinned=None, log=print, workname=None):
        bver = build_mod.binary_version(r, binnmu)
        out = os.path.join(cfg.work, workname or f"{r.name}_{bver}", "out")
        os.makedirs(out, exist_ok=True)
        published = repo.scan(cfg.repo)
        deps = []
        for d in r.build_depends:
            name = d.split()[0]
            for (n, v), info in published.items():
                if n == name:
                    deps.append({"name": n, "version": v, "sha256": info["sha256"],
                                 "abi": info["control"]["abi"]})
        if pinned is not None:
            deps = pinned
        outputs, records = [], []
        for pkg in r.packages:
            pd = os.path.join(out, "payload-" + pkg.name)
            os.makedirs(os.path.join(pd, "usr/share", pkg.name), exist_ok=True)
            with open(os.path.join(pd, "usr/share", pkg.name, "data"), "w") as f:
                f.write(f"{pkg.name} {bver} {salt}\n")
            path = os.path.join(out, f"{pkg.name}_{bver}.spkg")
            spkg.write(path, {"name": pkg.name, "version": bver, "architecture": "x86_64", "source": r.name,
                              "depends": "", "provides": "", "conflicts": "", "abi": "abi-" + pkg.name,
                              "sonames": ""}, pd)
            outputs.append(path)
            records.append({"name": pkg.name, "sha256": spkg.file_sha256(path), "abi": "abi-" + pkg.name})
        log_path = os.path.join(out, "build.log")
        with open(log_path, "w") as f:
            f.write(f"fake build of {r.name} {bver}\n")
        bi = {"source": r.name, "version": bver, "source_version": r.full_version, "binnmu": binnmu,
              "arch": cfg.arch, "recipe_digest": recipe.digest(r), "builder_digest": build_mod.builder_digest(),
              "sources": [], "build_depends": deps, "triplet": "", "image": "fake", "jobs": 1,
              "outputs": records}
        return outputs, bi, log_path
    return mock.patch.object(build_mod, "build", build)
