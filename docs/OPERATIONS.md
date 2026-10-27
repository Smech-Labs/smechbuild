# Running smechbuild at scale

```
            +----------------------------+
 builders   |  service (one host)        |   reverse proxy / CDN
 b1 b2 ...  |  queue, ingest, repo, logs | ----> /repo  (read-only, cacheable)
   |  ^     +----------------------------+
   |  |   HTTPS, signed requests
   v  |
 podman sandboxes (no network)
```

## 1. Service host

```sh
smechbuild keygen keys/archive          # the archive signing key - protect it
cp keys/archive.pub /srv/www/archive.pub  # distribute to builders, mirrors and spk
```

`smechbuild.toml` (service):

```toml
pkgs = "pkgs"            # recipe checkout, same commit the builders use
repo = "repo"
work = "work"
cache = "cache"
db = "queue.db"
builders = "builders.toml"
archive_key = "keys/archive"
archive_pubkey = "keys/archive.pub"
listen = "127.0.0.1:8470"
```

`builders.toml` - one entry per builder machine:

```toml
[builders.hetzner-1]
pubkey = "keys/hetzner-1.pub"
arches = ["x86_64"]
```

Run `smechbuild serve` (see `contrib/smechbuild-service.service`) behind nginx
or Caddy for TLS. Serve `/repo/` straight from the `repo` directory with a cache
for the public; leave `/v1/` for builders only (firewall or allow-list).

## 2. A builder host

```sh
smechbuild keygen keys/me               # on the builder; send me.pub to the service admin
git clone <recipes> pkgs                # must be the same commit as the service
```

```toml
pkgs = "pkgs"
repo = "unused"
work = "/var/lib/smechbuild/work"       # its own filesystem, with a quota
cache = "/var/lib/smechbuild/cache"
db = "unused.db"
spk = "/usr/bin/spk"
triplet = "x86_64-smechos-linux-gnu"
toolchain = "/opt/x-tools/x86_64-smechos-linux-gnu"
server = "https://build.example.org"
archive_pubkey = "archive.pub"
builder_name = "hetzner-1"
builder_key = "keys/me"
jobs = 8
```

`smechbuild builder` loops forever (see `contrib/smechbuild-builder.service`).
A builder that cannot reach the service just retries; a builder whose recipe
checkout is behind gives work back instead of building the wrong thing.

## 3. Scaling notes

* Builders are stateless; add machines by adding a `[builders.x]` entry. The
  queue is sqlite in WAL mode, which comfortably serves hundreds of builders
  because requests are small and writes are short. Beyond that, split queues
  per architecture (the schema already keys on `(name, arch)`).
* Hand out the heaviest-depended-on sources first (`weight`), honour recipe
  `Priority:`.
* Build inputs are fetched through the signed mirror and cached by hash, so a
  fleet shares nothing but the HTTP cache in front of `/repo/`.
* Put a read-through cache (nginx `proxy_cache`, a CDN) in front of `/repo/pool/`
  - pool files are immutable, so they can be cached forever.
* Run the verification builders on different hardware or a different provider
  from the builders that publish.

## 4. Day-to-day

```sh
smechbuild status                 # queue
smechbuild history <source>       # transitions
smechbuild retry <source>         # re-queue a permanent failure
smechbuild verify-status          # reproducibility results; exit 1 on any mismatch
smechbuild reindex                # rewrite and re-sign indexes
curl https://build.example.org/v1/status
```

Logs for every attempt are kept in `logs/<attempt>.log`.
