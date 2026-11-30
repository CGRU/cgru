"""Measure image-job workloads using isolated, native Afanasy clusters on Linux."""
import argparse
from collections import Counter
import csv
import hashlib
import json
import math
import os
from pathlib import Path
import platform
import statistics
import subprocess
import sys
import tempfile
import time
from typing import NamedTuple

BLOCK_PAYLOAD = 4092


class Job(NamedTuple):
    width: int
    height: int
    priority: str = "normal"
    offset_ms: int = 0


def scenarios(profile):
    quick = profile == "quick"
    small, medium, large = (130, 150), (257, 193), (513, 385)
    return {
        "size-small": [Job(*small)],
        "size-medium": [Job(*medium)],
        "size-large": [Job(*large)],
        "burst-medium": [Job(*small)] * (3 if quick else 8),
        "burst-high": [Job(*small)] * (6 if quick else 32),
        "granularity-one": [Job(512, 512)],
        "granularity-four": [Job(256, 256)] * 4,
        "granularity-sixteen": [Job(128, 128)] * 16,
        "mixed": [Job(*large)] + [Job(*small)] * (1 if quick else 3) +
                 [Job(126, 126, "high", 2500)] * (2 if quick else 4),
        "sustained": [Job(*medium)] + [Job(*small)] * (1 if quick else 3) +
                     [Job(126, 126, "high", 2500 + 1000 * i) for i in range(4 if quick else 12)],
    }


def tiles(job, side):
    return math.ceil(job.width / side) * math.ceil(job.height / side)


def capacity_estimate(jobs, inputs, side):
    blocks = inodes = 0
    for job in jobs:
        pixels = job.width * job.height
        count = tiles(job, side)
        # Separate source, original, result and tile files round up independently.
        blocks += math.ceil(pixels * 3 / BLOCK_PAYLOAD)
        blocks += math.ceil(inputs[job.width, job.height][0].stat().st_size / BLOCK_PAYLOAD)
        blocks += math.ceil((pixels * 4 + 4096) / BLOCK_PAYLOAD)
        blocks += math.ceil(pixels * 3 / BLOCK_PAYLOAD) + count
        blocks += 4 + 2 * math.ceil(count * 4 / BLOCK_PAYLOAD)
        inodes += count + 7
    return blocks, inodes + 1


def latency_summary(values):
    values = sorted(values)
    return {
        "n": len(values),
        "median": statistics.median(values) if values else None,
        "p95": values[math.ceil(0.95 * len(values)) - 1] if len(values) >= 20 else None,
        "max": values[-1] if values else None,
    }


def summarize(jobs, queue, cutoff_ms):
    outcomes = {}
    for priority in ("normal", "high"):
        group = [job for job in jobs if job["priority"] == priority]
        waiting = [cutoff_ms - job["queued_ms"] for job in group
                   if job["queued_ms"] is not None and job["queued_ms"] <= cutoff_ms
                   and (job["dispatched_ms"] is None or job["dispatched_ms"] > cutoff_ms)]
        outcomes[priority] = {
            "planned": len(group),
            "admitted": sum(job["queued_ms"] is not None for job in group),
            "completed": sum(job["status"] == "done" for job in group),
            "unfinished_at_cutoff": sum(job["ready_ms"] is None or job["ready_ms"] > cutoff_ms
                                        for job in group),
            "undispatched_at_cutoff": len(waiting),
            "max_elapsed_without_first_dispatch_ms": max(waiting, default=None),
        }
        for key in ("first_dispatch_wait_ms", "first_launch_gap_ms", "completion_ms"):
            outcomes[priority][key] = latency_summary(job[key] for job in group if job[key] is not None)
    done = [job for job in jobs if job["status"] == "done"]
    start = min((job["queued_ms"] for job in jobs if job["queued_ms"] is not None), default=None)
    end = max((job["ready_ms"] for job in done), default=None)
    span = end - start if len(done) == len(jobs) and start is not None and end is not None else None
    return {
        "by_priority": outcomes, "batch_makespan_ms": span,
        "jobs_per_second": len(done) * 1000 / span if span else None,
        "megapixels_per_second": sum(job["pixels"] for job in done) / (span * 1000) if span else None,
        "peak_ready_tiles_upper_bound": max((point["peak_ready_tiles"] for point in queue), default=0),
        "ready_tiles_at_cutoff": next((point["ready_tiles"] for point in reversed(queue)
                                       if point["time_ms"] <= cutoff_ms), 0),
    }


def evidence(jobs, events_by_job, states, image_hashes, epoch_ms, cutoff_ms, side):
    rows, deltas, dispatch_order = [], [], []
    fifo_violations = 0
    for index, (job, records, state, png_hash) in enumerate(zip(jobs, events_by_job, states, image_hashes)):
        queued = min((e["time_ms"] - epoch_ms for e in records if e["state"] == "queued"), default=None)
        first_dispatch = min((e for e in records if e["state"] == "dispatched"),
                             key=lambda e: e["dispatch_sequence"], default=None)
        dispatched = first_dispatch["time_ms"] - epoch_ms if first_dispatch else None
        started = min((e["time_ms"] - epoch_ms for e in records if first_dispatch
                       and e["state"] == "started" and (e["tile"], e["attempt"])
                       == (first_dispatch["tile"], first_dispatch["attempt"])), default=None)
        commits = [e for e in records if e["state"] == "committed"]
        if state == "done":
            # Performance trials are fault-free. A duplicate/missing commit is a failed trial.
            expect = set(range(tiles(job, side)))
            if {e["tile"] for e in commits} != expect or len(commits) != len(expect) or not png_hash:
                state = "invalid"
        ready = max((e["time_ms"] - epoch_ms for e in commits), default=None) if state == "done" else None
        for e in records:
            t = e["time_ms"] - epoch_ms
            if e["state"] in ("queued", "requeued", "dispatched"):
                deltas.append((t, int(e["state"] == "dispatched")))
            if e["state"] == "dispatched":
                dispatch_order.append((e["dispatch_sequence"], index, e["tile"], e["attempt"], job.priority))
        rows.append({
            "job_index": index, "priority": job.priority, "width": job.width, "height": job.height,
            "pixels": job.width * job.height, "tiles": tiles(job, side), "planned_ms": job.offset_ms,
            "status": state, "queued_ms": queued, "dispatched_ms": dispatched,
            "started_ms": started, "ready_ms": ready,
            "first_dispatch_wait_ms": dispatched - queued if dispatched is not None and queued is not None else None,
            "first_launch_gap_ms": started - dispatched if started is not None and dispatched is not None else None,
            "completion_ms": ready - queued if ready is not None and queued is not None else None,
            "requeued_tiles": sum(e["state"] == "requeued" for e in records),
            "output_sha256": png_hash,
        })
    queue, pending = [], 0
    # Same-millisecond enqueues precede dispatches for the peak upper bound.
    for at, removes in sorted(deltas):
        pending += -1 if removes else 1
        if queue and queue[-1]["time_ms"] == at:
            queue[-1]["ready_tiles"] = pending
            queue[-1]["peak_ready_tiles"] = max(queue[-1]["peak_ready_tiles"], pending)
        else:
            queue.append(dict(time_ms=at, ready_tiles=pending, peak_ready_tiles=pending))
    # The TSV ready sequence and dispatch sequence are independent counters.
    # Verify per-job FIFO via dispatch order, not timestamp ties or start order.
    first_attempts = Counter()
    ordered = []
    for seq, index, tile, attempt, priority in sorted(dispatch_order):
        ordered.append(dict(sequence=seq, job_index=index, tile=tile, attempt=attempt, priority=priority))
        if attempt == 1:
            if first_attempts[index] != tile:
                fifo_violations += 1
            first_attempts[index] += 1
    return rows, queue, ordered, fifo_violations, summarize(rows, queue, cutoff_ms)


def make_inputs(out, cases):
    import cv2
    import numpy as np

    inputs = {}
    for w, h in sorted({(job.width, job.height) for jobs in cases.values() for job in jobs}):
        y, x = np.ogrid[:h, :w]
        bgr = np.stack(((13*x+7*y)%256, (x*x+19*y)%256, (x+3*y*y)%256), axis=-1).astype(np.uint8)
        path = out / f"input-{w}x{h}.png"
        if not cv2.imwrite(str(path), bgr):
            raise RuntimeError(f"cannot write benchmark input {path}")
        inputs[w, h] = path, 255 - bgr
    return inputs


def run_trial(args, directory, jobs, inputs, policy):
    import cv2
    import numpy as np
    from control import read_events
    from image_job import submit_image
    from image_store import fs, read
    from integration import start, shutdown

    submitted, starts = [], []
    report = {"policy": policy, "directory": directory.name}
    states = ["not_submitted"] * len(jobs)
    hashes = [None] * len(jobs)
    epoch = time.time_ns() // 1_000_000
    try:
        os.environ["IMAGE_LAB_SCHEDULER"] = policy
        start(directory, workers=args.workers, image_blocks=args.image_blocks)
        import af
        need_blocks, need_inodes = capacity_estimate(jobs, inputs, args.side)
        free = int(fs("free"))
        report["image_preflight"] = dict(free_blocks=free, estimated_blocks=need_blocks,
                                         estimated_inodes=need_inodes)
        if need_blocks > free or need_inodes > max(32, args.image_blocks // 4):
            raise RuntimeError("workload may exceed the test image; increase --image-blocks or reduce load")
        clock, epoch = time.monotonic(), time.time_ns() // 1_000_000

        def elapsed():
            return round((time.monotonic() - clock) * 1000)

        for index, job in enumerate(jobs):
            time.sleep(max(0, clock + job.offset_ms / 1000 - time.monotonic()))
            started = elapsed()
            submitted.append(submit_image(inputs[job.width, job.height][0], "invert",
                                          job.priority, args.side))
            starts.append((started, elapsed()))
            states[index] = "pending"
        pending = {native: index for index, (native, _) in enumerate(submitted)}
        deadline = time.monotonic() + args.timeout
        while pending and time.monotonic() < deadline:
            for entry in af.Cmd().getJobList(ids=list(pending)) or []:
                index = pending.get(entry["id"])
                if index is None:
                    continue
                state = entry.get("state", "").split()
                if "DON" in state or "ERR" in state:
                    states[index] = "done" if "DON" in state else "error"
                    del pending[entry["id"]]
            if pending:
                time.sleep(0.1)
        for index in pending.values():
            states[index] = "timeout"
        for index, (_, path) in enumerate(submitted):
            if states[index] != "done":
                continue
            job = jobs[index]
            encoded = read(path, "result.png")
            actual = cv2.imdecode(np.frombuffer(encoded, np.uint8), cv2.IMREAD_UNCHANGED)
            if actual is None or not np.array_equal(actual, inputs[job.width, job.height][1]):
                states[index] = "invalid"
            else:
                hashes[index] = hashlib.sha256(encoded).hexdigest()
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        report["error"] = str(exc)
    finally:
        shutdown()

    event_groups = [read_events(path.name)[1] for _, path in submitted]
    event_groups += [[] for _ in range(len(jobs) - len(submitted))]
    cutoff = jobs[-1].offset_ms + args.window_ms
    rows, queue, order, violations, summary = evidence(jobs, event_groups, states, hashes, epoch, cutoff, args.side)
    for row, (native, path), (started, returned) in zip(rows, submitted, starts):
        row.update(native_id=native, job_key=path.name, submit_started_ms=started, submit_returned_ms=returned)
    report.update(jobs=rows, ready_queue=queue, dispatch_order=order, per_job_fifo_violations=violations,
                  observation_cutoff_ms=cutoff, summary=summary)
    report["ok"] = "error" not in report and not violations and len(order) == sum(
        row["tiles"] for row in rows) and all(
        row["status"] == "done" and not row["requeued_tiles"] and all(
            row[key] is not None and row[key] >= 0 for key in (
                "first_dispatch_wait_ms", "first_launch_gap_ms", "completion_ms")) for row in rows)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", choices=("quick", "full"), default="quick")
    parser.add_argument("--case", action="append", choices=scenarios("quick"), help="repeat to select cases")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--side", type=int, default=64)
    parser.add_argument("--rounds", type=int, default=1)
    parser.add_argument("--image-blocks", type=int, default=16384)
    parser.add_argument("--timeout", type=int, default=300, help="seconds to drain after the final submission")
    parser.add_argument("--window-ms", type=int, default=5000, help="observation window after last planned arrival")
    args = parser.parse_args()
    if min(args.workers, args.rounds, args.timeout, args.window_ms) < 1 or not 1 <= args.side <= 1024:
        parser.error("workers, rounds, timeout and window must be positive; side must be 1..1024")
    if not 16 <= args.image_blocks <= 262144:
        parser.error("image blocks must be 16..262144")
    if sys.platform != "linux":
        parser.error("the workload benchmark needs native Linux Afanasy binaries")
    from integration import OUT
    OUT.mkdir(exist_ok=True)
    output = Path(tempfile.mkdtemp(prefix="workload-", dir=OUT))
    print(f"Benchmark evidence: {output}", flush=True)
    all_cases = scenarios(args.profile)
    names = args.case or (["size-small", "size-medium", "size-large", "burst-medium",
                           "burst-high", "mixed", "sustained"] if args.profile == "quick" else all_cases)
    cases = {name: all_cases[name] for name in names}
    inputs = make_inputs(output, cases)
    reports = []
    settings = dict(vars(args), demo_delay_ms=0, cache_blocks=os.getenv("IMAGE_LAB_CACHE_BLOCKS", "64"),
                    platform=platform.platform(), visible_cpu_count=len(os.sched_getaffinity(0)))
    for name, jobs in cases.items():
        for round_number in range(1, args.rounds + 1):
            policies = ("fifo", "priority") if round_number % 2 else ("priority", "fifo")
            for policy in policies:
                directory = output / f"{name}-{round_number}-{policy}"
                directory.mkdir()
                report = run_trial(args, directory, jobs, inputs, policy)
                report.update(case=name, round=round_number)
                reports.append(report)
                (output / "workload-results.json").write_text(
                    json.dumps(dict(settings=settings, trials=reports), indent=2) + "\n", encoding="utf-8")
                print(f"{name} round={round_number} policy={policy} {'PASS' if report['ok'] else 'FAIL'}"
                      f" {report.get('error', '')}", flush=True)
    rows = [dict(case=r["case"], round=r["round"], policy=r["policy"], **job)
            for r in reports for job in r["jobs"]]
    fields = list(dict.fromkeys(key for row in rows for key in row))
    with (output / "workload-jobs.csv").open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
    return 0 if all(report["ok"] for report in reports) else 1


if __name__ == "__main__":
    sys.exit(main())
