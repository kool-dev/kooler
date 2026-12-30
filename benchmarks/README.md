# Streaming benchmarks

## Prometheus scrapes on main

Run `uv run --with boto3 python tests/scrape_bench.py` on Linux after
`make build`. To compare two builds, append both executable paths.
The [driver](../tests/scrape_bench.py) creates one one-byte object per
bucket through S3. It starts a fresh four-worker standalone server per
trial, warms up with ten overwrites, then measures at least 300 serial
overwrites of the same key. A second client scrapes continuously in the
two monitoring modes. Each scrape checks the totals and bucket series count.

[Results](scrapes.jsonl) show three rounds with alternating binary order.
Each row below gives the median of three trial p95s and the median peak
sum of server and child `RssAnon` sampled about every 5 ms. Shared pages
can count more than once. `kooler-31114e5` is the previous build.

| Buckets | Build and mode | Scrape p95 ms | PUT p95 ms | Peak KiB |
| ---: | --- | ---: | ---: | ---: |
| 100 | main, no scrapes | — | 1.678 | 27,004 |
| 100 | main, totals | 2.621 | 2.116 | 28,348 |
| 100 | main, bucket labels | 2.264 | 1.882 | 28,392 |
| 5,000 | main, no scrapes | — | 1.937 | 27,236 |
| 5,000 | 31114e5, totals | 4.855 | 2.600 | 33,760 |
| 5,000 | main, totals | 3.904 | 2.748 | 29,040 |
| 5,000 | main, bucket labels | 19.239 | 2.396 | 31,964 |

At 5,000 buckets, aggregating totals in SQLite saved 4,720 KiB and
reduced scrape p95 by 0.951 ms. PUT p95 increased by 0.148 ms.
Continuous scrapes stress the server more than periodic polling. These
local results cover standalone storage gauges only. HA quorum checks
and per-prefix traffic rules add work.

## Streaming workload

Run from the repository root on Linux with local Docker, readable cgroup v2
counters, OpenSSL, uv and the [build dependencies](https://kool-dev.github.io/kooler/development/).
Allow at least 4 GiB free for the default workload. The benchmark uses
temporary volumes and loopback ports. It never connects to an existing store.

```sh
make benchmark BENCH_ARGS="--output /tmp/kooler-run.jsonl"
```

Choose a new output path each time. For a quick check of the HA setup:

```sh
make benchmark BENCH_ARGS="--mode ha --trials 1 --requests 8 --sizes 1"
```

`--workers` sets server workers and `--concurrency` sets client threads.
`--sizes` accepts space-separated whole MiB sizes. Each trial starts with
fresh stores. The [driver](../tests/benchmark.py) stops on request failure,
incorrect content or metadata, an observed leader change between the start
and end, or failure of the voters to converge. Only use results from a
successful run. `make` also prints build messages; `--output` saves just
the settings and measurements.

## Encrypted storage on main

Add `--encrypted` to mount a disposable 32-byte key on every server.
The driver checks the AES256 header, SHA-256 digest and metadata on GET.
HA uses mutual TLS between voters in both runs.

```sh
make benchmark BENCH_ARGS="--encrypted --requests 12 --trials 3 --concurrency 4 --workers 4"
```

These are medians of three local Docker trials with 16 MiB objects,
four workers per pool and four client threads. Memory is the median
peak anonymous memory during PUT, summed across all voters for HA.

| Mode | Storage | PUT MiB/s | GET MiB/s | PUT p95 ms | Peak MiB |
| --- | --- | ---: | ---: | ---: | ---: |
| Standalone | Plain | 517.26 | 2606.25 | 139.82 | 6.11 |
| Standalone | AES256 | 535.81 | 2456.02 | 139.86 | 7.18 |
| Three voters | Plain | 125.09 | 1186.94 | 692.29 | 35.06 |
| Three voters | AES256 | 145.86 | 1288.81 | 600.32 | 36.95 |

Each trial used 12 requests per operation and size. The runs were
sequential and short. The higher encrypted PUT rates in these samples
do not establish that encryption improves throughput.

For a separate 1 MiB standalone comparison, six rounds alternated
`43d950c` and the Blood configuration and hard-link changes. Each trial
used 100 requests per operation. Median PUT fell from 135.93 to 122.56
MiB/s and GET from 482.36 to 472.21 MiB/s. Median PUT p95 rose from
59.32 to 68.90 ms. Peak anonymous memory stayed near 6.1 MiB.

## Standalone catalog writers on main

The earlier 9.8% PUT drop varied between runs. In three instrumented
rounds of 200 requests per operation, `43d950c` reached 107.97 MiB/s
and `9ff8ab3` reached 127.59 MiB/s. The new cluster check in `changed`
averaged 3 microseconds. On `9ff8ab3` the two catalog transactions
averaged 16.83 ms combined. Workers waiting for the SQLite WAL writer
retry with increasing sleeps, from 0.5 to 10 ms.

On `main`, the kernel wakes a waiting standalone worker when the
previous catalog writer closes its lock descriptor. Both transactions
still use `synchronous=FULL`. In a second instrumented comparison with
`9ff8ab3`, reservation p95 fell from 48.73 to 20.02 ms and index update
p95 from 48.10 to 23.75 ms. These timings include lock waits. Temporary
monotonic timers in the profiling builds measured each stage separately.

The throughput runs below used uninstrumented release images on one
Docker host. Each round started fresh stores with four workers, four
client threads and 1 MiB objects. The driver verified the payload and
metadata after every PUT workload. Values are medians of six trials
per build. Peak memory is anonymous memory during PUT.

| Requests per operation | Build | PUT MiB/s | PUT p50 ms | PUT p95 ms | Peak MiB |
| ---: | --- | ---: | ---: | ---: | ---: |
| 100 | `43d950c` | 105.33 | 28.42 | 82.91 | 6.09 |
| 100 | `9ff8ab3` | 91.17 | 35.21 | 97.64 | 6.08 |
| 100 | `main` | 134.70 | 28.19 | 34.97 | 6.08 |
| 200 | `43d950c` | 132.14 | 23.00 | 73.85 | 6.37 |
| 200 | `main` | 146.64 | 26.07 | 35.81 | 6.34 |

The [100-request comparison](catalog-writers.jsonl) used each of the
six possible build orders once. In the [longer alternating run](catalog-paired.jsonl),
throughput rose 11.0% and p95 fell 51.5% against `43d950c`, while p50
rose 3.07 ms. The original difference between the two older commits
cannot be attributed to a specific source change from these runs.
The JSON headers record the checkout's base commit. `kooler:local`
identifies the build with the writer lock by image digest.

To repeat with existing local baseline images, run:

```sh
make benchmark BENCH_ARGS="--mode single --sizes 1 --workers 4 --concurrency 4 --requests 100 --trials 6 --compare kooler:baseline-43d950c kooler:before-9ff8ab3"
make benchmark BENCH_ARGS="--mode single --sizes 1 --workers 4 --concurrency 4 --requests 200 --trials 6 --compare kooler:baseline-43d950c"
```

The [encrypted HA comparison](catalog-encrypted-ha.jsonl) ran two rounds
against `9ff8ab3` with 12 requests each at 1 and 16 MiB. All four
clusters converged at commit 28. HA skips the standalone lock.

## HA worker memory

On `main`, each HA worker pool loads its peer TLS configuration once
before forking and asks Linux to disable transparent huge pages for
that pool. Six rounds on one Docker host rotated the order of three
builds. Each trial used four workers per pool, four client threads and
20 requests per operation at 1 MiB and 16 MiB. All 18 clusters converged
at commit 44. Each result below is the median of six trials at 16 MiB.

| Build | PUT peak anonymous MiB | PUT p95 ms | PUT MiB/s | GET MiB/s |
| --- | ---: | ---: | ---: | ---: |
| C gateway (`06397ea`) | 52.66 | 504.76 | 141.15 | 1,270.38 |
| Blood gateway (`21005b4`) | 70.32 | 483.73 | 144.72 | 1,270.34 |
| Blood gateway with shared TLS configuration and smaller pages (`9f7e13e`) | 49.98 | 546.53 | 133.25 | 1,204.55 |

Peak anonymous memory includes all three voters. The host's transparent
huge page policy was `always`. During PUTs, median peak `anon_thp` across
the cluster fell from 30 MiB on `21005b4` to 14 MiB on `9f7e13e`. This is
part of the anonymous memory total. Savings will vary with kernel policy
and page availability. The new build used less memory and uploaded more
slowly than `21005b4` in every round.

The [follow-up upload trials](ha-writes.md#large-uploads-and-follower-replay)
compare both Blood builds with the staging and follower replay changes
on `main`.

## Socket I/O on main

We alternated the new build (`local`) and `4e0617c` over six rounds with
four workers per pool, four concurrent clients and 20 requests per size
and operation. All 12 clusters converged at commit 44. The [raw results](socket-io-interleaved.jsonl)
include 1 MiB and 16 MiB transfers. These are medians for 16 MiB objects:

| Build | PUT peak anonymous MiB | PUT peak total MiB | PUT p95 ms | PUT MiB/s | GET MiB/s |
| --- | ---: | ---: | ---: | ---: | ---: |
| `4e0617c` | 49.54 | 1,124.90 | 492.89 | 161.19 | 1,330.43 |
| `main` | 49.50 | 1,124.71 | 486.55 | 152.73 | 1,273.38 |

Memory use changed little. The new build had lower PUT throughput in
four of six rounds. These local Docker runs share one disk.

In a separate standalone test, both builds replicated and repaired a
64 MiB + 17 byte encrypted object over HTTPS three times. Both copies
matched the original bytes each time. Median peak RSS for the sender
went from 20,700 to 20,788 KiB and for repair from 20,868 to 20,736 KiB.

## HA recovery with one million keys

On `main`, run the [recovery benchmark](../tests/recovery_bench.py) on a
disposable Linux host. Allow at least 30 GiB free in the checkout and
room for several million directory entries. Cleanup can take minutes.

```sh
make image
uv run --with boto3 python tests/recovery_bench.py
```

Each Docker run on Btrfs used three voters with two workers each. The
synthetic checkpoint contained a million distinct zero-byte objects in
one bucket. The voters shared immutable fixture inodes on one host.
Each had its own Raft state, working tree and SQLite database.

| Catalog | Phase | Time to readiness | Peak anonymous memory | Peak total memory |
| --- | --- | ---: | ---: | ---: |
| C, `542ce9f` | Cold recovery | 322.54 s | 455.2 MiB | 3272.7 MiB |
| Blood, `96bc4af` | Cold recovery | 383.09 s | 514.0 MiB | 4975.1 MiB |
| Blood, batched | Cold recovery | 305.37 s | 514.6 MiB | 5364.2 MiB |
| C, `542ce9f` | Leader paused | 3.15 s | 7.0 MiB | 467.1 MiB |
| Blood, `96bc4af` | Leader paused | 4.67 s | 6.9 MiB | 2039.9 MiB |
| Blood, batched | Leader paused | 5.06 s | 6.7 MiB | 707.8 MiB |
| C, `542ce9f` | Restart after SIGKILL | 3.30 s | 14.2 MiB | 20.7 MiB |
| Blood, `96bc4af` | Restart after SIGKILL | 2.50 s | 17.6 MiB | 23.8 MiB |
| Blood, batched | Restart after SIGKILL | 2.49 s | 13.7 MiB | 19.1 MiB |

The cold timer starts after container setup, so it excludes some startup
work. The driver sampled aggregate cgroup memory roughly every 100 ms
across three voters, or two while the leader was paused. Total memory
includes kernel charges and file cache. Each result comes from one run.
Election timing varies between runs.

On `main`, batching cut cold recovery by 77.72 seconds compared with
the first Blood run. Peak anonymous memory remained 59.4 MiB above the
C baseline. During failover, the new leader committed its election entry
at 4.74 seconds and reached readiness 0.32 seconds later.

The batched run used image `sha256:ad94dfd10f35f46d7737528013e7649e488390ee6d133b388c578364dfd9118e`.
The largest SQLite WAL sampled on any voter during reconstruction was
8.09 MiB. Sampling can miss short peaks. Larger metadata and a different
key order can change how many pages each transaction writes.

Before pausing the leader, the driver created, overwrote and deleted keys,
then checked both followers for exactly one million rows and six bytes of
usage. The new leader served the updated data without a full rebuild.

Next the driver killed one follower, overwrote a key and killed the
remaining pair. The restart timer started before `docker start`. All
three reused their catalogs, starting at commits 6, 7 and 7. After the
election, each catalog held one million rows totaling 17 bytes at commit
8. The driver checked signed HEAD, LIST and GET requests, including the
last acknowledged overwrite. These tests don't measure a million
uploads, full listing throughput, power loss or independent disk latency.

For a smaller test that also kills a follower between file installation
and SQLite update and interrupts a leader with a pending write, run:

```sh
uv run --with boto3 python tests/recovery_bench.py 1000 --interrupt
```

## First baseline

See the [HA write profile](ha-writes.md) and the
[concurrent follower comparison](ha-writes.md#concurrent-follower-replication)
for follow-up experiments.

Server [4abbadd](https://github.com/kool-dev/kooler/commit/4abbadd), Blood
release build, local Docker image **32.2 MiB** (`docker image inspect` size).
[Raw measurements](baseline.jsonl) include the image ID and all three trials.

| Deployment | Idle anonymous MiB | Idle total MiB | Idle CPU cores | Peak anonymous MiB | Peak total MiB | Peak CPU cores |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Standalone | 2.51 | 4.07 | 0.0012 | 5.07 | 724.0 | 3.98 |
| Three voters combined | 19.50 | 26.29 | 0.0346 | 38.29 | 2,162.5 | 4.16 |

Idle values are medians of three 3-second averages after readiness and
before bucket creation. Peaks are the highest samples across all trials.

| Deployment | Request | MiB/s | p50 ms | p95 ms | Mean CPU cores | Peak anonymous MiB |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| Standalone | 1 MiB PUT | 127.0 | 25.5 | 57.0 | 0.61 | 4.87 |
| Standalone | 1 MiB GET | 308.9 | 5.5 | 8.8 | 0.10 | 4.87 |
| Standalone | 16 MiB PUT | 490.1 | 126.6 | 156.2 | 1.55 | 4.87 |
| Standalone | 16 MiB GET | 2,545.8 | 24.2 | 29.0 | 0.24 | 4.87 |
| Three voters | 1 MiB PUT | 7.9 | 494.3 | 625.5 | 0.34 | 37.00 |
| Three voters | 1 MiB GET | 90.0 | 41.7 | 48.6 | 1.28 | 37.57 |
| Three voters | 16 MiB PUT | 104.6 | 576.2 | 699.6 | 0.81 | 38.18 |
| Three voters | 16 MiB GET | 1,027.4 | 59.7 | 70.0 | 1.83 | 38.20 |

Each cell in the request table is the median of that metric across trials.
Small HA writes had the largest latency penalty. The next measurement
should separate time waiting for the write lock, peer transfers and durable
flushes. Short phases can vary substantially: standalone 1 MiB GETs ranged
from 306 to 668 MiB/s.

## What the numbers cover

- One VM with 8 vCPUs (AMD EPYC 9645), 15.6 GiB RAM, Linux 7.2.15,
  Docker 29.9.2 and Btrfs on a virtual disk. The client and all containers
  shared that host. Each voter had its own Docker volume on the same disk.
  These results exclude Kubernetes networking and cross-host storage delays.
- Four client threads, four workers per server or gateway, SigV4 over
  loopback HTTP, peer mTLS in HA, no encryption at rest. The client rotates
  requests across the three gateways and reads each key via a different
  gateway. All three trials ended with all voters at commit 84.
- One warm-up PUT and GET per size, then 40 PUTs followed by 40 GETs.
  Each PUT streams from a file. GETs read 256 KiB chunks and check SHA-256
  and per-key metadata. The client disables SDK retries. Latency includes
  signing, transfer and download verification. Percentiles use nearest rank.
  Throughput counts application bytes once, divided by phase wall time.
  Reads immediately follow writes and can hit the page cache.
- The driver samples server cgroups about every 20 ms, excluding the
  load generator. A core is one CPU-second per wall second from `cpu.stat`.
  Peak CPU uses intervals of at least 18 ms, falling back to the phase
  average for very short requests. Samples can miss brief spikes.
- `memory.stat` anonymous bytes help track process allocations. Total
  `memory.current` also includes file cache and kernel charges. The workload
  leaves earlier objects in place. **Do not size a pod from anonymous memory
  alone.** These short runs do not establish sustained capacity, performance
  under memory pressure or a memory bound for larger objects.
