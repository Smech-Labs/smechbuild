"""Which builders may talk to the service, from builders.toml.

[builders.hetzner1]
pubkey  = "keys/hetzner1.pub"   # relative to this file
arches  = ["x86_64"]
enabled = true
"""

import os
import tomllib
from dataclasses import dataclass

from . import signing


@dataclass
class Builder:
    name: str
    pubkey: str
    arches: tuple
    enabled: bool


class Registry:
    def __init__(self, path: str):
        self.path = path
        self._mtime = None
        self._builders = {}

    def _load(self):
        try:
            mtime = os.stat(self.path).st_mtime_ns
        except FileNotFoundError:
            self._builders, self._mtime = {}, None
            return
        if mtime == self._mtime:
            return
        with open(self.path, "rb") as f:
            raw = tomllib.load(f)
        base = os.path.dirname(os.path.abspath(self.path))
        out = {}
        for name, b in raw.get("builders", {}).items():
            unknown = set(b) - {"pubkey", "arches", "enabled"}
            if unknown:
                raise ValueError(f"{self.path}: builder {name}: unknown keys {sorted(unknown)}")
            pem = signing.read_text(os.path.join(base, b["pubkey"]))
            signing.fingerprint(pem)  # validates that it is a PEM key
            out[name] = Builder(name, pem, tuple(b.get("arches", ["x86_64"])), bool(b.get("enabled", True)))
        self._builders, self._mtime = out, mtime

    def get(self, name: str):
        self._load()
        return self._builders.get(name)

    def all(self):
        self._load()
        return list(self._builders.values())
