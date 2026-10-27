import io
import os
import tarfile
import unittest
import urllib.error
from unittest import mock

from smechbuild import build as build_mod
from smechbuild import config, errors, fetch, recipe, sandbox
from smechbuild.recipe import SourceFile
from tests.helpers import write_recipe, tmpdir


def make_cfg(t, **over):
    p = os.path.join(t, "c.toml")
    with open(p, "w") as f:
        f.write('pkgs="p"\nrepo="r"\nwork="w"\ncache="c"\ndb="d"\n'
                + "".join(f"{k} = {v!r}\n".replace("'", '"') for k, v in over.items()))
    return config.load(p)


class SandboxFlagTests(unittest.TestCase):
    def test_command_is_locked_down(self):
        with tmpdir() as t:
            write_recipe(t, "x")
            r = recipe.load(os.path.join(t, "x"))
            cfg = make_cfg(t, toolchain="/opt/tc")
            dirs = {k: f"/w/{k}" for k in ("src", "obj", "destdir", "sysroot")}
            cmd = sandbox.command(cfg, r, dirs, {"A": "1"}, "n")
            joined = " ".join(cmd)
            for flag in ("--network=none", "--cap-drop=ALL", "--security-opt=no-new-privileges", "--read-only",
                         "--userns=keep-id", "--memory=6g", "--memory-swap=6g", "--pids-limit=4096",
                         "--ulimit core=0", "--timeout=14400"):
                self.assertIn(flag, joined)
            self.assertIn("/w/sysroot:/sysroot:ro", joined)
            self.assertIn(f"{r.path}:/recipe:ro", joined)
            self.assertIn("/opt/tc:/toolchain:ro", joined)
            self.assertNotIn("--privileged", joined)
            self.assertNotIn("--network=host", joined)
            # the only writable mounts are the build directories
            rw = [c for c in cmd if c.endswith(":rw")]
            self.assertEqual(sorted(c.split(":")[1] for c in rw), ["/build/obj", "/build/src", "/destdir"])

    def test_log_is_truncated_not_unbounded(self):
        with tmpdir() as t:
            cfg = make_cfg(t, max_log=2000)
            log = os.path.join(t, "log")
            with mock.patch.object(sandbox, "command",
                                   return_value=["sh", "-c", "head -c 5000000 /dev/zero | tr '\\0' x"]):
                sandbox.run(cfg, None, {}, {}, log, "n")
            self.assertLess(os.path.getsize(log), 2400)
            self.assertIn("log truncated", open(log, "rb").read().decode(errors="replace"))

    def test_podman_faults_are_transient_and_build_failures_are_not(self):
        with tmpdir() as t:
            cfg = make_cfg(t)
            for code, transient in ((125, True), (126, True), (2, False), (1, False)):
                with self.subTest(code), mock.patch.object(sandbox, "command", return_value=["sh", "-c", f"exit {code}"]):
                    with self.assertRaises(sandbox.SandboxError) as cm:
                        sandbox.run(cfg, None, {}, {}, os.path.join(t, "log"), "n")
                    self.assertEqual(cm.exception.transient, transient)


class UnpackLimitTests(unittest.TestCase):
    def tar(self, t, members):
        path = os.path.join(t, "s.tar")
        with tarfile.open(path, "w") as tf:
            for name, data in members:
                ti = tarfile.TarInfo(name)
                ti.size = len(data)
                tf.addfile(ti, io.BytesIO(data))
        return path

    def test_file_count_and_size_limits(self):
        with tmpdir() as t:
            many = self.tar(t, [(f"top/f{i}", b"x") for i in range(50)])
            with self.assertRaisesRegex(build_mod.BuildError, "beyond the limit"):
                build_mod.unpack(many, os.path.join(t, "o1"), max_files=10)
            big = self.tar(t, [("top/big", b"x" * 5000)])
            with self.assertRaisesRegex(build_mod.BuildError, "beyond the limit"):
                build_mod.unpack(big, os.path.join(t, "o2"), max_bytes=1000)

    def test_path_traversal_is_refused(self):
        with tmpdir() as t:
            evil = self.tar(t, [("top/../../escape", b"x"), ("top/ok", b"y")])
            with self.assertRaises(build_mod.BuildError):
                build_mod.unpack(evil, os.path.join(t, "o"))
            self.assertFalse(os.path.exists(os.path.join(t, "escape")))

    def test_normal_archive_strips_the_top_directory(self):
        with tmpdir() as t:
            ok = self.tar(t, [("pkg-1.0/configure", b"#!/bin/sh"), ("pkg-1.0/src/a.c", b"int a;")])
            build_mod.unpack(ok, os.path.join(t, "o"))
            self.assertTrue(os.path.isfile(os.path.join(t, "o", "src", "a.c")))


class FailureClassificationTests(unittest.TestCase):
    src = SourceFile("a" * 64, 5, "https://example.org/x.tar.xz", "x.tar.xz")

    def fetch_with(self, exc):
        with tmpdir() as t, mock.patch("urllib.request.urlopen", side_effect=exc):
            with self.assertRaises(fetch.FetchError) as cm:
                fetch.fetch(self.src, t)
            return errors.classify(cm.exception)

    def test_network_and_5xx_are_transient_404_and_bad_hash_are_not(self):
        h = lambda code: urllib.error.HTTPError("u", code, "m", {}, None)
        self.assertEqual(self.fetch_with(urllib.error.URLError("dns")), "transient")
        self.assertEqual(self.fetch_with(TimeoutError()), "transient")
        self.assertEqual(self.fetch_with(h(503)), "transient")
        self.assertEqual(self.fetch_with(h(404)), "permanent")

    def test_hash_mismatch_is_permanent(self):
        class R(io.BytesIO):
            def __enter__(self): return self
            def __exit__(self, *a): return False
        with tmpdir() as t, mock.patch("urllib.request.urlopen", return_value=R(b"wrong")):
            with self.assertRaises(fetch.FetchError) as cm:
                fetch.fetch(self.src, t)
            self.assertEqual(errors.classify(cm.exception), "permanent")
            self.assertFalse(os.path.exists(os.path.join(t, "sources", "a" * 64)))


if __name__ == "__main__":
    unittest.main()
