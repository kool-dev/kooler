# Streaming benchmarks

## Mixed standalone traffic

On the v0.24 candidate, four boto3 clients each seeded 16 keys, then
overwrote or read those keys 128 times. Payloads were 4 KiB, 64 KiB or
1 MiB. Each trial verified 372 downloads byte for byte. Throughput includes
64 initial uploads, 140 overwrites and 372 reads. Latency excludes the
initial uploads. These are medians of three trials in rotating order.

| Server | Operations/s | PUT p95 ms | GET p95 ms | Peak anonymous MiB |
| --- | ---: | ---: | ---: | ---: |
| Kooler | 164.06 | 71.34 | 25.25 | 11.93 |
| RustFS 1.0.1 | 145.49 | 133.11 | 19.59 | 95.72 |
| SeaweedFS 3.96 | 158.81 | 79.23 | 30.90 | 156.46 |

Other tests ran on the same Docker host. The short trials measure this
workload only. See [the raw samples](mixed-024.jsonl) for variability.
With the images below installed, run
`uv run --with boto3==1.45.9 python tests/compare_stores.py --mixed`.

## Standalone 1 MiB reads

The network path made a bigger difference than the code changes on `main`.
With four boto3 threads, Kooler read 690 MiB/s over Docker's bridge and
492 MiB/s through a port published on loopback. Both other servers were
faster through the published port. Kooler led on the bridge, including
on the previous build. The test isolates the path difference but doesn't
identify which network component caused it.

| Client and path | Kooler `21fa42a` | Kooler `main` | RustFS 1.0.1 | SeaweedFS 3.96 |
| --- | ---: | ---: | ---: | ---: |
| boto3, published, MiB/s | 478 | 492 | 604 | 571 |
| boto3, bridge, MiB/s | 699 | 690 | 612 | 542 |
| Presigned, published, MiB/s | 1,019 | 1,094 | 1,373 | 1,344 |
| Presigned, bridge, MiB/s | 2,620 | 2,524 | 1,458 | 1,476 |
| boto3, published, p95 ms | 64.8 | 63.0 | 9.6 | 11.0 |
| boto3, bridge, p95 ms | 8.5 | 8.2 | 9.8 | 10.9 |
| boto3, published, peak anonymous MiB | 9.46 | 7.44 | 98.20 | 160.97 |

On `main`, Kooler reuses parsed header names, skips a 128 KiB body
buffer for empty requests and usually reads only 2 KiB of plain object
metadata. It gets the payload offset from the same file size check.
The throughput ranges overlap across builds. The clearest improvement
was about 2 MiB less sampled anonymous memory in all four workloads.
Published-port tail latency remains high.

The [driver](../tests/compare_reads.py) rotated the four images over
[four rounds](medium-reads.jsonl) and alternated which path ran first.
Each fresh server stored 64 distinct 1 MiB objects. Four client threads
ran 32 warmups then 1,024 timed downloads per client type. Boto3 signed
each request. The second pass used Python HTTP connections and URLs
signed before timing. Both verified SHA-256 and metadata on every GET.
Values are medians of the four rounds. These warm-cache reads on the
Linux host described below include client time. The two client types
use different HTTP stacks, so their difference includes more than signing.

Use a Linux host that can reach Docker bridge addresses, with the images
from the [standalone comparison](#standalone-s3-comparison) and the old
Kooler image tagged `kooler:get-21fa42a`:

```sh
uv run --with boto3==1.45.9 python tests/compare_reads.py kooler:get-21fa42a
```

## Small standalone PUTs

With four clients writing 4 KiB objects on `913c855`, the two catalog
transactions averaged 12.9 ms combined, including lock waits. Syncing
the file and publishing it took another 3.2 ms. Temporary timers measured
300 PUTs. On `main`, competing workers can share each catalog commit.

Six rounds alternated release images on the same Btrfs host as the
comparison below. Each run used a fresh store with eight workers and
no quota. Values are medians. Memory is sampled peak anonymous memory
during PUT. Each cell shows `913c855` followed by `main`.

| Clients | Objects per run | PUT/s | PUT p95, ms | Memory, MiB |
| ---: | ---: | ---: | ---: | ---: |
| 1 | 128 | 109 → 90 | 13.6 → 15.2 | 5.0 → 4.9 |
| 1 | 512 | 79 → 78 | 16.4 → 16.8 | 7.9 → 7.3 |
| 4 | 384 | 116 → 234 | 45.4 → 26.5 | 7.2 → 7.4 |
| 8 | 384 | 145 → 267 | 74.9 → 43.1 | 9.8 → 10.9 |

Throughput improved in every [concurrent pair](small-put.jsonl).
The four-client baseline ranged from 82 to 204 PUT/s, so the size of
the gain depends on storage conditions. The short single-client runs
slowed down. A [longer repeat](small-put-serial.jsonl) showed a 1%
drop. The driver verified all 16,896 measured downloads across both
sets. The earlier three-server results below used a different run of
`913c855`; compare the two builds within each pair.

To repeat, tag the baseline image `kooler:put-913c855`, build the new
`kooler:local` image and run from the checkout root:

```sh
uv run --with boto3==1.45.9 python tests/compare_stores.py --small-put kooler:put-913c855
uv run --with boto3==1.45.9 python tests/compare_stores.py --serial-put kooler:put-913c855
```

## Standalone S3 comparison

On `main`, Kooler had the lowest sampled anonymous memory and the highest
8 MiB read throughput in this test. SeaweedFS handled about three times
as many 4 KiB writes. Both other servers read 1 MiB objects faster.

| Workload | Kooler | RustFS 1.0.1 | SeaweedFS 3.96 |
| --- | ---: | ---: | ---: |
| 4 KiB PUT, requests/s | 222 | 230 | 682 |
| 4 KiB GET, requests/s | 908 | 843 | 759 |
| 1 MiB PUT, MiB/s | 153 | 97 | 227 |
| 1 MiB GET, MiB/s | 408 | 528 | 528 |
| 8 MiB PUT, MiB/s | 433 | 260 | 448 |
| 8 MiB GET, MiB/s | 2,000 | 1,332 | 1,163 |
| Peak anonymous memory, MiB | 9.2 | 157.6 | 416.4 |
| Peak total cgroup memory, MiB | 323 | 464 | 713 |

| Client p95 latency, ms | Kooler | RustFS | SeaweedFS |
| --- | ---: | ---: | ---: |
| 4 KiB PUT / GET | 22.5 / 8.1 | 25.0 / 8.6 | 8.8 / 9.6 |
| 1 MiB PUT / GET | 31.8 / 11.5 | 47.2 / 10.7 | 28.2 / 12.4 |
| 8 MiB PUT / GET | 85.8 / 21.9 | 152.6 / 30.6 | 93.7 / 39.1 |

The [driver](../tests/compare_stores.py) ran one server at a time on
an eight-vCPU AMD EPYC 9645 Linux host with Docker and Btrfs. Each run
used a fresh directory on the same persistent filesystem. SeaweedFS ran
its master, volume server, filer and S3 endpoint together. All servers
used signed HTTP on loopback, without storage encryption or replication.
Each kept its own write and sync defaults. This test did not establish
equivalent crash durability across servers.

Four boto3 threads shared a client with retries disabled. Each trial
warmed up with four PUTs and GETs per size, then wrote and read 256
4 KiB, 64 1 MiB and 24 8 MiB objects. Each object had different
deterministic bytes. GET timings include SHA-256 and metadata checks.
Reads followed writes and could use the page cache. These short runs
include client overhead and do not measure sustained disk throughput.

Values are medians of [three trials](standalone-stores.jsonl) with rotating
server order. For example, SeaweedFS 8 MiB PUTs ranged from 391 to
523 MiB/s and Kooler's from 408 to 454 MiB/s. Treat small differences
with caution. Memory is the median of each trial's highest sampled
server cgroup value across all six workloads. Samples about 20 ms apart
can miss spikes. Total memory includes file cache.

Run from the repository root on Linux with readable Docker cgroup v2
counters and a writable checkout on the filesystem you want to test:

```sh
make image
docker pull rustfs/rustfs:1.0.1
docker pull chrislusf/seaweedfs:3.96
uv run --with boto3==1.45.9 python tests/compare_stores.py > comparison.jsonl
```

## Multipart completion retries

Run the [driver](../tests/completion_bench.py) from the repository root
after `make image`. It needs local Linux Docker with readable cgroup v2
counters, OpenSSL and uv. Use `--image` to select a previously built image.

```sh
uv run --with boto3==1.45.9 python tests/completion_bench.py
uv run --with boto3==1.45.9 python tests/completion_bench.py --depths 16 --pairs 150
```

Each fresh four-worker deployment completes a multipart upload and overwrites
the key through S3 until it has 16, then 1,024 historical versions. A hit
retries the original body and checks the version ID and ETag. A miss changes
the ETag and checks for `NoSuchUpload`. The driver alternates 50 hits and
50 misses while another thread repeatedly reads one byte from an unrelated
key in the same bucket. It measures GET alone first. In encrypted HA, it
then kills the leader, waits for readiness and repeats the deepest trial
on the successor. Request latencies exclude the election itself.

[Raw results](completion.jsonl) compare `79e7ec1` and `main` on one Docker
host in three rounds with alternating build order. Values are medians of
the three trial p95s in milliseconds, GET rates and sampled peaks. Memory
is the sum of anonymous memory across running server containers sampled
about every 20 ms, including the starting and ending values. Short spikes
can fall between samples. HA uses three voters before failover and two after.

| Mode | Versions | Build | Hit | Miss | Idle GET | Busy GET | GET/s | Peak MiB |
| --- | ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Standalone | 16 | 79e7ec1 | 3.95 | 3.86 | 2.12 | 3.20 | 454 | 2.96 |
| Standalone | 16 | main | 5.08 | 4.89 | 2.03 | 3.89 | 401 | 2.93 |
| Standalone | 1,024 | 79e7ec1 | 8.04 | 13.50 | 1.49 | 11.12 | 161 | 5.07 |
| Standalone | 1,024 | main | 4.56 | 4.19 | 1.93 | 3.10 | 493 | 4.79 |
| Encrypted HA | 16 | 79e7ec1 | 31.54 | 29.56 | 16.45 | 30.46 | 42 | 24.04 |
| Encrypted HA | 16 | main | 44.54 | 45.34 | 19.40 | 46.34 | 30 | 25.75 |
| Encrypted HA | 1,024 | 79e7ec1 | 39.24 | 39.78 | 15.84 | 40.73 | 29 | 26.90 |
| Encrypted HA | 1,024 | main | 32.52 | 33.82 | 17.13 | 32.04 | 39 | 27.49 |
| After failover | 1,024 | 79e7ec1 | 38.68 | 39.68 | 18.27 | 39.78 | 30 | 21.42 |
| After failover | 1,024 | main | 35.01 | 30.48 | 22.25 | 30.29 | 40 | 21.63 |

At 1,024 versions, retries and concurrent GETs were faster in both modes.
Median time from killing the leader to readiness was 3.25 s before and
2.99 s after. HA peak memory rose 0.59 MiB with all voters running. Most
of that memory was already present before the retries started.

The 16-version results were slower on `main`. In [three longer rounds](completion-shallow.jsonl)
with 150 pairs per trial, standalone hit p95 went from 5.16 to 4.73 ms,
but encrypted HA hit p95 still rose from 33.72 to 39.03 ms and concurrent
GET p95 from 34.69 to 35.75 ms. These runs include client, network and
quorum time. They do not isolate the cause of the shallow HA slowdown.

### Shallow encrypted HA profile

Run `uv run --with boto3==1.45.9 python tests/completion_profile.py kooler:local`
after `make image`. Pass two image names to alternate their order. Each
of four fresh clusters runs 100 identical retries after 16 overwrites,
both alone and alongside a GET loop, with ten warmups per condition.
The driver checks the saved response, unchanged Raft state and latest bytes.
Unlike the earlier trials, these include successful retries only.

With competing reads, [the paired runs](completion-profile.jsonl) showed
mean latency of 38.20 ms on `79e7ec1` and 38.06 ms on `938d1eb`. Median
trial p95 rose from 47.70 to 56.66 ms. Mean handler time, including lookup,
fell from 0.30 to 0.19 ms. The cause of the higher tail remains open.

[Separate runs with extra coordinator timings](completion-quorum.jsonl)
measured these means in milliseconds. The majority calls and prefix save
are included in the check and publish phases.

| Load | Total | Lock wait | Check | Handler | Publish | Both majority calls | Save prefix |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Retry alone | 28.07 | 0.03 | 9.91 | 0.21 | 9.76 | 11.20 | 0.13 |
| With GET | 32.98 | 2.00 | 10.87 | 0.18 | 9.89 | 11.37 | 0.12 |

Total includes client and gateway time outside the worker timings.
In v0.11.0 each successful retry took two majority checks without appending
a version. These trials used one Docker host.

### Gateway and coordinator time on slow retries

On `main`, a worker can return a saved completion receipt after its first
majority check if it made no changes. The comparison uses v0.11.0 with
the additional timing probes (`gateway-before`) and the optimized worker
(`gateway-after`). Each build ran four trials per storage setup, alternating
build order and GET load. Each trial measured 100 successful retries per
load after 16 overwrites. Values are medians of trial p95s in milliseconds.

| Voter storage | Retry alone | Retry with GET | Concurrent GET |
| --- | ---: | ---: | ---: |
| [Three separate tmpfs mounts](completion-gateway.jsonl) | 25.27 → 15.81 | 30.22 → 19.15 | 30.40 → 19.63 |
| [One shared Btrfs filesystem](completion-gateway-disk.jsonl) | 46.39 → 22.79 | 45.53 → 30.17 | 45.77 → 29.59 |

For the slowest five requests in each trial with a competing GET, gateway
route lookup and TLS setup averaged 4.17 ms on tmpfs before the change.
Publication averaged 9.85 ms, including 3.60 ms from coordinator accept
through TLS and command decoding, 5.53 ms for the majority call and
0.13 ms to save the replay position. On Btrfs that last step alone took
8.10 ms. The worker now spends 0.05 ms and 0.25 ms respectively finishing
these reads. The initial check still includes lock acquisition for the
bucket and key, quorum confirmation and syncing the empty journal.

To compare images, supply three writable mount points. The driver checks
their filesystem device IDs and creates a temporary store on each. Omit
`--volumes` and set `TMPDIR` to use one filesystem. Distinct device IDs
do not establish physical independence. These runs used a single host
with one persistent disk. Separate persistent volumes still need testing.

```sh
uv run --with boto3==1.45.9 python tests/completion_profile.py \
  kooler:gateway-before kooler:gateway-after --volumes /mnt/a /mnt/b /mnt/c
```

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
| Blood, paged replay | Cold recovery | 305.20 s | 69.0 MiB | 1898.7 MiB |
| C, `542ce9f` | Leader paused | 3.15 s | 7.0 MiB | 467.1 MiB |
| Blood, `96bc4af` | Leader paused | 4.67 s | 6.9 MiB | 2039.9 MiB |
| Blood, batched | Leader paused | 5.06 s | 6.7 MiB | 707.8 MiB |
| Blood, paged replay | Leader paused | 4.76 s | 5.1 MiB | 90.8 MiB |
| C, `542ce9f` | Restart after SIGKILL | 3.30 s | 14.2 MiB | 20.7 MiB |
| Blood, `96bc4af` | Restart after SIGKILL | 2.50 s | 17.6 MiB | 23.8 MiB |
| Blood, batched | Restart after SIGKILL | 2.49 s | 13.7 MiB | 19.1 MiB |
| Blood, paged replay | Restart after SIGKILL | 3.56 s | 14.0 MiB | 19.7 MiB |

The cold timer starts after container setup, so it excludes some startup
work. The driver sampled aggregate cgroup memory roughly every 100 ms
across three voters, or two while the leader was paused. Total memory
includes kernel charges and file cache. Each result comes from one run.
Election timing varies between runs.

The [paged reader](../src/cluster/replay_entry.blood) cut peak anonymous
memory by 445.6 MiB (86.6%) compared with the batched run. Cold readiness
changed by less than a second. Restart took 1.07 seconds longer, including
3.14 seconds to commit the new leader's entry. The largest sampled WAL
was 8.11 MiB. This run used the recovery code in `49f8a39` before the
version bump, image `sha256:f4e3c5f328d9f93eee649b3362cd83090a188a1bd2c6798b31ee6699f400c0b9`.
The reader limits the file list it decodes at once. Directory tracking,
SQLite and the filesystem cache still depend on the workload.

Batching cut cold recovery by 77.72 seconds compared with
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
uv run --with boto3 python tests/recovery_bench.py 5000 --interrupt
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
