"""wanna-build equivalent: the central queue, in sqlite.

Per (source, architecture) states: needs-build, building, built, failed,
dep-wait, blocked. Every transition is logged. Work is handed out under a
lease that expires unless the builder heartbeats, so a dead builder never
strands a source. Failures are classified: a transient failure (network,
infrastructure) is given back with a growing delay and gives up after a few
tries; a permanent one (the build itself failed) stays failed until the recipe
changes or someone retries it by hand.

Many processes may share one DB file; every mutation runs in an IMMEDIATE
transaction.
"""

import os
import shutil
import sqlite3
import time

SCHEMA_VERSION = 2

_SCHEMA = """
CREATE TABLE sources (
  name TEXT NOT NULL, arch TEXT NOT NULL,
  version TEXT NOT NULL,                 -- source version-revision this row is about
  state TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '',
  builder TEXT, digest TEXT NOT NULL DEFAULT '',
  priority INTEGER NOT NULL DEFAULT 2,   -- from the recipe, lower first
  weight INTEGER NOT NULL DEFAULT 0,     -- how many sources depend on it, higher first
  since REAL NOT NULL, lease_until REAL, retry_after REAL, current_attempt INTEGER,
  PRIMARY KEY (name, arch));
CREATE TABLE history (
  id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, arch TEXT NOT NULL,
  at REAL NOT NULL, old TEXT, new TEXT NOT NULL, note TEXT NOT NULL DEFAULT '');
CREATE TABLE attempts (
  id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, arch TEXT NOT NULL,
  version TEXT NOT NULL, binary_version TEXT, binnmu INTEGER NOT NULL DEFAULT 0,
  builder TEXT NOT NULL, started REAL NOT NULL, finished REAL,
  result TEXT, reason TEXT, log_path TEXT, log_sha256 TEXT);
CREATE INDEX attempts_src ON attempts(name, arch, version);
CREATE TABLE verifications (
  id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, arch TEXT NOT NULL,
  version TEXT NOT NULL, binary_version TEXT NOT NULL, binnmu INTEGER NOT NULL DEFAULT 0,
  original_builder TEXT NOT NULL, original_attempt INTEGER NOT NULL,
  state TEXT NOT NULL,                   -- pending | running | ok | mismatch | error
  verifier TEXT, detail TEXT NOT NULL DEFAULT '', created REAL NOT NULL,
  finished REAL, lease_until REAL);
CREATE TABLE nonces (nonce TEXT PRIMARY KEY, seen REAL NOT NULL);
"""

TRANSIENT_BACKOFF_S = (300, 1800, 7200)  # 5 min, 30 min, 2 h, then the last repeats


class StateError(Exception):
    pass


def _is_v2(db):
    return db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION


class State:
    def __init__(self, path: str, clock=time.time):
        self.path = path
        self.clock = clock
        self.db = sqlite3.connect(path, timeout=30, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        if not _is_v2(self.db):
            has_old = self.db.execute("SELECT 1 FROM sqlite_master WHERE name='sources'").fetchone()
            if has_old:
                # v1 held only a cache of the plan; keep it for reference and start fresh
                self.db.close()
                shutil.move(path, path + ".v1")
                for ext in ("-wal", "-shm"):
                    if os.path.exists(path + ext):
                        os.unlink(path + ext)
                self.db = sqlite3.connect(path, timeout=30, isolation_level=None)
                self.db.row_factory = sqlite3.Row
                self.db.execute("PRAGMA journal_mode=WAL")
            self.db.executescript(_SCHEMA)
            self.db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")

    def close(self):
        self.db.close()

    # -- plumbing ----------------------------------------------------------
    def _tx(self):
        return _Tx(self.db)

    def _set(self, name, arch, new, note="", **cols):
        row = self.db.execute("SELECT state FROM sources WHERE name=? AND arch=?", (name, arch)).fetchone()
        old = row["state"] if row else None
        now = self.clock()
        sets = {"state": new, "reason": note, "since": now, **cols}
        self.db.execute(
            f"UPDATE sources SET {', '.join(f'{k}=?' for k in sets)} WHERE name=? AND arch=?",
            (*sets.values(), name, arch))
        if old != new:
            self.db.execute("INSERT INTO history(name, arch, at, old, new, note) VALUES (?,?,?,?,?,?)",
                            (name, arch, now, old, new, note))

    def get(self, name, arch="x86_64"):
        r = self.db.execute("SELECT * FROM sources WHERE name=? AND arch=?", (name, arch)).fetchone()
        return dict(r) if r else None

    def all(self, arch=None):
        q, a = "SELECT * FROM sources", ()
        if arch:
            q, a = q + " WHERE arch=?", (arch,)
        return [dict(r) for r in self.db.execute(q + " ORDER BY name, arch", a)]

    def history(self, name, arch="x86_64"):
        return [dict(r) for r in self.db.execute(
            "SELECT * FROM history WHERE name=? AND arch=? ORDER BY id", (name, arch))]

    def attempts(self, name, arch="x86_64"):
        return [dict(r) for r in self.db.execute(
            "SELECT * FROM attempts WHERE name=? AND arch=? ORDER BY id", (name, arch))]

    def attempt(self, attempt_id):
        r = self.db.execute("SELECT * FROM attempts WHERE id=?", (attempt_id,)).fetchone()
        return dict(r) if r else None

    # -- planning ----------------------------------------------------------
    def sync(self, recipes, verdicts, digests, arch="x86_64", weights=None):
        """Apply a graph.plan() result. A source being built is left alone; a
        failed one stays failed until its recipe digest changes."""
        weights = weights or {}
        with self._tx():
            for name, r in recipes.items():
                v = verdicts[name]
                note = "; ".join(v.reasons)
                want = {"up-to-date": "built"}.get(v.state, v.state)
                row = self.db.execute("SELECT * FROM sources WHERE name=? AND arch=?", (name, arch)).fetchone()
                if row is None:
                    self.db.execute(
                        "INSERT INTO sources(name, arch, version, state, since, digest) VALUES (?,?,?,?,?,?)",
                        (name, arch, r.full_version, "new", self.clock(), digests[name]))
                    row = self.db.execute("SELECT * FROM sources WHERE name=? AND arch=?", (name, arch)).fetchone()
                if row["state"] == "building":
                    continue
                if row["state"] == "failed" and row["digest"] == digests[name] and want in ("needs-build", "dep-wait"):
                    continue
                keep_retry = row["state"] == "needs-build" and want == "needs-build" and row["digest"] == digests[name]
                self._set(name, arch, want, note, version=r.full_version, digest=digests[name],
                          priority=r.priority, weight=weights.get(name, 0),
                          retry_after=row["retry_after"] if keep_retry else None,
                          builder=None, lease_until=None, current_attempt=None)

    # -- the builder protocol ------------------------------------------------
    def claim(self, builder, arches, lease_s, only=None):
        """Hand one needs-build source to `builder`. Order: recipe priority,
        then most-depended-on first, then oldest. Returns the job or None."""
        now = self.clock()
        marks = ",".join("?" for _ in arches)
        with self._tx():
            q = (f"SELECT * FROM sources WHERE state='needs-build' AND arch IN ({marks}) "
                 "AND (retry_after IS NULL OR retry_after<=?)")
            args = [*arches, now]
            if only:
                q += " AND name=?"
                args.append(only)
            row = self.db.execute(q + " ORDER BY priority, weight DESC, since, name LIMIT 1", args).fetchone()
            if row is None:
                return None
            binnmu = self.db.execute(
                "SELECT COUNT(*) FROM attempts WHERE name=? AND arch=? AND version=? AND result='ok'",
                (row["name"], row["arch"], row["version"])).fetchone()[0]
            cur = self.db.execute(
                "INSERT INTO attempts(name, arch, version, binnmu, builder, started) VALUES (?,?,?,?,?,?)",
                (row["name"], row["arch"], row["version"], binnmu, builder, now))
            aid = cur.lastrowid
            self._set(row["name"], row["arch"], "building", f"claimed by {builder}", builder=builder,
                      lease_until=now + lease_s, current_attempt=aid)
            return {"attempt": aid, "name": row["name"], "arch": row["arch"], "version": row["version"],
                    "digest": row["digest"], "binnmu": binnmu, "lease_seconds": lease_s}

    def _open_attempt(self, attempt_id, builder):
        a = self.attempt(attempt_id)
        if a is None:
            raise StateError(f"no such attempt {attempt_id}")
        if a["builder"] != builder:
            raise StateError(f"attempt {attempt_id} belongs to {a['builder']}, not {builder}")
        if a["finished"] is not None:
            raise StateError(f"attempt {attempt_id} is already finished ({a['result']})")
        return a

    def heartbeat(self, attempt_id, builder, lease_s):
        with self._tx():
            a = self._open_attempt(attempt_id, builder)
            row = self.get(a["name"], a["arch"])
            if row["state"] != "building" or row["current_attempt"] != attempt_id:
                raise StateError(f"attempt {attempt_id} no longer holds {a['name']} (lease expired?)")
            self.db.execute("UPDATE sources SET lease_until=? WHERE name=? AND arch=?",
                            (self.clock() + lease_s, a["name"], a["arch"]))

    def holds(self, attempt_id, builder):
        """The attempt, if `builder` still holds a live lease on it."""
        a = self._open_attempt(attempt_id, builder)
        row = self.get(a["name"], a["arch"])
        if row["state"] != "building" or row["current_attempt"] != attempt_id:
            raise StateError(f"attempt {attempt_id} no longer holds {a['name']}")
        return a

    def finish_attempt(self, attempt_id, builder, result, reason="", binary_version=None,
                       log_path=None, log_sha256=None, max_transient=3):
        """result: ok | permanent | transient | rejected."""
        if result not in ("ok", "permanent", "transient", "rejected"):
            raise StateError(f"bad result {result!r}")
        now = self.clock()
        with self._tx():
            a = self._open_attempt(attempt_id, builder)
            self.db.execute(
                "UPDATE attempts SET finished=?, result=?, reason=?, binary_version=?, log_path=?, log_sha256=? WHERE id=?",
                (now, result, reason, binary_version, log_path, log_sha256, attempt_id))
            name, arch = a["name"], a["arch"]
            row = self.get(name, arch)
            if row["current_attempt"] != attempt_id:
                return "stale"  # the lease already moved on; keep the attempt record only
            if result == "ok":
                self._set(name, arch, "built", reason or f"built {binary_version}", builder=None,
                          lease_until=None, retry_after=None, current_attempt=None)
                return "built"
            if result == "transient":
                n = self._transient_count(name, arch, a["version"])
                if n < max_transient:
                    delay = TRANSIENT_BACKOFF_S[min(n - 1, len(TRANSIENT_BACKOFF_S) - 1)]
                    self._set(name, arch, "needs-build", f"given back ({n}/{max_transient}): {reason}",
                              builder=None, lease_until=None, retry_after=now + delay, current_attempt=None)
                    return "given-back"
                reason = f"gave up after {n} transient failures: {reason}"
            self._set(name, arch, "failed", reason, builder=None, lease_until=None,
                      retry_after=None, current_attempt=None)
            return "failed"

    def _transient_count(self, name, arch, version):
        last_ok = self.db.execute(
            "SELECT COALESCE(MAX(id),0) FROM attempts WHERE name=? AND arch=? AND version=? AND result='ok'",
            (name, arch, version)).fetchone()[0]
        return self.db.execute(
            "SELECT COUNT(*) FROM attempts WHERE name=? AND arch=? AND version=? AND id>? "
            "AND result IN ('transient','abandoned')", (name, arch, version, last_ok)).fetchone()[0]

    def retry(self, name, arch="x86_64"):
        with self._tx():
            row = self.get(name, arch)
            if row is None:
                raise KeyError(name)
            if row["state"] not in ("failed", "blocked"):
                raise StateError(f"{name} is {row['state']}; only failed/blocked can be retried")
            self._set(name, arch, "needs-build", "manual retry", retry_after=None)

    def reap(self, max_transient=3):
        """Take back work whose lease expired. Returns the sources affected."""
        now = self.clock()
        out = []
        with self._tx():
            stuck = self.db.execute(
                "SELECT * FROM sources WHERE state='building' AND lease_until<?", (now,)).fetchall()
            for row in stuck:
                name, arch = row["name"], row["arch"]
                self.db.execute("UPDATE attempts SET finished=?, result='abandoned', reason='lease expired' "
                                "WHERE id=? AND finished IS NULL", (now, row["current_attempt"]))
                n = self._transient_count(name, arch, row["version"])
                if n < max_transient:
                    self._set(name, arch, "needs-build", f"builder {row['builder']} went silent; given back",
                              builder=None, lease_until=None, current_attempt=None,
                              retry_after=now + TRANSIENT_BACKOFF_S[0] // 5)
                else:
                    self._set(name, arch, "failed", f"builder went silent {n} times",
                              builder=None, lease_until=None, current_attempt=None)
                out.append(name)
            vstuck = self.db.execute(
                "SELECT id FROM verifications WHERE state='running' AND lease_until<?", (now,)).fetchall()
            for v in vstuck:
                self.db.execute("UPDATE verifications SET state='pending', verifier=NULL, lease_until=NULL "
                                "WHERE id=?", (v["id"],))
        return out

    # -- reproducibility verification ------------------------------------------
    def queue_verification(self, a, binary_version):
        with self._tx():
            dup = self.db.execute(
                "SELECT 1 FROM verifications WHERE name=? AND arch=? AND binary_version=?",
                (a["name"], a["arch"], binary_version)).fetchone()
            if dup:
                return None
            cur = self.db.execute(
                "INSERT INTO verifications(name, arch, version, binary_version, binnmu, original_builder, "
                "original_attempt, state, created) VALUES (?,?,?,?,?,?,?,?,?)",
                (a["name"], a["arch"], a["version"], binary_version, a["binnmu"], a["builder"], a["id"],
                 "pending", self.clock()))
            return cur.lastrowid

    def claim_verification(self, builder, arches, lease_s):
        """A pending check that this builder did not itself build."""
        now = self.clock()
        marks = ",".join("?" for _ in arches)
        with self._tx():
            row = self.db.execute(
                f"SELECT * FROM verifications WHERE state='pending' AND arch IN ({marks}) "
                "AND original_builder<>? ORDER BY id LIMIT 1", (*arches, builder)).fetchone()
            if row is None:
                return None
            self.db.execute("UPDATE verifications SET state='running', verifier=?, lease_until=? WHERE id=?",
                            (builder, now + lease_s, row["id"]))
            return dict(row)

    def get_verification(self, vid):
        r = self.db.execute("SELECT * FROM verifications WHERE id=?", (vid,)).fetchone()
        return dict(r) if r else None

    def finish_verification(self, vid, builder, state, detail=""):
        if state not in ("ok", "mismatch", "error"):
            raise StateError(f"bad verification state {state!r}")
        with self._tx():
            v = self.get_verification(vid)
            if v is None or v["state"] != "running" or v["verifier"] != builder:
                raise StateError(f"verification {vid} is not running under {builder}")
            self.db.execute("UPDATE verifications SET state=?, detail=?, finished=? WHERE id=?",
                            (state, detail, self.clock(), vid))

    def heartbeat_verification(self, vid, builder, lease_s):
        with self._tx():
            v = self.get_verification(vid)
            if v is None or v["state"] != "running" or v["verifier"] != builder:
                raise StateError(f"verification {vid} is not running under {builder}")
            self.db.execute("UPDATE verifications SET lease_until=? WHERE id=?",
                            (self.clock() + lease_s, vid))

    def verifications(self, name=None):
        q, a = "SELECT * FROM verifications", ()
        if name:
            q, a = q + " WHERE name=?", (name,)
        return [dict(r) for r in self.db.execute(q + " ORDER BY id", a)]

    # -- replay protection -----------------------------------------------------
    def see_nonce(self, nonce, window_s):
        """True if the nonce is new. Old nonces are dropped (they can no longer
        pass the timestamp check anyway)."""
        now = self.clock()
        with self._tx():
            self.db.execute("DELETE FROM nonces WHERE seen<?", (now - 2 * window_s,))
            try:
                self.db.execute("INSERT INTO nonces(nonce, seen) VALUES (?,?)", (nonce, now))
            except sqlite3.IntegrityError:
                return False
        return True


class _Tx:
    def __init__(self, db):
        self.db = db

    def __enter__(self):
        self.db.execute("BEGIN IMMEDIATE")

    def __exit__(self, exc_type, exc, tb):
        self.db.execute("ROLLBACK" if exc_type else "COMMIT")
        return False
