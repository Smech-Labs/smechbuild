"""Assemble a build sysroot from published .spkg files (sbuild's chroot setup).

`view` is a repo.LocalView or mirror.HttpView: where the index and packages
come from. Nothing here reads the network or the repository directory itself.
"""

import os
import shutil
import subprocess

from . import spkg
from .errors import SmechbuildError


class SysrootError(SmechbuildError):
    pass


def _synthetic_name(source):
    return f"build-env-{source}"


def solve(cfg, recipe, workdir, view):
    """Ask spk's solver for the exact closure of the recipe's Build-Depends.
    Returns [(name, version)] in install order, excluding the synthetic package."""
    if not recipe.build_depends:
        return []
    meta = view.index_meta()
    envrepo = os.path.join(workdir, "envrepo")
    os.makedirs(envrepo, exist_ok=True)
    synth = _synthetic_name(recipe.name)
    with open(os.path.join(envrepo, "index.meta"), "w") as f:
        f.write(meta.rstrip("\n") + "\n\n")
        f.write(f"name: {synth}\nversion: 1\ndepends: {', '.join(recipe.build_depends)}\n"
                "provides: \nconflicts: \n")
    conf = os.path.join(workdir, "spk-repos.yaml")
    with open(conf, "w") as f:
        f.write(f"repos:\n  - name: build\n    url: file://{envrepo}\n    priority: 1\n")
    root = os.path.join(workdir, "spkroot")
    os.makedirs(root, exist_ok=True)
    env = dict(os.environ, SPK_REPO_CONF=conf, SPK_ROOT=root)
    r = subprocess.run([cfg.spk, "solve", "--porcelain", synth], env=env, capture_output=True, text=True)
    if r.returncode != 0:
        raise SysrootError(f"{recipe.name}: Build-Depends cannot be satisfied: {r.stderr.strip()}")
    plan = [tuple(line.split(" ", 1)) for line in r.stdout.splitlines() if line.strip()]
    return [(n, v) for n, v in plan if n != synth]


def _extract(view, name, version, sysroot, expect_sha256=None):
    path = view.fetch_pool(name, version, expect_sha256=expect_sha256)
    ctl = spkg.read_control(path)
    spkg.extract_data(path, sysroot)
    return path, ctl


def assemble(view, plan, sysroot):
    """Extract every package of the plan. Returns (build_depends records,
    {soname: (package, version)})."""
    records, sonames = [], {}
    for name, version in plan:
        path, ctl = _extract(view, name, version, sysroot)
        records.append({"name": name, "version": version,
                        "sha256": spkg.file_sha256(path), "abi": ctl.get("abi", "")})
        for so in filter(None, ctl.get("sonames", "").split(",")):
            sonames[so] = (name, version)
    return records, sonames


def assemble_pinned(view, records, sysroot):
    """Rebuild the exact environment an earlier build recorded: every package
    must exist with the recorded sha256 or the attempt is refused."""
    sonames = {}
    for rec in records:
        _path, ctl = _extract(view, rec["name"], rec["version"], sysroot, expect_sha256=rec["sha256"])
        for so in filter(None, ctl.get("sonames", "").split(",")):
            sonames[so] = (rec["name"], rec["version"])
    return [dict(r) for r in records], sonames


def prepare_dirs(workdir):
    dirs = {k: os.path.join(workdir, k) for k in ("src", "obj", "destdir", "sysroot", "pkg")}
    for d in dirs.values():
        shutil.rmtree(d, ignore_errors=True)
        os.makedirs(d)
    return dirs
