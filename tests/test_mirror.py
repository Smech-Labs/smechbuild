import os
import unittest

from smechbuild import mirror, repo, signing
from smechbuild import build as build_mod
from smechbuild import recipe
from tests.fixture import Env, fake_build


class MirrorTests(unittest.TestCase):
    def setUp(self):
        self.e = Env()
        rs = recipe.load_all(self.e.cfg.pkgs)
        with fake_build(self.e):
            outs, bi, _ = build_mod.build(self.e.cfg, rs["libfoo"], None)
        repo.publish(self.e.cfg.repo, outs, bi, sign_key=self.e.cfg.archive_key)
        self.url = self.e.start_http() + "/repo"
        self.cache = os.path.join(self.e.t, "mcache")

    def tearDown(self):
        self.e.close()

    def view(self, **kw):
        kw.setdefault("archive_pubkey", self.e.archive_pub)
        return mirror.HttpView(self.url, self.cache, **kw)

    def test_verified_index_and_package(self):
        v = self.view()
        self.assertIn("name: libfoo1", v.index_meta())
        p = v.fetch_pool("libfoo1", "1.0-1")
        self.assertTrue(os.path.isfile(p))
        self.assertEqual(v.fetch_pool("libfoo1", "1.0-1"), p)  # cached by hash

    def test_refuses_to_run_without_a_key_unless_explicitly_unsigned(self):
        with self.assertRaisesRegex(mirror.MirrorError, "unsigned"):
            mirror.HttpView(self.url, self.cache)
        mirror.HttpView(self.url, self.cache, allow_unsigned=True)

    def test_tampered_index_is_rejected(self):
        p = os.path.join(self.e.cfg.repo, "index.meta")
        with open(p) as f:
            text = f.read()
        with open(p, "w") as f:
            f.write(text.replace("depends: ", "depends: evil, ", 1))
        with self.assertRaisesRegex(mirror.MirrorError, "signature is invalid"):
            self.view().index_meta()

    def test_index_signed_by_another_key_is_rejected(self):
        other = signing.read_text(os.path.join(self.e.keys, "b1.pub"))
        with self.assertRaisesRegex(mirror.MirrorError, "signature is invalid"):
            self.view(archive_pubkey=other).index_meta()

    def test_package_swapped_on_the_server_is_rejected(self):
        p = os.path.join(self.e.cfg.repo, "pool", "libfoo1_1.0-1.spkg")
        with open(p, "wb") as f:
            f.write(b"substituted build input")
        with self.assertRaisesRegex(mirror.MirrorError, "does not match the signed index"):
            self.view().fetch_pool("libfoo1", "1.0-1")

    def test_pinned_hash_must_match(self):
        with self.assertRaisesRegex(mirror.MirrorError, "pins"):
            self.view().fetch_pool("libfoo1", "1.0-1", expect_sha256="0" * 64)

    def test_unknown_and_unsafe_names(self):
        with self.assertRaisesRegex(mirror.MirrorError, "not in the signed index"):
            self.view().fetch_pool("ghost", "1")
        with self.assertRaisesRegex(mirror.MirrorError, "unsafe"):
            self.view().fetch_pool("../x", "1")

    def test_stale_index_is_rejected(self):
        later = repo.index_generated(open(os.path.join(self.e.cfg.repo, "index.meta")).read()) + 20 * 86400
        with self.assertRaisesRegex(mirror.MirrorError, "stale"):
            self.view(clock=lambda: later).index_meta()

    def test_rollback_to_an_older_signed_index_is_rejected(self):
        self.view().index_meta()
        os.makedirs(self.cache, exist_ok=True)
        with open(os.path.join(self.cache, "index.generated"), "w") as f:
            f.write(str(2**40))
        with self.assertRaisesRegex(mirror.MirrorError, "rollback"):
            self.view().index_meta()

    def test_unsigned_server_response_is_never_accepted_with_a_key(self):
        os.unlink(os.path.join(self.e.cfg.repo, "index.meta.sig"))
        with self.assertRaises(mirror.MirrorError):
            self.view().index_meta()


if __name__ == "__main__":
    unittest.main()
