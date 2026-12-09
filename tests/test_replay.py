"""Behavioural tests for the in-process replay engine.

These dlopen the real sample plugins into the test process, so they also
exercise the loader, the hot swap and post-unload attribution.

Run with:  python3 -I -m unittest discover -s tests -t . -v
"""

import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from qc_diag import elf
from qc_diag.replay import MAX_BACKLOG, MAX_BATCHES, Replay, ReplayError  # noqa: E402

SAMPLES = os.path.join(ROOT, "samples")
V1 = os.path.join(SAMPLES, "libqc_grader-v1.so")
V2 = os.path.join(SAMPLES, "libqc_grader-v2.so")
# Valid ELF with a build ID, but no qc_callback export.
NOCB = os.path.join(SAMPLES, "libqc_grader-nocb.so")


def _ids():
    with open(V1, "rb") as fh:
        v1 = elf.parse_build_id(fh.read())
    with open(V2, "rb") as fh:
        v2 = elf.parse_build_id(fh.read())
    return v1, v2


V1_ID, V2_ID = _ids()


def timeline(*steps):
    out = []
    for step in steps:
        if step == "swap":
            out.append({"type": "swap", "source": V2})
        elif step.startswith("d:"):
            out.append({"type": "dispatch", "batch_no": step[2:]})
        else:
            out.append({"type": "complete", "batch_no": step[2:]})
    return out


class ReplayTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="qc-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def make(self, tl, auto_start=True):
        live = os.path.join(self.tmp, "live", "libqc_grader.so")
        os.makedirs(os.path.dirname(live), exist_ok=True)
        with open(V1, "rb") as src, open(live, "wb") as out:
            out.write(src.read())
        rp = Replay(
            plugin_path=live,
            timeline=tl,
            workdir=os.path.join(self.tmp, "work"),
            auto_start=auto_start,
        )
        self.addCleanup(rp.close)
        return rp


class BindingTests(ReplayTestCase):
    def test_late_completion_stays_on_old_build(self):
        rp = self.make(
            timeline(
                "d:A",
                "d:B",
                "c:A",  # completes under v1
                "swap",
                "c:B",  # completes after swap, still bound to v1
            )
        )
        results = rp.claim(10)
        self.assertEqual([r["batch_no"] for r in results], ["A", "B"])
        self.assertEqual(results[0]["build_id"], V1_ID)
        self.assertEqual(results[1]["build_id"], V1_ID)
        self.assertTrue(results[1]["completed_after_swap"])
        self.assertFalse(results[1]["bound_generation_current_at_completion"])

    def test_claim_after_unload_is_accurate(self):
        # The old generation is dlclose()d by the swap; its snapshot must
        # still yield the build ID and callback address for late batches.
        rp = self.make(timeline("d:A", "swap", "c:A"))
        self.assertEqual(rp.state()["state"], "done")
        gens = rp.state()["generations"]
        self.assertEqual(len(gens), 2)
        self.assertFalse(gens[0]["loaded"], "old build must be unloaded by swap")
        self.assertTrue(gens[1]["loaded"])
        results = rp.claim(10)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["build_id"], V1_ID)
        self.assertEqual(results[0]["plugin_generation"], 1)
        self.assertEqual(results[0]["callback_addr"], gens[0]["callback_addr"])

    def test_callback_addresses_differ_between_builds(self):
        rp = self.make(timeline("d:A", "swap", "d:B", "c:B", "c:A"))
        results = rp.claim(10)
        addrs = {r["build_id"]: r["callback_addr"] for r in results}
        self.assertEqual(addrs[V1_ID] != addrs[V2_ID], True)
        gens = {g["build_id"]: g for g in rp.state()["generations"]}
        self.assertEqual(gens[V1_ID]["reported_build_id"], "v1-20241105-ab12cd")
        self.assertEqual(gens[V2_ID]["reported_build_id"], "v2-20241202-feed99")

    def test_each_batch_exactly_once(self):
        steps = ["d:%d" % i for i in range(6)] + ["c:%d" % i for i in range(6)]
        steps.insert(3, "swap")
        rp = self.make(timeline(*steps))
        results = []
        while not rp.done or rp.state()["backlog"]:
            got = rp.claim(2)
            if not got and rp.done:
                break
            results.extend(got)
        self.assertEqual(len(results), 6)
        self.assertEqual({r["batch_no"] for r in results}, {str(i) for i in range(6)})

    def test_completion_order_is_preserved(self):
        rp = self.make(timeline("d:A", "d:B", "d:C", "c:C", "swap", "c:A", "c:B"))
        results = rp.claim(10)
        self.assertEqual([r["batch_no"] for r in results], ["C", "A", "B"])


class BackpressureTests(ReplayTestCase):
    def test_pause_at_capacity_and_resume_on_claim(self):
        n = 10
        tl = ["d:%d" % i for i in range(n)] + ["c:%d" % i for i in range(n)]
        tl.append("swap")
        rp = self.make(timeline(*tl))
        state = rp.state()
        self.assertEqual(state["state"], "paused_waiting_for_read")
        self.assertEqual(state["backlog"], MAX_BACKLOG)
        self.assertEqual(state["stats"]["backlog_peak"], MAX_BACKLOG)
        self.assertEqual(state["stats"]["read_pauses"], 1)

        results = rp.claim(3)
        self.assertEqual(len(results), 3)
        self.assertEqual(rp.state()["state"], "done")
        self.assertEqual(rp.stats_view()["backlog_peak"], MAX_BACKLOG)
        self.assertEqual(rp.stats_view()["read_pauses"], 1)

        rest = rp.claim(100)
        self.assertEqual(len(rest), n - 3)
        self.assertEqual(len(results) + len(rest), n)
        self.assertEqual(rp.stats_view()["claimed"], n)

    def test_peak_never_exceeds_capacity(self):
        tl = ["d:%d" % i for i in range(20)] + ["c:%d" % i for i in range(20)]
        tl.append("swap")
        rp = self.make(timeline(*tl))
        rp.claim(1)
        rp.claim(1)
        self.assertEqual(rp.stats_view()["backlog_peak"], MAX_BACKLOG)
        self.assertGreaterEqual(rp.stats_view()["read_pauses"], 1)
        rp.claim(100)
        self.assertLessEqual(rp.stats_view()["backlog_peak"], MAX_BACKLOG)

    def test_manual_advance_steps(self):
        tl = ["d:0", "d:1", "c:0", "c:1", "swap"]
        rp = self.make(timeline(*tl), auto_start=False)
        state = rp.advance(2)
        self.assertEqual(state["stats"]["events_processed"], 2)
        self.assertEqual(state["state"], "running")
        state = rp.advance(100)
        self.assertEqual(state["state"], "done")

    def test_claim_while_empty_and_not_done(self):
        rp = self.make(timeline("d:0", "c:0", "swap"), auto_start=False)
        self.assertEqual(rp.claim(5), [])
        self.assertEqual(rp.state()["stats"]["claimed"], 0)
        self.assertEqual(rp.advance(10)["state"], "done")
        self.assertEqual(len(rp.claim(5)), 1)


class FailedSwapTests(ReplayTestCase):
    """A swap to an incompatible build must be contained, not thrown."""

    def make_with_bad_swap(self, extra=()):
        # The caller-supplied swap source lives outside the samples dir, so
        # "putting the correct file back" is just rewriting that file.
        bad_source = os.path.join(self.tmp, "incoming.so")
        shutil.copyfile(NOCB, bad_source)
        tl = (
            [{"type": "dispatch", "batch_no": "%d" % i} for i in range(9)]
            + [{"type": "complete", "batch_no": "%d" % i} for i in range(9)]
            + [{"type": "swap", "source": bad_source}]
            + list(extra)
        )
        live = os.path.join(self.tmp, "live", "libqc_grader.so")
        os.makedirs(os.path.dirname(live), exist_ok=True)
        with open(V1, "rb") as src, open(live, "wb") as out:
            out.write(src.read())
        rp = Replay(
            plugin_path=live,
            timeline=tl,
            workdir=os.path.join(self.tmp, "work"),
            auto_start=True,
        )
        self.addCleanup(rp.close)
        return rp, live

    def test_claim_from_paused_replay_delivers_results_then_fails(self):
        # 8 completions fill the backlog and pause; the swap follows.  A claim
        # frees slots, so the pump runs into the swap.  It must not raise and
        # must return the results it took out of the backlog.
        rp, live = self.make_with_bad_swap()
        self.assertEqual(rp.state()["state"], "paused_waiting_for_read")
        results = rp.claim(8)
        self.assertEqual([r["batch_no"] for r in results], ["%d" % i for i in range(8)])
        state = rp.state()
        self.assertEqual(state["state"], "failed_swap")
        self.assertTrue(state["failed"])
        self.assertEqual(state["failure"]["event"], "swap")
        self.assertEqual(state["failure"]["attempted_generation"], 2)
        self.assertIn("qc_callback", state["failure"]["reason"])
        self.assertEqual(state["next_step"], "swap")
        self.assertEqual(state["stats"]["claimed"], 8)
        self.assertEqual(state["stats"]["swap_failures"], 1)
        # Nothing was committed: old build still loaded, live file unchanged,
        # only the successful generation's snapshot exists.
        self.assertEqual([g["generation"] for g in state["generations"]], [1])
        self.assertTrue(state["generations"][0]["loaded"])
        with open(live, "rb") as fh, open(V1, "rb") as old:
            self.assertEqual(fh.read(), old.read())
        snapshots = os.listdir(os.path.join(rp.workdir, "generations"))
        self.assertEqual(snapshots, ["gen-0001.so"])

    def test_remaining_backlog_survives_failure(self):
        rp, _ = self.make_with_bad_swap()
        # Claim fewer than 8 so one completion is still blocked behind the pause.
        first = rp.claim(3)
        self.assertEqual(len(first), 3)
        state = rp.state()
        self.assertEqual(state["state"], "failed_swap")
        # The paused completion was recorded by the resumed pump; backlog holds
        # the outstanding results, exactly once each.
        self.assertEqual(state["backlog"], 6)  # 9 completed - 3 claimed
        rest = rp.claim(10)
        self.assertEqual(len(rest), 6)
        self.assertEqual(len(first) + len(rest), 9)
        self.assertEqual(
            {r["batch_no"] for r in first + rest}, {"%d" % i for i in range(9)}
        )

    def test_advance_after_restoring_source_resumes_and_attributes(self):
        rp, _ = self.make_with_bad_swap(
            extra=[
                {"type": "dispatch", "batch_no": "AFTER"},
                {"type": "complete", "batch_no": "AFTER"},
            ]
        )
        rp.claim(8)
        self.assertEqual(rp.state()["state"], "failed_swap")
        rp.claim(10)  # drain everything, so only the swap remains
        self.assertEqual(rp.state()["state"], "failed_swap")
        # Put the correct new build back at the source path and step on.
        with open(rp.timeline[rp._index]["source"], "wb") as out:
            with open(V2, "rb") as fixed:
                out.write(fixed.read())
        state = rp.advance()
        self.assertEqual(state["state"], "done")
        self.assertFalse(state["failed"])
        self.assertEqual(state["stats"]["swap_failures"], 1)
        gens = {g["generation"]: g for g in state["generations"]}
        self.assertEqual(set(gens), {1, 2})
        self.assertFalse(gens[1]["loaded"])
        self.assertTrue(gens[2]["loaded"])
        self.assertEqual(gens[2]["build_id"], V2_ID)
        results = rp.claim(10)
        self.assertEqual([r["batch_no"] for r in results], ["AFTER"])
        after = results[0]
        self.assertEqual(after["build_id"], V2_ID)
        self.assertEqual(after["plugin_generation"], 2)

    def test_valid_source_still_swaps_normally(self):
        rp, _ = self.make_with_bad_swap()
        rp.claim(8)
        self.assertEqual(rp.state()["state"], "failed_swap")
        source = rp.timeline[rp._index]["source"]
        with open(source, "wb") as out:
            with open(V2, "rb") as fixed:
                out.write(fixed.read())
        state = rp.advance()
        self.assertEqual(state["state"], "done")
        self.assertEqual(len(state["generations"]), 2)


class ValidationTests(ReplayTestCase):
    def assert_rejected(self, tl):
        with self.assertRaises(ReplayError):
            self.make(timeline(*tl))

    def test_requires_swap(self):
        self.assert_rejected(["d:A", "c:A"])

    def test_two_swaps_rejected(self):
        self.assert_rejected(["d:A", "swap", "c:A", "swap"])

    def test_batch_completed_before_dispatch(self):
        self.assert_rejected(["c:A", "d:A", "swap"])

    def test_batch_dispatched_twice(self):
        self.assert_rejected(["d:A", "d:A", "c:A", "swap"])

    def test_batch_never_completed(self):
        self.assert_rejected(["d:A", "swap"])

    def test_at_most_64_batches(self):
        tl = ["d:%d" % i for i in range(MAX_BATCHES)] + [
            "c:%d" % i for i in range(MAX_BATCHES)
        ]
        tl.append("swap")
        rp = self.make(timeline(*tl))
        # drain everything so all handles are released
        while not rp.done or rp.state()["backlog"]:
            if not rp.claim(MAX_BACKLOG):
                break
        self.assertEqual(rp.stats_view()["claimed"], MAX_BATCHES)
        too_many = tl[: MAX_BATCHES + 1] + tl[MAX_BATCHES:]
        self.assert_rejected(too_many)

    def test_empty_timeline_rejected(self):
        self.assert_rejected([])

    def test_unknown_batch_in_timeline(self):
        with self.assertRaises(ReplayError):
            self.make([{"type": "complete", "batch_no": "A"}])


if __name__ == "__main__":
    unittest.main()
