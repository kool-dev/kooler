# Helix and v0.24.0 on three voters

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
