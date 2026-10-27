"""Configuration (smechbuild.toml). Every path is explicit; nothing is guessed."""

import os
import tomllib
from dataclasses import dataclass


@dataclass
class Config:
    pkgs: str            # recipe tree
    repo: str            # published packages (<name>.spkg, pool/, index.txt, index.meta, buildinfo/)
    work: str            # per-build scratch
    cache: str           # source tarball cache
    db: str              # wanna-build sqlite file
    spk: str = "spk"     # package manager binary (its solver resolves build-deps)
    image: str = "localhost/smechos-builder:latest"
    triplet: str = ""    # empty = native build
    toolchain: str = ""  # host dir mounted read-only at /toolchain (cross toolchain root)
    jobs: int = 2
    build_timeout: int = 4 * 3600
    arch: str = "x86_64"
    # service
    listen: str = "127.0.0.1:8470"
    builders: str = "builders.toml"      # who may claim work
    incoming: str = "incoming"           # uploads awaiting ingest
    logs: str = "logs"                   # build logs, one per attempt
    archive_key: str = ""                # private key the service signs indexes with
    archive_pubkey: str = ""             # public key mirrors and builders verify with
    tls_cert: str = ""
    tls_key: str = ""
    lease_seconds: int = 900             # a claim expires unless the builder heartbeats
    max_transient_attempts: int = 3
    verify_builds: bool = True           # queue an independent rebuild after every build
    # builder
    server: str = ""
    builder_name: str = ""
    builder_key: str = ""
    mirror_cache: str = "mirror"
    allow_unsigned: bool = False         # only for local development
    # limits (sandbox and ingest)
    memory: str = "6g"
    pids_limit: int = 4096
    max_upload: int = 2 * 1024**3
    max_log: int = 16 * 1024**2
    max_output: int = 4 * 1024**3
    max_source_unpacked: int = 8 * 1024**3
    max_source_files: int = 500_000


def load(path: str) -> Config:
    base = os.path.dirname(os.path.abspath(path))
    with open(path, "rb") as f:
        raw = tomllib.load(f)
    unknown = set(raw) - set(Config.__dataclass_fields__)
    if unknown:
        raise ValueError(f"{path}: unknown settings {sorted(unknown)}")
    for k in ("builders", "incoming", "logs", "mirror_cache"):
        if k in raw:
            raw[k] = os.path.normpath(os.path.join(base, raw[k]))
        else:
            raw[k] = os.path.normpath(os.path.join(base, Config.__dataclass_fields__[k].default))
    for k in ("archive_key", "archive_pubkey", "builder_key", "tls_cert", "tls_key"):
        if raw.get(k):
            raw[k] = os.path.normpath(os.path.join(base, raw[k]))
    for k in ("pkgs", "repo", "work", "cache", "db"):
        if k not in raw:
            raise ValueError(f"{path}: missing required setting {k!r}")
        raw[k] = os.path.normpath(os.path.join(base, raw[k]))
    if raw.get("toolchain"):
        raw["toolchain"] = os.path.normpath(os.path.join(base, raw["toolchain"]))
    return Config(**raw)
