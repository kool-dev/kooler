"""Run the HA write benchmarks or check saved JSONL from a previous run."""

import argparse
import json
import math
import os
import subprocess
import sys
from pathlib import Path
from statistics import median

MIB = 1024**2
SIZES = (16, 128)
LOCK_MS = {"put": 300, "complete": 650}


def check(rows):
    expected = {
        (size, op, trial) for size in SIZES for op in LOCK_MS for trial in range(3)
    }
    if len({row["image"] for row in rows}) != 1:
        raise ValueError("Expected one image")
    failures = []
    for row in rows:
        size, op = row["mib"], row["op"]
        key = size, op, row["trial"]
        if key not in expected or row["chunks"] is not True:
            raise ValueError(f"Unexpected or duplicate chunk-mode trial: {key}")
        expected.remove(key)
        for field in ("lock_held_ms", "peak_anon_mib", "peer_bytes"):
            value = row[field]
            if (
                type(value) not in (int, float)
                or not math.isfinite(value)
                or value <= 0
            ):
                raise ValueError(f"{key}: invalid {field}: {value}")
        if op == "put" and row["peer_bytes"] < 2 * size * MIB:
            raise ValueError(f"{key}: incomplete PUT byte accounting")
        limit = 2 * size * MIB + MIB if op == "put" else 64 * 1024
        if row["peer_bytes"] > limit:
            failures.append(f"{key}: peer_bytes {row['peer_bytes']} > {limit}")
        if row["peak_anon_mib"] > 48:
            failures.append(f"{key}: peak_anon_mib {row['peak_anon_mib']} > 48")
    if expected:
        raise ValueError(f"Missing trials: {sorted(expected)}")
    for op, limit in LOCK_MS.items():
        peaks = {
            size: max(
                r["peak_anon_mib"] for r in rows if r["op"] == op and r["mib"] == size
            )
            for size in SIZES
        }
        growth = peaks[128] - peaks[16]
        if growth > 12:
            failures.append(f"{op}: peak_anon_mib growth {growth:.2f} > 12")
        held = median(
            r["lock_held_ms"] for r in rows if r["op"] == op and r["mib"] == 128
        )
        if held > limit:
            failures.append(f"{op}: 128 MiB median lock_held_ms {held} > {limit}")
    if failures:
        raise ValueError("\n".join(failures))


def run():
    from benchmark import docker

    tag = os.environ.get("KOOLER_BENCH_IMAGE", "kooler:local")
    image = docker("image", "inspect", "--format", "{{.Id}}", tag)
    script = Path(__file__).with_name("large_ha_bench.py")
    for size in SIZES:
        output = subprocess.check_output(
            [sys.executable, script, str(size), "3"],
            env=dict(os.environ, KOOLER_HA_CHUNKS="1", KOOLER_BENCH_IMAGE=image),
            text=True,
        )
        for line in output.splitlines():
            if line.startswith("Converged HA commit "):
                print(line, file=sys.stderr)
            else:
                row = json.loads(line)
                print(line, flush=True)
                yield row


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", type=Path, help="check saved JSONL without Docker")
    args = parser.parse_args()
    try:
        check(
            [json.loads(line) for line in args.check.read_text().splitlines()]
            if args.check
            else list(run())
        )
    except (ValueError, KeyError) as error:
        sys.exit(f"HA regression check failed: {error}")
    print("HA regression check passed", file=sys.stderr)
