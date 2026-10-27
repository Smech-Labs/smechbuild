# Threat model

smechbuild assumes **source packages are hostile** and **a builder can be
compromised**. It does not assume the network is trustworthy.

## What each party is trusted to do

| Party | Trusted for | Not trusted for |
|---|---|---|
| Archive key holder (the service) | what gets published | - (this is the root of trust) |
| Builder | running a build it was assigned, honestly | choosing what is published, reporting a result for work it was not given |
| Upstream source | nothing; pinned by sha256 in the recipe | its contents are executed, so assume malice |
| Mirror / CDN / web server | delivering bytes | the bytes: signature + sha256 are checked |
| Network | nothing | integrity, freshness, ordering |

## Attacks considered

| Attack | Defence | Where |
|---|---|---|
| Source tarball swapped upstream | sha256 pinned in the recipe, fetched on the host | `fetch.py` |
| Build script reaches the network | `--network=none` | `sandbox.py` |
| Build escapes the container or abuses the host | rootless podman, `--cap-drop=ALL`, `no-new-privileges`, read-only root, non-root uid, no host mounts except the build dirs | `sandbox.py` |
| Build exhausts memory/CPU/pids/disk/time | `--memory`, `--cpus`, `--pids-limit`, `--timeout`, log cap, installed-size cap, unpack file/size caps | `sandbox.py`, `build.py` |
| Archive bomb or path traversal in a source tarball | member/size limits, `tarfile` `data` filter | `build.unpack` |
| Forged or replayed builder request | Ed25519 signature, purpose-bound message, timestamp window, single-use nonce | `service._auth` |
| One builder finishes another's job | the attempt is bound to the claiming builder; leases | `state.py` |
| Builder uploads something other than what was assigned | manifest, recipe digest, builder digest, hash and structure checks in ingest | `ingest.py` |
| Builder lies about its inputs | each build input must be a published package with the stated sha256 | `ingest.py` |
| Builder publishes a different binary under a known version | published versions are immutable | `repo.py` |
| Compromised builder produces a backdoored binary that still passes ingest | a second, different builder rebuilds from pinned inputs; a mismatch is recorded | `verify` flow |
| Compromised web server/mirror swaps a package or index | signed index pins every sha256 | `mirror.py`, and `spk` itself (`key:` in the repo config) |
| Replay of an old (vulnerable) signed index | `generated` timestamp: max age and never older than one already seen | `mirror.py` |
| Forged job response (MITM, no TLS) | jobs are signed by the archive key and echo the request nonce | `client.py` |
| Hostile `.spkg` with setuid files or device nodes | structure audit at ingest | `ingest.audit_spkg` |
| Builder keeps work forever / vanishes | lease + heartbeat; abandoned work returns to the queue | `state.py` |
| Transient failures retried forever | back-off, capped attempts, then `failed` | `state.py` |

## Not defended (read before relying on it)

* **A compromised service host** owns the archive key. Keep that key offline or
  in an HSM and sign index files from a separate machine for a real deployment;
  the key-ceremony plan covers this and is not implemented here.
* **Two compromised builders** that collude (one builds, the other "verifies")
  defeat the reproducibility check. Use verifiers run by different people on
  different hardware; the check is a tripwire, not a proof.
* **Kernel/container escapes.** Rootless podman narrows but does not remove
  this. Run builders on dedicated machines/VMs that hold nothing valuable and
  hold no keys except their own builder key.
* **The disk can still be filled through the build directories** by a hostile
  build (the caps check after the fact). Put the work directory on its own
  filesystem with a quota.
* **Denial of service** by a registered builder (claiming and sitting on work
  until the lease expires). Leases and the retry cap bound it, they do not stop it.
* **Build tools come from the container image** (stage 0). A compromised image
  compromises every build; its id is recorded in each buildinfo.
* **Timing/ordering** of the builders' clocks beyond the 120 s window.
* **No TLS** unless configured; confidentiality of the repository and logs is
  not provided by the protocol.
