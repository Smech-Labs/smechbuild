# smechbuild

Builds SmechOS packages from source in a clean sandbox and keeps a queue of what
needs (re)building. Modeled on Debian's pipeline (sbuild, wanna-build, buildd,
`.buildinfo`, binNMUs); see `docs/DESIGN.md` for the mapping and the rules.

Written with AI assistance (Claude). Unit tests cover recipes, the graph and
planner, the state machine, packaging and the repo; the sandboxed build path was
run end to end on three packages only. Review it like any other new code.

Status: the build system is complete enough to scale; the package set is not. It
builds real packages end to end (gmp, mpfr, mpc are the proof) on one host or
across many, but the existing `spk-compile.py` pipeline still builds the actual
OS image and recipes for the rest of the system do not exist yet.

## Quick start

```sh
cp smechbuild.toml.example smechbuild.toml    # edit paths
python3 -m smechbuild check                   # validate recipes + graph
python3 -m smechbuild bootstrap               # one-time: import the cross toolchain's sysroot
python3 -m smechbuild plan                    # what needs building, and why
python3 -m smechbuild buildd --once           # build everything that is ready (single host)
python3 -m smechbuild status                  # queue state
python3 -m smechbuild history gmp             # state transitions
```

Needs: Python 3.12+, rootless podman, `readelf`, and the `spk` binary (its
solver resolves Build-Depends; `spk solve --porcelain`, `SPK_ROOT`).

## Running it on many machines

One **service** holds the queue, accepts uploads, publishes and signs the
repository; any number of **builders** claim work over HTTP, build in the
sandbox, and upload. Every request is signed with the builder's Ed25519 key.

```sh
smechbuild keygen keys/archive            # service: the archive signing key
smechbuild serve                          # service
smechbuild keygen keys/me                 # builder: send me.pub to the service admin
smechbuild builder                        # builder: loop forever (--once for a single job)
smechbuild verify-status                  # did independent rebuilds reproduce?
```

A second builder automatically re-builds each package from the first build's
pinned inputs and the service compares the hashes. `docs/PROTOCOL.md`,
`docs/THREAT-MODEL.md` and `docs/OPERATIONS.md` describe the protocol, what is
and is not defended, and how to deploy it. `contrib/` has systemd units.

## Writing a recipe

`pkgs/<source>/control` (deb822) and optionally `rules` and `patches/`:

```
Source: gmp
Version: 6.3.0
Revision: 1
Build-System: autotools          # autotools | cmake | meson | custom
Build-Depends: libc-dev, libgcc-s1
Sources:
 <sha256> <size> https://gmplib.org/download/gmp/gmp-6.3.0.tar.xz
Configure-Args: --disable-static

Package: libgmp10
Files:
 usr/lib/libgmp.so.*

Package: libgmp-dev
Depends: libgmp10 (= ${binary:Version})
Files:
 usr/include/gmp.h
 usr/lib/libgmp.so
```

* The first source is unpacked (one leading directory stripped) into `/build/src`.
* `rules` may define `do_configure`, `do_build`, `do_install`; `NO_STRIP=1` skips stripping.
* Every installed file must be claimed by exactly one `Files` glob and every glob
  must match, or the build fails.
* `Depends` on shared libraries are generated from ELF `NEEDED`; a library no
  build-dependency provides is an error.

## What a build produces

`repo/pool/<name>_<version>.spkg`, `repo/<name>.spkg` (latest, what `spk`
downloads), `repo/index.txt`, `repo/index.meta`, and
`repo/buildinfo/<source>_<version>.json` recording every build-dependency's
version, hash and ABI key, the container image and the toolchain triplet.

## Tests

```sh
python3 -I -m unittest discover -s . -t .
```

## Known gaps

* The archive key sits on the service host. A real deployment should sign
  indexes from an offline/HSM-backed key (see `docs/THREAT-MODEL.md`).
* `spk` verifies `index.meta.sig` (per-repo `key:` in its repo config; see spk's README),
  with the same freshness, rollback and sha256-pin checks as smechbuild's own mirror.
* Architectures: the queue is keyed on `(source, arch)` and builders advertise
  arches, but plan and repository are single-architecture today.
* Only the first `Sources` entry is unpacked; the rest are copied to `/build/extra`.
* `LIBDIR` is `/usr/lib`; reconcile with the multiarch layout in `SABI.md`
  before packaging anything that ships into the current image.
* Build tools inside the sandbox still come from the container image (stage 0,
  see `docs/DESIGN.md`).
* No separate Build-Depends for the build machine vs the target (cross
  `Build-Depends:native`), no build profiles to break dependency cycles.
