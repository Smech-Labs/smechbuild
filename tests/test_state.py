import os
import subprocess
import sys
import unittest

from smechbuild import graph, recipe, state
from tests.helpers import write_recipe, tmpdir

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class Clock:
    def __init__(self):
        self.t = 1_000_000.0

    def __call__(self):
        return self.t


class StateTests(unittest.TestCase):
    def setUp(self):
        self.t = tmpdir()
        write_recipe(self.t.name, "a", packages={"pa": ["x"]})
        write_recipe(self.t.name, "b", build_depends="pa", packages={"pb": ["x"]})
        self.rs = recipe.load_all(self.t.name)
        self.dg = {n: recipe.digest(r) for n, r in self.rs.items()}
        self.clock = Clock()
        self.st = state.State(os.path.join(self.t.name, "db"), clock=self.clock)

    def tearDown(self):
        self.st.close()
        self.t.cleanup()

    def sync(self, infos=None, repo=None):
        self.st.sync(self.rs, graph.plan(self.rs, infos or {}, repo or {}), self.dg)

    def claim(self, builder="w1"):
        return self.st.claim(builder, ["x86_64"], 600)

    def test_claim_is_exclusive_and_dependency_ordered(self):
        self.sync()
        self.assertEqual(self.st.get("b")["state"], "dep-wait")
        job = self.claim()
        self.assertEqual((job["name"], job["binnmu"]), ("a", 0))
        self.assertIsNone(self.claim("w2"))
        self.assertEqual(self.st.finish_attempt(job["attempt"], "w1", "ok", binary_version="1.0-1"), "built")
        self.assertEqual(self.st.get("a")["state"], "built")

    def test_only_the_claimant_can_finish_or_heartbeat(self):
        self.sync()
        job = self.claim("w1")
        with self.assertRaisesRegex(state.StateError, "belongs to w1"):
            self.st.finish_attempt(job["attempt"], "w2", "ok")
        with self.assertRaises(state.StateError):
            self.st.heartbeat(job["attempt"], "w2", 600)
        self.st.heartbeat(job["attempt"], "w1", 600)
        self.st.finish_attempt(job["attempt"], "w1", "ok")
        with self.assertRaisesRegex(state.StateError, "already finished"):
            self.st.finish_attempt(job["attempt"], "w1", "ok")

    def test_permanent_failure_is_sticky_until_recipe_changes(self):
        self.sync()
        job = self.claim()
        self.assertEqual(self.st.finish_attempt(job["attempt"], "w1", "permanent", "boom"), "failed")
        self.sync()
        self.assertEqual(self.st.get("a")["state"], "failed")
        self.dg["a"] = "changed"
        self.sync()
        self.assertEqual(self.st.get("a")["state"], "needs-build")

    def test_transient_failures_back_off_then_give_up(self):
        self.sync()
        seen = []
        for _ in range(3):
            job = self.claim()
            self.assertIsNotNone(job, seen)
            seen.append(self.st.finish_attempt(job["attempt"], "w1", "transient", "network", max_transient=3))
            if seen[-1] == "given-back":
                self.assertIsNone(self.claim(), "must wait out the back-off")
                self.clock.t += state.TRANSIENT_BACKOFF_S[-1] + 1
        self.assertEqual(seen, ["given-back", "given-back", "failed"])
        self.assertIn("gave up after 3", self.st.get("a")["reason"])

    def test_lease_expiry_gives_work_back(self):
        self.sync()
        job = self.claim("w1")
        self.assertEqual(self.st.reap(), [])
        self.clock.t += 601
        self.assertEqual(self.st.reap(), ["a"])
        self.assertEqual(self.st.get("a")["state"], "needs-build")
        self.assertEqual(self.st.attempt(job["attempt"])["result"], "abandoned")
        with self.assertRaises(state.StateError):  # the old builder cannot finish it any more
            self.st.finish_attempt(job["attempt"], "w1", "ok")
        self.clock.t += 600
        self.assertIsNotNone(self.claim("w2"))

    def test_heartbeat_extends_the_lease(self):
        self.sync()
        job = self.claim()
        self.clock.t += 500
        self.st.heartbeat(job["attempt"], "w1", 600)
        self.clock.t += 500
        self.assertEqual(self.st.reap(), [])

    def test_binnmu_counter_counts_successful_builds_of_the_same_version(self):
        self.sync()
        j1 = self.claim()
        self.st.finish_attempt(j1["attempt"], "w1", "ok", binary_version="1.0-1")
        self.dg["a"] = "changed"
        self.sync({"a": {"version": "1.0-1", "recipe_digest": "x"}})  # recipe changed -> rebuild
        self.assertEqual(self.st.get("a")["state"], "needs-build")
        j2 = self.claim()
        self.assertEqual(j2["binnmu"], 1)

    def test_priority_and_weight_order(self):
        write_recipe(self.t.name, "c", packages={"pc": ["x"]})
        write_recipe(self.t.name, "d", packages={"pd": ["x"]})
        with open(os.path.join(self.t.name, "d", "control")) as f:
            text = f.read()
        with open(os.path.join(self.t.name, "d", "control"), "w") as f:
            f.write(text.replace("Build-System", "Priority: required\nBuild-System"))
        self.rs = recipe.load_all(self.t.name)
        self.dg = {n: recipe.digest(r) for n, r in self.rs.items()}
        self.st.sync(self.rs, graph.plan(self.rs, {}, {}), self.dg, weights={"c": 5, "a": 1})
        order = []
        while True:
            job = self.claim()
            if job is None:
                break
            order.append(job["name"])
            self.st.finish_attempt(job["attempt"], "w1", "ok")
        self.assertEqual(order[0], "d")           # required beats standard
        self.assertEqual(order[1:3], ["c", "a"])  # then heavier first

    def test_verification_goes_to_a_different_builder(self):
        self.sync()
        job = self.claim("w1")
        self.st.finish_attempt(job["attempt"], "w1", "ok", binary_version="1.0-1")
        vid = self.st.queue_verification(self.st.attempt(job["attempt"]), "1.0-1")
        self.assertIsNone(self.st.queue_verification(self.st.attempt(job["attempt"]), "1.0-1"))
        self.assertIsNone(self.st.claim_verification("w1", ["x86_64"], 600))
        v = self.st.claim_verification("w2", ["x86_64"], 600)
        self.assertEqual(v["id"], vid)
        with self.assertRaises(state.StateError):
            self.st.finish_verification(vid, "w3", "ok")
        self.st.finish_verification(vid, "w2", "ok")
        self.assertEqual(self.st.get_verification(vid)["state"], "ok")

    def test_nonce_is_single_use(self):
        self.assertTrue(self.st.see_nonce("n1", 120))
        self.assertFalse(self.st.see_nonce("n1", 120))

    def test_old_v1_database_is_set_aside(self):
        import sqlite3
        p = os.path.join(self.t.name, "old.db")
        c = sqlite3.connect(p)
        c.execute("CREATE TABLE sources (name TEXT PRIMARY KEY, version TEXT, state TEXT)")
        c.commit()
        c.close()
        state.State(p).close()
        self.assertTrue(os.path.exists(p + ".v1"))


class ConcurrencyTests(unittest.TestCase):
    def test_many_processes_never_claim_the_same_source(self):
        with tmpdir() as t:
            for i in range(30):
                write_recipe(t, f"p{i:02}", packages={f"p{i:02}-bin": ["x"]})
            rs = recipe.load_all(t)
            dg = {n: recipe.digest(r) for n, r in rs.items()}
            db = os.path.join(t, "q.db")
            st = state.State(db)
            st.sync(rs, graph.plan(rs, {}, {}), dg)
            st.close()
            code = (
                "import sys; sys.path.insert(0, sys.argv[1])\n"
                "from smechbuild import state\n"
                "st = state.State(sys.argv[2])\n"
                "while True:\n"
                "    j = st.claim(sys.argv[3], ['x86_64'], 600)\n"
                "    if j is None: break\n"
                "    print(j['name'], flush=True)\n"
                "    st.finish_attempt(j['attempt'], sys.argv[3], 'ok')\n"
            )
            procs = [subprocess.Popen([sys.executable, "-I", "-c", code, ROOT, db, f"w{i}"],
                                      stdout=subprocess.PIPE, text=True) for i in range(8)]
            claimed = []
            for p in procs:
                out, _ = p.communicate(timeout=120)
                self.assertEqual(p.returncode, 0)
                claimed += out.split()
            self.assertEqual(len(claimed), 30)
            self.assertEqual(len(set(claimed)), 30, "a source was handed to two builders")


if __name__ == "__main__":
    unittest.main()
