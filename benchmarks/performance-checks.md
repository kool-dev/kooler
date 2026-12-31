# HA performance checks (main, v0.14)

Run these checks from the repository root on a quiet Linux Docker host with
readable cgroup v2 counters and a prebuilt `kooler:local` image. Set
`KOOLER_BENCH_IMAGE` to select another local image. Both drivers resolve the
tag once and record the image ID.

```sh
uv run --with boto3==1.45.9 python tests/perf_check.py > /tmp/kooler-ha.jsonl
python tests/perf_check.py --check benchmarks/perf-ha.jsonl
python tests/perf_check_test.py
```

The first command exits nonzero on a failed benchmark or limit. The other
two run offline. To recheck a new capture, pass its path to `--check`.
`make perf-check` rebuilds the image and runs the live checks. CI runs
the recorded checks and an independent corruption test. Live timing
thresholds apply to this benchmark host.

## HA writes

The [recorded run](perf-ha.jsonl) used a fresh three-voter cluster for each
size, four workers per voter, chunk transfers and HA profiling. Each trial
sent a PUT and completed a separate multipart upload with 16 MiB parts.
The [driver](../tests/large_ha_bench.py) issued concurrent HEAD requests,
checked downloads with SHA-256 and waited for convergence. The clusters
converged at commits 15 and 36.

| Size | Operation | Median lock held (ms) | Max peer bytes | Peak anonymous MiB |
| --- | --- | ---: | ---: | ---: |
| 16 MiB | PUT | 156 | 33,587,200 | 34.46 |
| 16 MiB | Complete | 144 | 33,178 | 32.26 |
| 128 MiB | PUT | 216 | 268,468,224 | 34.62 |
| 128 MiB | Complete | 305 | 34,116 | 35.02 |

The checker requires three trials per cell. Limits are inclusive:

- **Lock time:** at 128 MiB, the median of check, apply and publish time
  summed per request must stay within 300 ms for PUT and 650 ms for
  completion. The [assembly trials](assembly-ha.jsonl) had medians of
  233.5 and 318 ms on `kooler:local`. The limits allow occasional stalls
  and reject both three-trial groups from before [streaming](stream-ha.jsonl)
  and before assembly moved outside the lock. The offline test substitutes
  those historical lock times into the recorded run. Disk contention can
  affect these host-specific limits.
- **Bytes:** each PUT must send two payloads in total to the followers,
  with up to 1 MiB extra for headers and retransmission. The largest extra
  transfer in the assembly trials was 163,840 bytes. Each completion gets
  64 KiB for recipes and file data, compared with 34,116 bytes observed at
  128 MiB. Counts exclude transport overhead and separate part uploads.
- **Memory:** each trial gets 48 MiB of anonymous memory across all voters.
  The highest sample in the assembly trials was 36.30 MiB. For each
  operation, the peak may rise by at most 12 MiB as the payload grows
  by 112 MiB. Measured increases were 0.16 MiB for PUT and 2.76 MiB for
  completion. These checks cover two sizes. Sampling about every 20 ms
  can miss short peaks and excludes the client and file cache.

## Parallel follower assembly

The [second capture](prefill-ha.jsonl) used the same commands. Both
followers prepared private copies in all six completions. Three-trial
medians on the shared Docker host:

| Size | Lock before → after | Completion before → after | Peer bytes before → after |
| --- | ---: | ---: | ---: |
| 16 MiB | 144 → 109 ms | 282 → 228 ms | 33,178 → 33,588 |
| 128 MiB | 305 → 285 ms | 1,017 → 1,143 ms | 34,116 → 35,464 |

The extra bytes are the early part lists. The 128 MiB completing client
waited longer in this run. These short runs don't isolate disk contention.
The [corruption test](../tests/prefill_test.py) held publication open,
altered one private copy and verified that only the intact copy was reused.

## Paginated listing

```sh
uv run --with boto3==1.45.9 python tests/listing_bench.py 2501
uv run --with boto3==1.45.9 python tests/listing_bench.py > /tmp/kooler-list.jsonl
```

The default run needs about 31 GB free in the working directory. It uses
the [recovery fixture](../tests/recovery_bench.py) to seed one million
zero-byte objects and waits for all three voters to apply commit 2.
Recovery timings go to stderr. After the recovery probes, one client walks
the leader's bucket with signed ListObjectsV2 calls, following continuation
tokens through 1,000 pages of 1,000 keys. It verifies every key in order,
size, page count and truncation flag. There are no concurrent writes.

Page latencies include SDK signing and response parsing. Percentiles use
nearest rank. Throughput includes validation and excludes seeding and
recovery. The JSON record includes CPU and memory across all voters;
total memory includes cache left by recovery. Listing times are descriptive.

Local smoke runs verified 2,501 keys in three pages and 10,000 keys in
ten pages. The latter took 0.634 s (15,761 keys/s), with a 62.8 ms median
page and a 28.58 MiB anonymous peak.

The [million-key run](listing-million.jsonl) on the v0.13 candidate verified
all 1,000 pages in 68.33 seconds (14,635 keys/s). Median page latency was
63.45 ms, p95 was 93.00 ms and the slowest page took 224.81 ms. Peak
anonymous memory across the three voters was 45.45 MiB.
