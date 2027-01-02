# Helix and v0.24.0 on three voters

On `main`, Kooler uses `helixlog` at Helix commit `4a4e075`. The v0.12.0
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
