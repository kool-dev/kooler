# Helix and v0.24.0 on three voters

## Release qualification

Kooler on `main` pins [Helix v0.14.0](https://github.com/kool-dev/helix/tree/v0.14.0/log).
The `log/src` Git tree is identical in v0.13.0 and v0.14.0 (`06eba51`).
Kooler uses that package and its own journal. The SQLite record
optimizations in Helix v0.14.0 don't apply to these measurements.

The Linux release binaries at `7cdd7c3` (v0.13.0) and `ca96857` (v0.14.0)
had the same SHA-256:
`ff01150cec116ba3c36ac0eac515cd2356807c36073e62d13404f68ad16a2cee`.
The images differ because the console branding changed. The [30-minute
workloads](https://github.com/kool-dev/kooler/actions/runs/53344125581)
at `7cdd7c3` verified all 2,996 standalone and 2,917 HA versions after
restart. HA recovered in 2.657 seconds. Four clients paused 500 ms
between operations. The [v0.14.0 integration run](https://github.com/kool-dev/kooler/actions/runs/53346987204)
also passed the HA, recovery, Kubernetes and power tests.

The first v0.13.0 build showed a regression. In [six plaintext pairs](helix-013-plain.jsonl)
the median throughput of both 16 MiB operations fell 18.5%. The
[encrypted pairs](helix-013-encrypted.jsonl) showed a smaller drop on
GETs and a gain on 16 MiB PUTs. Rebuilding `af8814a` produced the same
binary as the saved v0.24.0 baseline. In [eight repeat pairs](helix-013-repeat.jsonl)
16 MiB PUT p95 rose from 703 to 827 ms and was worse in all eight.

Kooler `7cdd7c3` combined the frame length and body in one TLS write
and overlapped follower read-back verification with file sync for
whole files of at least 1 MiB. The receiver still joins both operations
before sealing an entry. The fault test forced both followers' syncs to
fail and checked for a 503 and unchanged commit positions.

Eight alternating pairs used 48 requests per operation, four workers,
four clients and fresh Docker volumes. Values are medians across trials,
v0.24.0 first. The [plaintext run](helix-013-overlap.jsonl) records the
parent commit because it ran before committing the change. Its candidate
image ID matches the [encrypted run](helix-013-final-encrypted.jsonl).

| Object and operation | Plain MiB/s | Plain p95 ms | Encrypted MiB/s | Encrypted p95 ms |
| --- | ---: | ---: | ---: | ---: |
| 1 MiB PUT | 6.34 → 8.30 | 900 → 723 | 7.09 → 7.49 | 858 → 865 |
| 1 MiB GET | 85.82 → 81.05 | 67 → 63 | 90.56 → 88.81 | 62 → 54 |
| 16 MiB PUT | 91.00 → 102.24 | 856 → 777 | 94.43 → 105.23 | 815 → 719 |
| 16 MiB GET | 640.66 → 615.74 | 130 → 132 | 647.27 → 655.27 | 129 → 126 |

The 16 MiB PUT p95 improved in five plaintext and seven encrypted
pairs. Peak anonymous memory for those PUTs went from 38.95 to 39.25
MiB plaintext and 39.75 to 40.10 MiB encrypted across all three voters.
The smaller PUT won only three pairs in each mode despite higher
median throughput. In [ten longer plaintext pairs](helix-013-small.jsonl)
with 96 requests per operation, 1 MiB PUTs won six pairs and median
throughput rose from 10.01 to 11.72 MiB/s. In [ten encrypted pairs](helix-013-small-encrypted.jsonl)
PUT throughput was close (10.12 → 10.09 MiB/s), but GET throughput
fell from 100.35 to 83.38 MiB/s and GET p95 rose from 48 to 59 ms.
The candidate lost eight of those ten GET pairs. Host load varied throughout.

The [v0.14.0 repeat](helix-014-small-encrypted.jsonl) used the same
96-request workload. GETs measured 94.03 → 93.63 MiB/s with p95
54.10 → 53.64 ms. PUTs measured 6.95 → 7.11 MiB/s. A separate
[read-only run](helix-014-read.jsonl) used 12 encrypted 1 MiB keys,
24 warm-up reads and 768 timed reads per trial. Four clients read
through all three gateways and checked every SHA-256. Across eight
alternating pairs, GETs measured 83.55 → 86.87 MiB/s with p95
58.67 → 59.02 ms. Peak anonymous memory rose from 33.70 to 34.74 MiB.
The size of the earlier read slowdown didn't repeat.

The [initial](helix-013-catchup.jsonl) and [final](helix-013-final-catchup.jsonl)
catch-up trials each replayed 24 committed entries per returning voter.
State syncs fell from 48 to 24 in every pair. In the final six pairs,
median time from Docker start to commit fell from 2.147 to 1.774 seconds.

```sh
uv run --with boto3==1.45.9 python tests/benchmark.py --mode ha --compare kooler:rebuilt-024 --requests 48 --trials 8
uv run --with boto3==1.45.9 python tests/benchmark.py --mode ha --compare kooler:rebuilt-024 --requests 48 --trials 8 --encrypted
uv run --with boto3==1.45.9 python tests/benchmark.py --mode ha --compare kooler:rebuilt-024 --requests 96 --trials 10 --sizes 1 --encrypted
uv run --with boto3==1.45.9 python tests/catchup_bench.py --images kooler:rebuilt-024 kooler:local --trials 6
```

## Early integration

The first Kooler integration used `helixlog` at commit `4a4e075`. The v0.12.0
tag predates this package. Both images run the same file journal, catalog
and mutual TLS transport. Helix decides when a prefix has a majority.
Kooler still syncs each object before its voter acknowledges the entry.

## Docker volumes

The [four paired trials](helix-ha.jsonl) show no consistent speedup.
Each row gives the median of four trial results, with v0.24.0 first.

| Operation | MiB/s | p95 ms | Peak anonymous MiB across three voters |
| --- | ---: | ---: | ---: |
| 1 MiB PUT | 5.12 → 4.80 | 912 → 990 | 33.17 → 32.60 |
| 1 MiB GET | 68.62 → 59.83 | 80 → 89 | 34.53 → 35.24 |
| 16 MiB PUT | 82.35 → 70.79 | 947 → 1,105 | 36.34 → 37.12 |
| 16 MiB GET | 538.89 → 563.85 | 162 → 140 | 36.56 → 36.05 |

Both PUT sizes were slower in three of four pairs. The baseline alone
ranged from 4.43 to 10.10 MiB/s on 1 MiB PUTs. Each trial had only 16
timed requests per row, so its p95 is the slowest request. The tests ran
on a shared host. Local test compilation overlapped part of the run.
The Helix image grew by 9,070 bytes to 31,371,295 bytes.

Each trial used new volumes, four workers, four clients and one warm-up
PUT and GET per size. The order alternated. The client verified SHA-256,
object metadata and encryption status on each download. The test required
all voters to converge without a leader change.

```sh
uv run --with boto3==1.45.9 python tests/benchmark.py --mode ha --compare kooler:pre-helix --requests 16 --trials 4
```

## Repeat and controls

Four more pairs ran without local compilation. Each cell gives median
throughput in MiB/s, v0.24.0 first. The repeat and tmpfs runs used 32
requests per operation. The encrypted run used 16 and enabled profiling
on both images.

| Operation | [Docker repeat](helix-repeat.jsonl) | [Encrypted Docker](helix-encrypted.jsonl) | [Volatile tmpfs](helix-tmpfs.jsonl) |
| --- | ---: | ---: | ---: |
| 1 MiB PUT | 12.09 → 10.77 | 8.84 → 9.05 | 33.87 → 39.84 |
| 1 MiB GET | 94.62 → 95.79 | 68.41 → 80.56 | 78.12 → 97.71 |
| 16 MiB PUT | 108.75 → 106.85 | 91.15 → 90.22 | 202.58 → 203.62 |
| 16 MiB GET | 755.74 → 699.14 | 688.41 → 521.24 | 583.94 → 768.03 |

Helix won three of four repeat pairs at each PUT size, yet its median
throughput was lower. For 1 MiB PUTs the third pair dropped from 13.50
to 9.47 MiB/s and median trial p95 rose from 378 to 486 ms across all
four pairs. Encrypted 16 MiB GETs lost 24% and p95 rose from 133 to
161 ms. The direction changed between runs, so the data cannot isolate
an overhead in Helix. `--tmpfs` puts all voter data in volatile memory.
It removes persistent disk latency and provides no crash durability.

The encrypted profiles put the median of trial mean peer RPC times at
63.04 → 65.53 ms and replication plus commit at 73.59 → 76.30 ms.
Those intervals overlap. The transport still waits for both parallel
RPCs. Measure the time from the first durable majority to the second
reply before changing that behavior. Any optimization must retain
higher-term fencing and protect files in use during compaction.

```sh
uv run --with boto3==1.45.9 python tests/benchmark.py --mode ha --compare kooler:pre-helix --requests 32 --trials 4
uv run --with boto3==1.45.9 python tests/benchmark.py --mode ha --compare kooler:pre-helix --requests 16 --trials 4 --encrypted --profile
uv run --with boto3==1.45.9 python tests/benchmark.py --mode ha --compare kooler:pre-helix --requests 32 --trials 4 --tmpfs
```

## Recovery and compatibility

Two [encrypted mixed pairs](helix-mixed.jsonl) ran for 30 seconds per
image. They averaged 20.74 → 21.64 operations/s and 64.20 → 64.60 MiB
peak anonymous memory. Each image won one pair. All 319 baseline and
327 Helix versions passed verification after killing and restarting all
three voters. Recovery took 3.328 and 3.132 seconds on v0.24.0, versus
8.030 and 3.017 seconds on Helix. The cause of the longer restart is
unknown. Both binaries report 0.24.0; use `image_id` to distinguish them.

Run seed 241 with `kooler:pre-helix` first, then seed 242 in reverse order:

```sh
uv run --with boto3==1.45.9 python tests/soak.py --ha --image kooler:pre-helix --seconds 30 --clients 4 --pause-ms 0 --keys 8 --seed 241
```

The [rolling test](../tests/durability.py) upgraded one voter at a time,
rolled back and upgraded again. It verified 116 encrypted versions across
four crash cycles. All five [leader fault tests](../tests/leader_fault_test.py)
passed, including the case where both followers sync late. These tests
exercise process failure on one machine. They cannot establish durability
under controller power loss.

## Where the time went

The [paired RPC profile](helix-pairs.jsonl) used the instrumentation in
`1992906` before commit, so the file records its parent `2a15421`. For
156 paired appends, the three trial means for time to the first matching
reply were 72.18, 59.85 and 49.24 ms. Waiting for both results and joining
the worker added 7.22, 2.11 and 2.56 ms respectively. A late higher term
can still invalidate the first match. Keep the join until a different
design can safely handle demotion and protect in-flight files.

Eight complete restarts per image used encrypted versions on persistent
volumes. Each run began with 130 versions, added one per subsequent
restart and verified every version through a follower each time. Times
start just before `docker start` and include readiness polling.

| Median seconds | [v0.24.0](helix-restart-baseline.jsonl) | [Helix](helix-restart.jsonl) |
| --- | ---: | ---: |
| Docker start returned | 0.55 | 0.57 |
| All gateways ready | 2.86 | 3.17 |
| All catalogs current | 3.15 | 3.33 |

The slowest Helix run took 3.965 seconds. Its first campaign began at
3.183 seconds, the election finished at 3.293 and the leader started
its S3 backend at 3.678. The earlier 8.03-second restart didn't recur.
These measurements use the original `4a4e075` pin.

```sh
uv run --with boto3==1.45.9 python tests/benchmark.py --mode ha --requests 24 --trials 3 --profile
uv run --with boto3==1.45.9 python tests/restart_bench.py --image kooler:pre-helix
uv run --with boto3==1.45.9 python tests/restart_bench.py
```

In a separate temporary build, the [Helix review branch](https://github.com/kool-dev/helix/commit/2247ab88740dfc267225d44e52a92fea9c0eea3b)
passed all 127 Kooler tests and verified 132 encrypted versions across
an upgrade, rollback, second upgrade and four crashes. The branch combines
the follower's last position and proven commit in one state save after
installing an entry.

## Helix review branch versus the original pin

The [catch-up test](../tests/catchup_bench.py) killed one follower,
committed 24 objects of 65,537 bytes each, then restarted that follower.
All [four alternating pairs](helix-catchup.jsonl) showed 48 state file
syncs on `4a4e075` and 24 on `2247ab8`. Median time from `docker start`
through the follower's durable commit fell from 2.854 to 2.136 seconds
(25%). Docker startup accounted for about 0.29 seconds on both images.
The test required the same leader and term, convergence of all catalogs
and successful reads through the returning gateway.

With [both followers current](helix-review.jsonl), each run recorded 410
state syncs per cluster on both builds. Median 1 MiB PUT throughput rose
from 4.98 to 6.77 MiB/s. The 16 MiB PUT fell from 105.34 to 103.44 MiB/s.
GETs fell from 98.11 to 94.45 and 749.18 to 708.78 MiB/s respectively.
The combined save targets catch-up. These shared-host results give no
clear evidence of a general throughput gain.

Here `kooler:local` uses `4a4e075` and `kooler:helix-review` is the
temporary build with `2247ab8`. Both use the same Kooler source.

```sh
uv run --with boto3==1.45.9 python tests/catchup_bench.py --images kooler:local kooler:helix-review
uv run --with boto3==1.45.9 python tests/benchmark.py --mode ha --compare kooler:helix-review --requests 32 --trials 4 --profile
```
