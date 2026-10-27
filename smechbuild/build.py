"""Build one source package end to end (the sbuild role)."""

import hashlib
import json
import os
import shutil
import subprocess
import tarfile

from . import fetch, package, sandbox, shlibs, spkg, sysroot
from . import recipe as recipe_mod
from .errors import SmechbuildError


class BuildError(SmechbuildError):
    pass


def binary_version(r, binnmu=0):
    """Debian binNMU style: a rebuild of the same source gets +bN."""
    return r.full_version + (f"+b{binnmu}" if binnmu else "")


def unpack(archive, dest, strip=1, max_bytes=8 * 1024**3, max_files=500_000):
    """Unpack a source tarball with its top directory stripped. Refuses archives
    that would unpack beyond the limits (decompression bombs) and, through the
    'data' filter, anything that would land outside dest."""
    total = count = 0
    with tarfile.open(archive) as t:
        members = []
        for m in t.getmembers():
            parts = [p for p in m.name.split("/") if p not in ("", ".")]
            if len(parts) <= strip:
                continue
            m.name = "/".join(parts[strip:])
            if m.islnk():
                lp = [p for p in m.linkname.split("/") if p not in ("", ".")]
                m.linkname = "/".join(lp[strip:])
            total += max(m.size, 0)
            count += 1
            if total > max_bytes or count > max_files:
                raise BuildError(f"{os.path.basename(archive)} unpacks beyond the limit "
                                 f"({max_files} files / {max_bytes} bytes)")
            members.append(m)
        try:
            t.extractall(dest, members=members, filter="data")
        except (tarfile.TarError, OSError) as e:
            raise BuildError(f"cannot unpack {os.path.basename(archive)}: {e}") from None


def builder_digest():
    """Hash of the build scripts themselves: a change rebuilds everything."""
    h = hashlib.sha256()
    here = os.path.dirname(os.path.abspath(__file__))
    with open(os.path.join(here, "runner.sh"), "rb") as f:
        h.update(f.read())
    return h.hexdigest()[:16]


def _image_id(cfg):
    r = subprocess.run(["podman", "image", "inspect", "--format", "{{.Id}}", cfg.image],
                       capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else "unknown"


def build(cfg, r, view, binnmu=0, pinned=None, log=print, workname=None):
    """Build `r`. `pinned` is the build_depends list of an earlier buildinfo:
    the build then uses exactly those inputs (reproducibility checks).
    Returns (list of .spkg paths, buildinfo dict, log path)."""
    bver = binary_version(r, binnmu)
    wd = os.path.join(cfg.work, workname or f"{r.name}_{bver}")
    shutil.rmtree(wd, ignore_errors=True)
    os.makedirs(wd)
    dirs = sysroot.prepare_dirs(wd)
    out_dir = os.path.join(wd, "out")
    os.makedirs(out_dir)
    log_path = os.path.join(wd, "build.log")

    log(f"[{r.name}] fetching sources")
    archives = [fetch.fetch(s, cfg.cache) for s in r.sources]
    unpack(archives[0], dirs["src"], max_bytes=cfg.max_source_unpacked, max_files=cfg.max_source_files)
    if not os.listdir(dirs["src"]):
        raise BuildError(f"{r.sources[0].filename} unpacked to nothing")
    if len(archives) > 1:
        extra = os.path.join(wd, "extra")
        os.makedirs(extra)
        for s, a in zip(r.sources[1:], archives[1:]):
            shutil.copyfile(a, os.path.join(extra, s.filename))
        dirs["extra"] = extra

    if pinned is not None:
        log(f"[{r.name}] using the {len(pinned)} pinned build-dependencies of the original build")
        deps, ext_sonames = sysroot.assemble_pinned(view, pinned, dirs["sysroot"])
    else:
        log(f"[{r.name}] resolving build-dependencies: {', '.join(r.build_depends) or 'none'}")
        plan = sysroot.solve(cfg, r, wd, view)
        deps, ext_sonames = sysroot.assemble(view, plan, dirs["sysroot"])
    log(f"[{r.name}] sysroot: {len(deps)} package(s)")

    env = {
        "BUILD_SYSTEM": r.build_system, "TRIPLET": cfg.triplet, "JOBS": str(cfg.jobs),
        "PREFIX": "/usr", "LIBDIR": "/usr/lib", "CONFIGURE_ARGS": r.configure_args,
    }
    log(f"[{r.name}] building in sandbox (log: {log_path})")
    sandbox.run(cfg, r, dirs, env, log_path, f"smechbuild-{r.name}-{os.getpid()}")

    size = sandbox.tree_size(dirs["destdir"])
    if size > cfg.max_output:
        raise BuildError(f"build installed {size} bytes, over the {cfg.max_output} byte limit")

    log(f"[{r.name}] splitting into packages")
    claimed = package.split(dirs["destdir"], r.packages)

    payloads, own_sonames, per_pkg_sonames = {}, {}, {}
    for pkg in r.packages:
        pd = os.path.join(dirs["pkg"], pkg.name)
        package.materialize(dirs["destdir"], claimed[pkg.name], pd)
        payloads[pkg.name] = pd
        provided = shlibs.soname_providers(pd)
        per_pkg_sonames[pkg.name] = sorted(provided)
        for so in provided:
            own_sonames[so] = pkg.name

    outputs, out_records = [], []
    for pkg in r.packages:
        pd = payloads[pkg.name]
        gen, unresolved = package.shlib_depends(pd, own_sonames, ext_sonames)
        if unresolved:
            raise BuildError(
                f"packaging {pkg.name}: shared libraries not provided by any build-dependency:\n  "
                + "\n  ".join(unresolved[:20]))
        depends = package.merge_depends(pkg.depends, gen, pkg.name, bver)
        abi = shlibs.abi_key(pd, bver)
        control = package.build_control(r, pkg, depends, pd, "x86_64", abi, per_pkg_sonames[pkg.name], bver)
        path = os.path.join(out_dir, f"{pkg.name}_{bver}.spkg")
        spkg.write(path, control, pd)
        outputs.append(path)
        out_records.append({"name": pkg.name, "sha256": spkg.file_sha256(path), "abi": abi})

    buildinfo = {
        "source": r.name,
        "version": bver,
        "source_version": r.full_version,
        "binnmu": binnmu,
        "arch": cfg.arch,
        "recipe_digest": recipe_mod.digest(r),
        "builder_digest": builder_digest(),
        "sources": [{"url": s.url, "sha256": s.sha256} for s in r.sources],
        "build_depends": deps,
        "triplet": cfg.triplet,
        "image": _image_id(cfg),
        "jobs": cfg.jobs,
        "outputs": out_records,
    }
    with open(os.path.join(out_dir, "buildinfo.json"), "w") as f:
        json.dump(buildinfo, f, indent=2, sort_keys=True)
    return outputs, buildinfo, log_path
