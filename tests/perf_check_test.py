"""Exercise the HA limits offline against recorded trials."""

import json
import unittest
from pathlib import Path

from perf_check import check

DATA = Path(__file__).resolve().parents[1] / "benchmarks"


def read(name):
    return [json.loads(line) for line in (DATA / name).read_text().splitlines()]


class PerformanceChecks(unittest.TestCase):
    def setUp(self):
        self.rows = read("perf-ha.jsonl")

    def test_recorded(self):
        check(self.rows)

    def test_historical_lock_regressions(self):
        for name, image, op in (
            ("stream-ha.jsonl", "kooler:ha-a9a173b", "put"),
            ("assembly-ha.jsonl", "kooler:ha-9894190", "complete"),
        ):
            old = [r for r in read(name) if r["image"] == image and r["op"] == op]
            for start in (0, 3):
                rows = [r.copy() for r in self.rows]
                for row in rows:
                    if row["op"] == op and row["mib"] == 128:
                        row["lock_held_ms"] = old[start + row["trial"]]["lock_held_ms"]
                with self.assertRaisesRegex(ValueError, f"{op}: 128 MiB median"):
                    check(rows)

    def test_thresholds(self):
        for op, ms, budget in (("put", 300, 257 * 1024**2), ("complete", 650, 65536)):
            rows = [r.copy() for r in self.rows]
            large = [r for r in rows if r["op"] == op and r["mib"] == 128]
            for row in rows:
                if row["op"] == op:
                    row["peak_anon_mib"] = 36 if row["mib"] == 16 else 48
            for row in large:
                row.update(lock_held_ms=ms, peer_bytes=budget)
            check(rows)
            large[0]["lock_held_ms"] += 1
            check(rows)
            large[1]["lock_held_ms"] += 1
            with self.assertRaisesRegex(ValueError, "median lock_held_ms"):
                check(rows)
            large[1]["lock_held_ms"] = ms
            large[0]["peer_bytes"] += 1
            with self.assertRaisesRegex(ValueError, "peer_bytes"):
                check(rows)
            large[0]["peer_bytes"] = budget
            large[0]["peak_anon_mib"] += 0.01
            with self.assertRaisesRegex(ValueError, "peak_anon_mib 48.01"):
                check(rows)
            large[0]["peak_anon_mib"] = 48
            for row in rows:
                if row["op"] == op and row["mib"] == 16:
                    row["peak_anon_mib"] = 35.99
            with self.assertRaisesRegex(ValueError, "growth"):
                check(rows)

    def test_invalid_input(self):
        for rows in (
            [],
            self.rows[:-1],
            self.rows + self.rows[:1],
            [*self.rows[:-1], dict(self.rows[-1], chunks=False)],
            [*self.rows[:-1], dict(self.rows[-1], peak_anon_mib=float("nan"))],
        ):
            with self.assertRaises(ValueError):
                check(rows)


if __name__ == "__main__":
    unittest.main()
