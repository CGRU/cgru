import math
from pathlib import Path
import tempfile
import unittest

from workload_benchmark import Job, capacity_estimate, evidence, latency_summary, scenarios, tiles


def event(offset, state, tile=0, sequence=0, attempt=1):
    return dict(time_ms=1000 + offset, state=state, tile=tile,
                dispatch_sequence=sequence, attempt=attempt)


class WorkloadEvidenceTest(unittest.TestCase):
    def test_full_profile_separates_job_count_from_equal_work(self):
        cases = scenarios("full")
        self.assertEqual(len(cases["burst-medium"]), 8)
        self.assertEqual(len(cases["burst-high"]), 32)
        for name in ("granularity-one", "granularity-four", "granularity-sixteen"):
            jobs = cases[name]
            self.assertEqual(sum(job.width * job.height for job in jobs), 512 ** 2)
            self.assertEqual(sum(tiles(job, 64) for job in jobs), 64)
        self.assertEqual(tiles(Job(130, 150), 64), 9)
        self.assertEqual(len([job for job in cases["sustained"] if job.priority == "high"]), 12)

    def test_timing_first_dispatch_matches_its_own_attempt_and_png_commit(self):
        normal = [event(0, "queued"), event(0, "queued", tile=1),
                  event(10, "dispatched", sequence=1),
                  event(10, "dispatched", tile=1, sequence=2),
                  event(12, "started", tile=1), event(14, "started"),
                  event(34, "committed", tile=1), event(50, "committed")]
        high = [event(10, "queued"), event(11, "dispatched", sequence=3),
                event(13, "started"), event(20, "committed")]
        rows, queue, order, violations, summary = evidence(
            [Job(128, 64), Job(64, 64, "high")], [normal, high], ["done", "done"],
            ["normalhash", "highhash"], 1000, 30, 64)
        self.assertEqual(rows[0]["first_dispatch_wait_ms"], 10)
        self.assertEqual(rows[0]["first_launch_gap_ms"], 4)
        self.assertEqual(rows[0]["completion_ms"], 50)
        self.assertEqual(summary["by_priority"]["normal"]["unfinished_at_cutoff"], 1)
        self.assertEqual(summary["by_priority"]["high"]["unfinished_at_cutoff"], 0)
        self.assertEqual(summary["batch_makespan_ms"], 50)
        self.assertTrue(math.isclose(summary["jobs_per_second"], 40))
        self.assertTrue(math.isclose(summary["megapixels_per_second"], 0.24576))
        self.assertEqual(summary["peak_ready_tiles_upper_bound"], 3)
        self.assertEqual(queue[-1]["ready_tiles"], 0)
        self.assertEqual([e["job_index"] for e in order], [0, 0, 1])
        self.assertEqual(violations, 0)

    def test_failed_and_not_admitted_jobs_are_not_successful_samples(self):
        double = [event(0, "queued"), event(1, "dispatched", sequence=1),
                  event(20, "committed"), event(21, "committed")]
        rows, _, _, _, summary = evidence(
            [Job(64, 64), Job(64, 64)], [double, []], ["done", "not_submitted"],
            ["hash", None], 1000, 30, 64)
        self.assertEqual([row["status"] for row in rows], ["invalid", "not_submitted"])
        self.assertIsNone(summary["jobs_per_second"])
        self.assertEqual(summary["by_priority"]["normal"]["completion_ms"]["n"], 0)
        self.assertEqual(summary["by_priority"]["normal"]["unfinished_at_cutoff"], 2)

    def test_out_of_order_tile_is_detected_using_dispatch_sequence(self):
        records = [event(0, "queued"), event(0, "queued", tile=1),
                   event(1, "dispatched", tile=1, sequence=1), event(1, "dispatched", sequence=2)]
        _, _, _, violations, _ = evidence(
            [Job(128, 64)], [records], ["timeout"], [None], 1000, 30, 64)
        self.assertEqual(violations, 2)

    def test_unserved_waits_are_visible_at_the_cutoff(self):
        _, _, _, _, summary = evidence(
            [Job(64, 64), Job(64, 64)], [[event(5, "queued")], []],
            ["timeout", "not_submitted"], [None, None], 1000, 30, 64)
        normal = summary["by_priority"]["normal"]
        self.assertEqual(normal["planned"], 2)
        self.assertEqual(normal["admitted"], 1)
        self.assertEqual(normal["undispatched_at_cutoff"], 1)
        self.assertEqual(normal["max_elapsed_without_first_dispatch_ms"], 25)

    def test_capacity_and_percentile(self):
        with tempfile.TemporaryDirectory() as temp:
            png = Path(temp) / "input.png"
            png.write_bytes(b"sample")
            blocks, inodes = capacity_estimate([Job(130, 150)], {(130, 150): (png, None)}, 64)
            self.assertGreater(blocks * 4092, 130 * 150 * 6)
            self.assertEqual(inodes, 17)
        self.assertIsNone(latency_summary(range(19))["p95"])
        self.assertEqual(latency_summary(range(20))["p95"], 18)


if __name__ == "__main__":
    unittest.main()
