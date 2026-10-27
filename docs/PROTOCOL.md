# Builder protocol

All requests are JSON over HTTP(S) except uploads. There are no passwords or
bearer tokens: each request carries an Ed25519 signature made with the
builder's private key, checked against the public key in `builders.toml`.

## Signed envelope

```
builder  registered builder name
ts       unix seconds; must be within 120 s of the service's clock
nonce    8-64 chars, single use (stored, so a replay is refused)
sig      base64 Ed25519 signature over the message below
```

Message signed: `smechbuild-v1\n<purpose>\n<builder>\n<ts>\n<nonce>\n<extra fields, one per line>\n`.
The purpose is part of what is signed, so a signature for one call cannot be
replayed as another. Signing uses `openssl pkeyutl -rawin`, the primitive `spk`
already verifies.

| Call | purpose | extra signed fields |
|---|---|---|
| `POST /v1/claim` `{arches}` | `claim` | arches, sorted, comma-joined |
| `POST /v1/heartbeat` `{kind, id}` | `heartbeat` | kind, id |
| `PUT /v1/upload/<attempt>/<file>` | `upload` | attempt, file, size, sha256 |
| `POST /v1/finish` `{attempt, result, payload}` | `finish` | attempt, result, sha256(canonical payload) |
| `POST /v1/finish-verify` `{verification, payload}` | `finish-verify` | verification, sha256(canonical payload) |

Uploads send the envelope as headers: `X-Builder`, `X-Timestamp`, `X-Nonce`,
`X-Signature`, plus `X-Content-SHA256`. The service hashes the body while
storing it and refuses a mismatch.

## Claim response

```
{"job": {"kind": "build",  "attempt", "name", "arch", "version", "digest", "binnmu", "lease_seconds", "nonce"},
 "sig": "<archive key signature over the job>"}
{"job": {"kind": "verify", "verification", "name", "version", "binary_version", "binnmu",
         "recipe_digest", "build_depends": [...pinned inputs...], "lease_seconds", "nonce"}, "sig": ...}
{"job": null}
```

The job echoes the request nonce and is signed with the archive key, so a
builder can tell a real answer to its own request from a replayed or forged
one even without TLS.

## Lifecycle of a build

1. **claim** - the service hands out the highest-priority `needs-build` source
   under a lease (default 900 s). `binnmu` is the number of earlier successful
   builds of this source version; the binary version is `<version>-<rev>+b<N>`.
2. The builder checks its recipe checkout has the same `digest`; if not it
   gives the job back as transient.
3. **heartbeat** every lease/3 seconds. A builder that goes silent loses the
   work (`reap`), and anything it sends later is refused (409).
4. Build in the sandbox, then **upload** each `.spkg` and `build.log`.
5. **finish** with `result` `ok | transient | permanent` and a payload
   `{files: {name: sha256}, buildinfo}`.

## What ingest checks before anything is published

* the attempt belongs to this builder and still holds its lease;
* `buildinfo` source, versions, `binnmu`, arch match the claim;
* `recipe_digest` equals the digest queued at claim time and the recipe has not
  changed since; `builder_digest` equals the service's;
* the manifest lists exactly the packages the recipe declares, with the hashes
  of the bytes actually uploaded, and `buildinfo` agrees;
* each package is a well-formed `.spkg`: no absolute or `..` paths, no device
  nodes, no setuid/setgid bits; its control matches name/version/source;
* every build input named in `buildinfo` is a published package with that
  sha256;
* a published `(name, version)` is immutable: identical bytes are accepted,
  different bytes are refused.

A rejection is recorded on the attempt with the reason; nothing is published.

## Reproducibility checks

After a successful build the service queues a verification for a *different*
builder. That builder rebuilds from the recipe with the original build's pinned
inputs (each by exact version and sha256) and reports the sha256 of every
output. The service, not the builder, compares them with the original and
records `ok` or `mismatch`. `smechbuild verify-status` exits non-zero if any
build did not reproduce.

## Repository trust

`index.meta` and `index.txt` are signed by the archive key
(`index.*.sig`, message `smechbuild-v1\nindex\n<file>\n<sha256>\n`). `index.meta`
carries `generated: <unix time>` in a header stanza (ignored by `spk`), and pins
the sha256 of every package. Mirrors and builders refuse: a bad signature, an
index older than 14 days, an index older than one they already saw, and any
package whose bytes differ from the pinned hash. The service re-signs every 6
hours so a healthy archive never looks stale.
