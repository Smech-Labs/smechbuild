"""Accept a finished build into the archive (the dak role).

Nothing a builder says is taken on trust. The upload must match the claim, the
recipe the service queued, the exact files a signed manifest lists, and the
published inputs the build says it used; anything else is rejected and nothing
is published.
"""

import os
import tarfile
import io

from . import build as build_mod
from . import recipe as recipe_mod
from . import repo, spkg
from .errors import SmechbuildError


class IngestRejected(SmechbuildError):
    pass


def audit_spkg(path):
    """Problems with the structure of a .spkg (empty list = acceptable)."""
    problems = []
    try:
        with tarfile.open(path) as outer:
            names = sorted(m.name for m in outer.getmembers())
            if names != ["control.tar.xz", "data.tar.xz"]:
                return [f"outer archive must hold exactly control.tar.xz and data.tar.xz, has {names}"]
            blob = outer.extractfile("data.tar.xz").read()
        with tarfile.open(fileobj=io.BytesIO(blob), mode="r:xz") as data:
            for m in data:
                parts = m.name.split("/")
                if m.name.startswith("/") or ".." in parts:
                    problems.append(f"unsafe member path {m.name!r}")
                if not (m.isfile() or m.isdir() or m.issym() or m.islnk()):
                    problems.append(f"special file {m.name!r} (type {m.type!r})")
                if m.islnk() and (m.linkname.startswith("/") or ".." in m.linkname.split("/")):
                    problems.append(f"unsafe hard link {m.name!r} -> {m.linkname!r}")
                if m.mode & 0o6000:
                    problems.append(f"setuid/setgid bit on {m.name!r}")
    except (tarfile.TarError, OSError, EOFError) as e:
        problems.append(f"cannot read archive: {e}")
    return problems


def ingest_build(cfg, row, attempt, payload, incoming_dir, recipes):
    """Validate and publish. Returns the list of published pool paths.
    Raises IngestRejected (nothing was published) with the reason."""
    bi = payload.get("buildinfo")
    files = payload.get("files")
    if not isinstance(bi, dict) or not isinstance(files, dict):
        raise IngestRejected("payload needs 'buildinfo' and 'files'")
    name = attempt["name"]
    r = recipes.get(name)
    if r is None:
        raise IngestRejected(f"{name} is no longer in the recipe tree")

    bver = build_mod.binary_version(r, attempt["binnmu"])
    expect = {
        "source": name, "source_version": attempt["version"], "binnmu": attempt["binnmu"],
        "version": bver, "arch": attempt["arch"],
    }
    for k, v in expect.items():
        if bi.get(k) != v:
            raise IngestRejected(f"buildinfo {k} is {bi.get(k)!r}, the claim was {v!r}")
    if row["digest"] != recipe_mod.digest(r):
        raise IngestRejected("the recipe changed while this was building; the result is stale")
    if bi.get("recipe_digest") != row["digest"]:
        raise IngestRejected("the builder built a different recipe than the one queued")
    if bi.get("builder_digest") != build_mod.builder_digest():
        raise IngestRejected("the builder's build scripts differ from the service's; update the builder")

    wanted = {f"{p.name}_{bver}.spkg" for p in r.packages}
    if set(files) != wanted:
        raise IngestRejected(f"expected files {sorted(wanted)}, manifest has {sorted(files)}")
    out_by_name = {o["name"]: o for o in bi.get("outputs", [])}
    if set(out_by_name) != {p.name for p in r.packages}:
        raise IngestRejected("buildinfo outputs do not match the recipe's packages")

    paths = []
    for fname, sha in sorted(files.items()):
        path = os.path.join(incoming_dir, fname)
        if not os.path.isfile(path):
            raise IngestRejected(f"{fname} was never uploaded")
        if spkg.file_sha256(path) != sha:
            raise IngestRejected(f"{fname}: uploaded bytes do not match the manifest")
        pname = fname[: -len(f"_{bver}.spkg")]
        if out_by_name[pname].get("sha256") != sha:
            raise IngestRejected(f"{fname}: buildinfo and manifest disagree on the hash")
        problems = audit_spkg(path)
        if problems:
            raise IngestRejected(f"{fname}: " + "; ".join(problems[:5]))
        c = spkg.read_control(path)
        if (c.get("name"), c.get("version"), c.get("source")) != (pname, bver, name):
            raise IngestRejected(f"{fname}: control says {c.get('name')} {c.get('version')} from {c.get('source')}")
        paths.append(path)

    published = {k: v["sha256"] for k, v in repo.scan(cfg.repo).items()}
    for d in bi.get("build_depends", []):
        if published.get((d["name"], d["version"])) != d["sha256"]:
            raise IngestRejected(f"build input {d['name']} {d['version']} is not a published package "
                                 "with that hash")
    try:
        repo.publish(cfg.repo, paths, bi, sign_key=cfg.archive_key or None)
    except repo.RepoError as e:
        raise IngestRejected(str(e)) from None
    return [repo.pool_file(cfg.repo, os.path.basename(p)[: -len(f"_{bver}.spkg")], bver) for p in paths]
