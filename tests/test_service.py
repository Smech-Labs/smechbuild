import json
import os
import time
import unittest

from smechbuild import builder, client, ingest, repo, service, signing, spkg
from tests.fixture import Env, fake_build


class AuthTests(unittest.TestCase):
    def setUp(self):
        self.e = Env()

    def tearDown(self):
        self.e.close()

    def test_valid_claim_returns_a_signed_job(self):
        r = self.e.claim("b1")
        job = r["job"]
        self.assertEqual((job["kind"], job["name"], job["binnmu"]), ("build", "libfoo", 0))
        self.assertTrue(signing.verify(self.e.archive_pub, signing.message("job", service.canonical(job)), r["sig"]))

    def test_unknown_disabled_and_wrong_key(self):
        for who, kw in (("nobody", {"key": "b1"}), ("b4", {"key": "b3"}), ("b1", {"key": "b2"})):
            with self.subTest(who), self.assertRaises(service.AuthError):
                self.e.claim(who, **kw)

    def test_signature_is_bound_to_its_purpose(self):
        env = self.e.envelope("b1", "heartbeat", "build", 1)
        with self.assertRaises(service.AuthError):
            self.e.svc.claim({**env, "arches": ["x86_64"]})

    def test_stale_and_future_timestamps_are_refused(self):
        for delta in (-1000, 1000):
            with self.subTest(delta), self.assertRaisesRegex(service.AuthError, "timestamp"):
                self.e.claim("b1", ts=int(time.time()) + delta)

    def test_replay_is_refused(self):
        env = self.e.envelope("b1", "claim", "x86_64")
        body = {**env, "arches": ["x86_64"]}
        self.e.svc.claim(body)
        with self.assertRaisesRegex(service.AuthError, "replayed"):
            self.e.svc.claim(body)

    def test_arch_restriction(self):
        with self.assertRaises(service.Forbidden):
            self.e.claim("b1", arches=("aarch64",))

    def test_tampered_arches_break_the_signature(self):
        env = self.e.envelope("b1", "claim", "x86_64")
        with self.assertRaises(service.AuthError):
            self.e.svc.claim({**env, "arches": ["x86_64", "aarch64"]})


class PipelineTests(unittest.TestCase):
    """The whole path over real HTTP with the build faked."""

    def setUp(self):
        self.e = Env()
        self.url = self.e.start_http()
        pub = signing.read_text(os.path.join(self.e.keys, "archive.pub"))
        self.c1 = client.Client(self.url, "b1", self.e.key("b1"), archive_pubkey=pub)
        self.c2 = client.Client(self.url, "b2", self.e.key("b2"), archive_pubkey=pub)

    def tearDown(self):
        self.e.close()

    def run_builder(self, c, name="b1", salt=""):
        cfg = self.e.cfg
        job = c.claim(["x86_64"])
        self.assertIsNotNone(job)
        with fake_build(self.e, salt):
            (builder.do_build if job["kind"] == "build" else builder.do_verify)(cfg, c, job, lambda *_: None)
        return job

    def test_build_publish_verify_and_dependents(self):
        j = self.run_builder(self.c1)
        self.assertEqual(j["name"], "libfoo")
        st = self.e.svc.status()
        self.assertEqual(st["sources"].get("built"), 1)
        # the dependent became buildable only now
        self.assertEqual(self.run_builder(self.c1)["name"], "app")
        # b1 built both, so b1 gets nothing to verify and b2 gets the checks
        self.assertIsNone(self.c1.claim(["x86_64"]))
        v1 = self.run_builder(self.c2)
        v2 = self.run_builder(self.c2)
        self.assertEqual({v1["kind"], v2["kind"]}, {"verify"})
        with self.e.svc._st() as st:
            self.assertEqual({v["state"] for v in st.verifications()}, {"ok"})
        # published, immutable, indexed and signed
        meta = open(os.path.join(self.e.cfg.repo, "index.meta")).read()
        self.assertIn("name: libfoo1\nversion: 1.0-1\n", meta)
        self.assertIn("sha256: ", meta)
        sig = open(os.path.join(self.e.cfg.repo, "index.meta.sig")).read().strip()
        self.assertTrue(signing.verify(self.e.archive_pub, signing.index_message("index.meta", meta.encode()), sig))
        # the log was kept
        self.assertTrue(os.path.isfile(os.path.join(self.e.cfg.logs, f"{j['attempt']}.log")))

    def test_non_reproducible_build_is_flagged(self):
        self.run_builder(self.c1, salt="builder-one")
        # builds take priority over checks, so b2 first builds the dependent...
        self.assertEqual(self.run_builder(self.c2, salt="builder-two")["kind"], "build")
        # ...and then gets the check of libfoo, which it reproduces with different bytes
        self.assertEqual(self.run_builder(self.c2, salt="builder-two")["kind"], "verify")
        with self.e.svc._st() as st:
            v = st.verifications("libfoo")[0]
        self.assertEqual(v["state"], "mismatch")
        self.assertIn("libfoo1", v["detail"])

    def test_cannot_finish_someone_elses_attempt_or_after_losing_the_lease(self):
        job = self.c1.claim(["x86_64"])
        with self.assertRaises(client.ClientError) as cm:
            self.c2.finish(job["attempt"], "permanent", {"reason": "not mine"})
        self.assertIn("409", str(cm.exception))
        with self.e.svc._st() as st:
            st.clock = lambda: time.time() + 10_000
            st.reap()
        with self.assertRaises(client.ClientError):
            self.c1.finish(job["attempt"], "ok", {"files": {}, "buildinfo": {}})

    def test_transient_failure_is_given_back_and_permanent_sticks(self):
        job = self.c1.claim(["x86_64"])
        self.assertEqual(self.c1.finish(job["attempt"], "transient", {"reason": "network"})["state"], "given-back")
        with self.e.svc._st() as st:
            self.assertEqual(st.get("libfoo")["state"], "needs-build")
            st.db.execute("UPDATE sources SET retry_after=NULL")
        job = self.c1.claim(["x86_64"])
        self.assertEqual(self.c1.finish(job["attempt"], "permanent", {"reason": "compile error"})["state"], "failed")
        self.assertEqual(self.e.svc.status()["attention"][0]["name"], "libfoo")

    def test_upload_hash_and_size_are_enforced(self):
        job = self.c1.claim(["x86_64"])
        p = os.path.join(self.e.t, "x.spkg")
        with open(p, "wb") as f:
            f.write(b"hello")
        sha = self.c1.upload(job["attempt"], p)
        self.assertEqual(len(sha), 64)
        # claim a lie about the hash: sign a different sha than the body
        env = self.c1._env("upload", job["attempt"], "y.spkg", 5, "0" * 64)
        import urllib.request, urllib.error
        req = urllib.request.Request(
            f"{self.url}/v1/upload/{job['attempt']}/y.spkg", data=b"hello", method="PUT",
            headers={"Content-Length": "5", "X-Content-SHA256": "0" * 64, "X-Builder": "b1",
                     "X-Timestamp": str(env["ts"]), "X-Nonce": env["nonce"], "X-Signature": env["sig"]})
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(req)
        self.assertEqual(cm.exception.code, 400)
        cm.exception.close()
        # filenames are restricted
        with self.assertRaises(client.ClientError):
            self.c1.upload(job["attempt"], p, "evil.sh")

    def test_repo_is_served_read_only_without_escapes(self):
        import urllib.request, urllib.error
        self.assertEqual(urllib.request.urlopen(self.url + "/repo/index.txt").status, 200)
        for bad in ("/repo/../q.db", "/repo/%2e%2e/q.db", "/repo/.lock", "/repo/nothing"):
            with self.subTest(bad), self.assertRaises(urllib.error.HTTPError) as cm:
                urllib.request.urlopen(self.url + bad)
            self.assertEqual(cm.exception.code, 404)


class IngestTests(unittest.TestCase):
    """Direct ingest checks: each one must reject and publish nothing."""

    def setUp(self):
        self.e = Env()
        self.job = self.e.claim("b1")["job"]
        with self.e.svc._st() as st:
            self.a = st.attempt(self.job["attempt"])
            self.row = st.get("libfoo")
        self.r = __import__("smechbuild.recipe", fromlist=["x"]).load_all(self.e.cfg.pkgs)
        with fake_build(self.e):
            from smechbuild import build as b
            self.outs, self.bi, _ = b.build(self.e.cfg, self.r["libfoo"], None)
        self.inc = os.path.join(self.e.t, "inc")
        os.makedirs(self.inc)
        for o in self.outs:
            os.link(o, os.path.join(self.inc, os.path.basename(o)))
        self.files = {os.path.basename(o): spkg.file_sha256(o) for o in self.outs}

    def tearDown(self):
        self.e.close()

    def ingest(self, **over):
        payload = {"files": self.files, "buildinfo": self.bi}
        payload.update(over)
        return ingest.ingest_build(self.e.cfg, self.row, self.a, payload, self.inc, self.r)

    def published(self):
        return repo.scan(self.e.cfg.repo)

    def test_good_upload_is_published(self):
        self.assertEqual(len(self.ingest()), 1)
        self.assertEqual(len(self.published()), 1)

    def rejects(self, pattern, **over):
        with self.assertRaisesRegex(ingest.IngestRejected, pattern):
            self.ingest(**over)
        self.assertEqual(self.published(), {})

    def test_rejections(self):
        bad = lambda **k: {**self.bi, **k}
        self.rejects("source is", buildinfo=bad(source="app"))
        self.rejects("version is", buildinfo=bad(version="9.9-1"))
        self.rejects("different recipe", buildinfo=bad(recipe_digest="0" * 64))
        self.rejects("build scripts differ", buildinfo=bad(builder_digest="0" * 16))
        self.rejects("expected files", files={})
        self.rejects("expected files", files={**self.files, "extra_1.0-1.spkg": "0" * 64})
        self.rejects("do not match the manifest", files={k: "0" * 64 for k in self.files})
        self.rejects("not a published package", buildinfo=bad(build_depends=[
            {"name": "ghost", "version": "1", "sha256": "0" * 64, "abi": ""}]))

    def test_tampered_bytes_are_rejected(self):
        name = next(iter(self.files))
        path = os.path.join(self.inc, name)
        os.unlink(path)
        open(path, "wb").write(b"not a package")
        self.rejects("do not match the manifest")

    def test_stale_recipe_is_rejected(self):
        self.row = {**self.row, "digest": "f" * 64}
        self.rejects("changed while")

    def test_hostile_archive_members_are_rejected(self):
        import io, tarfile
        pd = os.path.join(self.e.t, "pd")
        os.makedirs(pd)
        open(os.path.join(pd, "ok"), "w").write("x")
        path = os.path.join(self.e.t, "evil.spkg")
        spkg.write(path, {"name": "libfoo1", "version": "1.0-1", "source": "libfoo"}, pd)
        # rebuild data.tar.xz with a traversal member and a setuid file
        with tarfile.open(path) as outer:
            ctl = outer.extractfile("control.tar.xz").read()
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:xz") as t:
            ti = tarfile.TarInfo("../../etc/cron.d/x"); ti.size = 1
            t.addfile(ti, io.BytesIO(b"x"))
            ti = tarfile.TarInfo("usr/bin/su"); ti.size = 1; ti.mode = 0o4755
            t.addfile(ti, io.BytesIO(b"x"))
        with tarfile.open(path, "w") as outer:
            for n, blob in (("control.tar.xz", ctl), ("data.tar.xz", buf.getvalue())):
                ti = tarfile.TarInfo(n); ti.size = len(blob)
                outer.addfile(ti, io.BytesIO(blob))
        problems = ingest.audit_spkg(path)
        self.assertTrue(any("unsafe member path" in p for p in problems), problems)
        self.assertTrue(any("setuid" in p for p in problems), problems)

    def test_published_versions_are_immutable(self):
        self.ingest()
        name = next(iter(self.files))
        # same bytes again: fine (idempotent)
        self.ingest()
        # different bytes under the same name+version: refused
        with fake_build(self.e, "different"):
            from smechbuild import build as b
            outs2, bi2, _ = b.build(self.e.cfg, self.r["libfoo"], None, workname="again")
        os.unlink(os.path.join(self.inc, name))
        os.link(outs2[0], os.path.join(self.inc, name))
        with self.assertRaisesRegex(ingest.IngestRejected, "immutable"):
            ingest.ingest_build(self.e.cfg, self.row, self.a,
                                {"files": {name: spkg.file_sha256(outs2[0])}, "buildinfo": bi2}, self.inc, self.r)


if __name__ == "__main__":
    unittest.main()
