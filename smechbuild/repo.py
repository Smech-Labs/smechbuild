"""The published repository.

  pool/<name>_<version>.spkg        immutable once published
  pool/<name>_<version>.spkg.json   sidecar: control fields, sha256, size
  <name>.spkg                       latest of each package (what spk downloads)
  index.txt, index.meta             indexes; index.meta pins every package's sha256
  index.txt.sig, index.meta.sig     Ed25519 signatures when an archive key is set
  buildinfo/<source>_<version>.json what each build used
"""

import fcntl
import glob
import json
import os
import shutil
import time
from contextlib import contextmanager

from . import signing, spkg, version
from .errors import SmechbuildError


class RepoError(SmechbuildError):
    pass


@contextmanager
def lock(repo_dir):
    os.makedirs(repo_dir, exist_ok=True)
    with open(os.path.join(repo_dir, ".lock"), "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def _atomic_write(path, data):
    tmp = path + ".tmp"
    mode = "wb" if isinstance(data, bytes) else "w"
    with open(tmp, mode) as f:
        f.write(data)
    os.replace(tmp, path)


def pool_file(repo_dir, name, ver):
    return os.path.join(repo_dir, "pool", f"{name}_{ver}.spkg")


def _sidecar(path, create=True):
    side = path + ".json"
    if os.path.exists(side):
        with open(side) as f:
            return json.load(f)
    if not create:
        return None
    info = {"control": spkg.read_control(path), "sha256": spkg.file_sha256(path), "size": os.path.getsize(path)}
    _atomic_write(side, json.dumps(info, sort_keys=True))
    return info


def scan(repo_dir):
    """{(name, version): {"control", "sha256", "size"}} for everything in pool/."""
    out = {}
    for p in sorted(glob.glob(os.path.join(repo_dir, "pool", "*.spkg"))):
        info = _sidecar(p)
        out[(info["control"]["name"], info["control"]["version"])] = info
    return out


def write_indexes(repo_dir, sign_key=None):
    """Regenerate index.txt (latest per name) and index.meta (every version)."""
    pkgs = scan(repo_dir)
    latest = {}
    for (name, ver) in pkgs:
        if name not in latest or version.compare(ver, latest[name]) > 0:
            latest[name] = ver
    for name, ver in latest.items():
        tmp = os.path.join(repo_dir, f"{name}.spkg.tmp")
        shutil.copyfile(pool_file(repo_dir, name, ver), tmp)
        os.replace(tmp, os.path.join(repo_dir, f"{name}.spkg"))
    txt = "".join(f"{n} {v}\n" for n, v in sorted(latest.items()))
    stanzas = []
    for (name, ver), info in sorted(pkgs.items(), key=lambda kv: (kv[0][0], version.sort_key(kv[0][1]))):
        c = info["control"]
        stanzas.append(
            f"name: {name}\nversion: {ver}\ndepends: {c.get('depends', '')}\n"
            f"provides: {c.get('provides', '')}\nconflicts: {c.get('conflicts', '')}\n"
            f"source: {c.get('source', '')}\nabi: {c.get('abi', '')}\n"
            f"sha256: {info['sha256']}\nsize: {info['size']}\n")
    # A header stanza (no name/version, so spk ignores it) lets mirrors refuse a
    # stale signed index: freeze and rollback protection, like Debian's Valid-Until.
    header = f"format: 1\ngenerated: {int(time.time())}\n"
    meta = "\n".join([header, *stanzas])
    for fname, content in (("index.txt", txt), ("index.meta", meta)):
        _atomic_write(os.path.join(repo_dir, fname), content)
        sig_path = os.path.join(repo_dir, fname + ".sig")
        if sign_key:
            _atomic_write(sig_path, signing.sign(sign_key, signing.index_message(fname, content.encode())) + "\n")
        elif os.path.exists(sig_path):
            os.unlink(sig_path)  # a stale signature over an old index would be worse than none


def publish(repo_dir, outputs, buildinfo, sign_key=None):
    """Add built packages. A (name, version) that exists is immutable: publishing
    identical bytes again is fine, different bytes are refused."""
    with lock(repo_dir):
        os.makedirs(os.path.join(repo_dir, "pool"), exist_ok=True)
        os.makedirs(os.path.join(repo_dir, "buildinfo"), exist_ok=True)
        staged = []
        for path in outputs:
            c = spkg.read_control(path)
            dest = pool_file(repo_dir, c["name"], c["version"])
            new_sha = spkg.file_sha256(path)
            if os.path.exists(dest):
                if spkg.file_sha256(dest) != new_sha:
                    raise RepoError(f"{c['name']} {c['version']} is already published with different content; "
                                    "published versions are immutable (a rebuild needs a new +bN version)")
                continue
            staged.append((path, dest, c, new_sha))
        for path, dest, c, new_sha in staged:
            shutil.copyfile(path, dest + ".tmp")
            os.replace(dest + ".tmp", dest)
            _atomic_write(dest + ".json", json.dumps(
                {"control": c, "sha256": new_sha, "size": os.path.getsize(dest)}, sort_keys=True))
        _atomic_write(
            os.path.join(repo_dir, "buildinfo", f"{buildinfo['source']}_{buildinfo['version']}.json"),
            json.dumps(buildinfo, indent=2, sort_keys=True) + "\n")
        write_indexes(repo_dir, sign_key)


def index_generated(meta_text):
    """The `generated` timestamp of an index.meta, or None."""
    head = meta_text.split("\n\n", 1)[0]
    for line in head.splitlines():
        if line.startswith("generated:"):
            try:
                return int(line.split(":", 1)[1])
            except ValueError:
                return None
    return None


def load_buildinfos(repo_dir):
    """{source: buildinfo of its highest published binary version}."""
    best = {}
    for p in glob.glob(os.path.join(repo_dir, "buildinfo", "*.json")):
        with open(p) as f:
            bi = json.load(f)
        s = bi["source"]
        if s not in best or version.compare(bi["version"], best[s]["version"]) > 0:
            best[s] = bi
    return best


def load_buildinfo(repo_dir, source, ver):
    p = os.path.join(repo_dir, "buildinfo", f"{source}_{ver}.json")
    if not os.path.isfile(p):
        return None
    with open(p) as f:
        return json.load(f)


def load_repo_state(repo_dir):
    """{binary name: {"version", "abi", "source"}} for the latest of each name."""
    out = {}
    for (name, ver), info in scan(repo_dir).items():
        c = info["control"]
        if name not in out or version.compare(ver, out[name]["version"]) > 0:
            out[name] = {"version": ver, "abi": c.get("abi", ""), "source": c.get("source", "")}
    return out


class LocalView:
    """What a builder needs from a repository, read from a directory.
    (The network equivalent is mirror.HttpView.)"""

    def __init__(self, repo_dir):
        self.dir = repo_dir

    def index_meta(self):
        p = os.path.join(self.dir, "index.meta")
        if not os.path.isfile(p):
            raise RepoError(f"{self.dir} has no index.meta")
        with open(p) as f:
            return f.read()

    def fetch_pool(self, name, ver, expect_sha256=None):
        p = pool_file(self.dir, name, ver)
        if not os.path.isfile(p):
            raise RepoError(f"{name} {ver} is not in {self.dir}/pool")
        if expect_sha256 and spkg.file_sha256(p) != expect_sha256:
            raise RepoError(f"{name} {ver}: hash differs from the expected {expect_sha256}")
        return p
