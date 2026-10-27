"""A repository read over HTTP, verified: the builder-side RepoView.

* index.meta must carry a valid Ed25519 signature from the archive key
  (unless allow_unsigned, for development only);
* the signed index must be fresh and never older than one already seen;
* every package is checked against the sha256 the signed index pins, so a
  compromised web server or mirror cannot substitute a build input.
"""

import os
import re
import time
import urllib.error
import urllib.request

from . import repo, signing, spkg
from .errors import SmechbuildError

_SAFE = re.compile(r"^[A-Za-z0-9_.+~-]+$")


class MirrorError(SmechbuildError):
    pass


def parse_stanzas(text):
    out = []
    for stanza in text.split("\n\n"):
        f = {}
        for line in stanza.splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                f[k.strip()] = v.strip()
        if "name" in f and "version" in f:
            out.append(f)
    return out


class HttpView:
    def __init__(self, base_url, cache_dir, archive_pubkey=None, allow_unsigned=False,
                 max_index_age_s=14 * 86400, timeout=60, clock=time.time):
        self.base = base_url.rstrip("/")
        self.cache = cache_dir
        self.pubkey = archive_pubkey
        self.allow_unsigned = allow_unsigned
        self.max_age = max_index_age_s
        self.timeout = timeout
        self.clock = clock
        self._meta = None
        self._sha = {}
        if not archive_pubkey and not allow_unsigned:
            raise MirrorError("no archive public key configured; refusing to trust an unsigned repository")

    def _get(self, rel):
        url = f"{self.base}/{rel}"
        try:
            with urllib.request.urlopen(url, timeout=self.timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            raise MirrorError(f"{url}: HTTP {e.code}", transient=e.code >= 500) from None
        except OSError as e:
            raise MirrorError(f"{url}: {e}", transient=True) from None

    def index_meta(self):
        if self._meta is not None:
            return self._meta
        data = self._get("index.meta")
        text = data.decode()
        if self.pubkey:
            sig = self._get("index.meta.sig").decode().strip()
            if not signing.verify(self.pubkey, signing.index_message("index.meta", data), sig):
                raise MirrorError("index.meta signature is invalid")
            gen = repo.index_generated(text)
            if gen is None:
                raise MirrorError("signed index.meta has no 'generated' timestamp")
            if self.max_age and self.clock() - gen > self.max_age:
                raise MirrorError(f"index.meta is stale (generated {int(self.clock() - gen)}s ago); "
                                  "the archive stopped re-signing it or a mirror serves old data")
            self._check_monotonic(gen)
        self._sha = {(f["name"], f["version"]): f.get("sha256") for f in parse_stanzas(text)}
        self._meta = text
        return text

    def _check_monotonic(self, gen):
        os.makedirs(self.cache, exist_ok=True)
        seen_path = os.path.join(self.cache, "index.generated")
        try:
            with open(seen_path) as f:
                seen = int(f.read().strip())
        except (FileNotFoundError, ValueError):
            seen = 0
        if gen < seen:
            raise MirrorError(f"index.meta (generated {gen}) is older than one already seen ({seen}): "
                              "possible rollback")
        with open(seen_path, "w") as f:
            f.write(str(gen))

    def fetch_pool(self, name, ver, expect_sha256=None):
        if not (_SAFE.match(name) and _SAFE.match(ver)):
            raise MirrorError(f"unsafe package name/version {name!r} {ver!r}")
        self.index_meta()
        pinned = self._sha.get((name, ver))
        if pinned is None:
            raise MirrorError(f"{name} {ver} is not in the signed index")
        if expect_sha256 and expect_sha256 != pinned:
            raise MirrorError(f"{name} {ver}: the index pins {pinned} but {expect_sha256} was expected")
        dest = os.path.join(self.cache, "pool", f"{pinned}.spkg")
        if os.path.isfile(dest) and spkg.file_sha256(dest) == pinned:
            return dest
        data = self._get(f"pool/{name}_{ver}.spkg")
        import hashlib
        if hashlib.sha256(data).hexdigest() != pinned:
            raise MirrorError(f"{name} {ver}: downloaded file does not match the signed index")
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        tmp = dest + ".part"
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, dest)
        return dest
