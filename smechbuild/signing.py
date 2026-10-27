"""Ed25519 signing through openssl: the same primitive spk already verifies.

Messages are domain-separated ("smechbuild-v1", then a purpose) so a signature
made for one purpose can never be replayed as another.
"""

import base64
import binascii
import hashlib
import os
import subprocess
import tempfile


class SigningError(Exception):
    pass


def message(purpose: str, *fields) -> bytes:
    parts = [purpose, *[str(f) for f in fields]]
    for p in parts:
        if "\n" in p:
            raise SigningError("signed fields must not contain newlines")
    return ("smechbuild-v1\n" + "\n".join(parts) + "\n").encode()


def _run(args):
    r = subprocess.run(args, capture_output=True)
    if r.returncode != 0:
        raise SigningError(f"{args[0]} {args[1]} failed: {r.stderr.decode(errors='replace').strip()}")
    return r.stdout


def generate_key(priv_path: str, pub_path: str = None) -> str:
    """Create an Ed25519 key pair. Refuses to overwrite either file.
    Returns the public key path."""
    pub_path = pub_path or priv_path + ".pub"
    for p in (priv_path, pub_path):
        if os.path.exists(p):
            raise SigningError(f"{p} already exists; refusing to overwrite a key")
    d = os.path.dirname(os.path.abspath(priv_path))
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".key-")  # created 0600
    os.close(fd)
    try:
        _run(["openssl", "genpkey", "-algorithm", "ed25519", "-out", tmp])
        pub = _run(["openssl", "pkey", "-in", tmp, "-pubout"])
        os.link(tmp, priv_path)
    finally:
        os.unlink(tmp)
    os.chmod(priv_path, 0o600)
    with open(pub_path, "wb") as f:
        f.write(pub)
    return pub_path


def sign(priv_path: str, msg: bytes) -> str:
    with tempfile.TemporaryDirectory() as t:
        mp, sp = os.path.join(t, "m"), os.path.join(t, "s")
        with open(mp, "wb") as f:
            f.write(msg)
        _run(["openssl", "pkeyutl", "-sign", "-rawin", "-inkey", priv_path, "-in", mp, "-out", sp])
        with open(sp, "rb") as f:
            return base64.b64encode(f.read()).decode()


def verify(pubkey_pem: str, msg: bytes, sig_b64: str) -> bool:
    try:
        sig = base64.b64decode(sig_b64, validate=True)
    except (binascii.Error, ValueError):
        return False
    if len(sig) != 64:
        return False
    with tempfile.TemporaryDirectory() as t:
        pp, mp, sp = (os.path.join(t, n) for n in ("p", "m", "s"))
        for path, data in ((pp, pubkey_pem.encode()), (mp, msg), (sp, sig)):
            with open(path, "wb") as f:
                f.write(data)
        r = subprocess.run(
            ["openssl", "pkeyutl", "-verify", "-pubin", "-inkey", pp, "-rawin", "-in", mp, "-sigfile", sp],
            capture_output=True)
        return r.returncode == 0


def fingerprint(pubkey_pem: str) -> str:
    body = "".join(l for l in pubkey_pem.splitlines() if l and not l.startswith("-----"))
    try:
        return hashlib.sha256(base64.b64decode(body, validate=True)).hexdigest()
    except (binascii.Error, ValueError):
        raise SigningError("not a PEM public key") from None


def read_text(path: str) -> str:
    with open(path) as f:
        return f.read()


def index_message(filename: str, data: bytes) -> bytes:
    """What the archive key signs for an index file (spk can rebuild this)."""
    return message("index", filename, hashlib.sha256(data).hexdigest())
