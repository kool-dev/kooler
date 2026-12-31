# HA write latency

With four concurrent clients sending 1 MiB PUTs, median p95 latency fell
from **551 to 504 ms** in four interleaved trials per build. Three of the
four pairs improved. Throughput rose from 8.13 to 8.60 MiB/s. The global
write lock remains the largest source of request delay.

## Leader assembly before publication

On `main`, median lock time for a 128 MiB multipart completion fell
from 1,003 to 318 ms. A second client completed a median of 49 HEAD
requests during the operation, up from one. The completing client waited
about 26 ms longer. Each build sent 34,116 file and recipe bytes across
both followers per completion.

| Build | Total ms | Before lock: assembly and sync ms | Lock held ms | Slowest HEAD ms | Peak anon MiB |
| --- | ---: | ---: | ---: | ---: | ---: |
| `9894190` | 1,009 | 0 | 1,003 | 1,027 | 32.80 |
| `main` | 1,035 | 716 | 318 | 336 | 33.17 |

The [raw runs](assembly-ha.jsonl) used the 128 MiB chunk-mode command
below with `KOOLER_BENCH_IMAGE` set to `kooler:ha-9894190`, `kooler:local`,
`kooler:local` and `kooler:ha-9894190` in order. All four clusters
converged at commit 36. Values are medians of six trials per build on
one Linux Docker host. The completion timer excludes eight 16 MiB part
uploads. The old build assembled under the lock. The new timing before
the lock includes assembly admission, selection, sync and tail hashing.
The longest new lock interval was 619 ms, below the shortest baseline
interval of 944 ms. The HEAD figures describe individual stalls.

The [encrypted recovery test](../tests/chunk_recovery.py) held a shared
lock and observed a private assembly grow while the upload remained
available. In separate encrypted races with both transfer modes, replacing
a selected part returned `InvalidPart`, aborting returned `NoSuchUpload`
and a competing write defeated `If-None-Match: *`. An identical completion
retry returned the same ETag and the downloaded bytes matched.

## Streaming during upload

With `KOOLER_HA_CHUNKS=1`, `main` sent 124 MiB per follower before
taking the publication lock in all six 128 MiB PUTs. The final transfer
sent the first 4 MiB and a 16 KiB tail to each follower. Total file
traffic stayed at 268,468,224 bytes. These counts exclude TLS and protocol
overhead. The sender can continue during local checksum and sync work
after the last client byte arrives.

| Build | Operation | Total ms | After send ms | Lock held ms | HEAD p99 ms | Peak anon MiB |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| `a9a173b` | PUT | 1,134 | 714 | 348.5 | 365 | 30.54 |
| `main` | PUT | 1,077 | 583 | 227 | 242 | 33.61 |
| `a9a173b` | Complete | 983 | 981 | 968.5 | 986 | 31.86 |
| `main` | Complete | 1,078 | 1,075 | 1,062 | 1,083 | 33.84 |

The [24 measurements](stream-ha.jsonl) used the 128 MiB chunk-mode
command below with `KOOLER_BENCH_IMAGE` set to `kooler:ha-a9a173b`,
`kooler:local`, `kooler:local` and `kooler:ha-a9a173b` in that order.
Each three-voter Docker cluster converged at commit 36. Values are
medians of six trials per operation per build. The HEAD p99 is the
slowest probe in each short trial. Local Docker shares one host across
voters and the client. PUT lock times improved in every trial. Total
times overlapped, and multipart completion was about 10% slower even
though both builds sent only 34,116 bytes during completion. The timer
for completion excludes the part uploads.

The [encrypted recovery test](../tests/chunk_recovery.py) paused a
request after 24 MiB. Both followers had 20 MiB matching the leader's
private file, with a 4 MiB hole for the header. The object was absent
from listings. After a follower died and one chunk on each follower
was corrupted, the live peer repaired its copy during publication.
The restarted peer reused 16 MiB. All three manifests matched.

## Resumable transfers

On `main`, run these commands on a Linux host with local Docker:

```sh
make image
uv run --with boto3==1.45.9 python tests/large_ha_bench.py 128 3
KOOLER_HA_CHUNKS=1 uv run --with boto3==1.45.9 python tests/large_ha_bench.py 128 3
uv run --with boto3 python tests/chunk_recovery.py
```

Each run starts three voters with four S3 workers and profiling enabled.
The client sends a 128 MiB PUT, then uploads eight 16 MiB parts and
times completion separately. It repeats three times and verifies each
download with SHA-256. Both runs converged at commit 36.

Medians from the [raw trials](large-ha.jsonl), with times in milliseconds:

| Mode | Operation | Total | After send | File bytes to followers | Peak anon MiB | Max contact gap | HEAD p99 |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Default | PUT | 1038 | 603 | 268468224 | 31.65 | 283 | 327 |
| Chunks | PUT | 1052 | 696 | 268468224 | 32.23 | 301 | 446 |
| Default | Complete | 927 | 925 | 268469134 | 34.03 | 301 | 941 |
| Chunks | Complete | 995 | 993 | 268469134 | 35.89 | 295 | 989 |

After send starts when the SDK finishes its last socket send. File bytes
exclude protocol overhead. The gap measures time between leader messages
at a follower, including heartbeats and appends. Memory sums cgroup
anonymous bytes across all voters at 20 ms intervals. A second client
repeatedly reads metadata for a one-byte object. With fewer than 100 HEADs
per trial, p99 equals the maximum. Only four default and six chunk-mode
HEADs finished across the completion trials, so these show individual stalls.

Hashing added latency and saved no bytes on uninterrupted transfers.
The separate encrypted recovery test killed a follower, damaged one
saved chunk and restarted it. The follower reused 36 MiB, repaired the
damaged chunk and matched the other two manifests. After compaction and
two leader failures the acknowledged payload still matched byte for byte.

## Transfer workers

On `main`, repeat the commands above to compare the default path with
the dedicated receiver and multipart reuse. [Raw measurements](worker-ha.jsonl)
cover three 128 MiB trials per mode on local Docker. Both clusters converged
at commit 36. The table reports medians. Times are milliseconds.

| Mode | Operation | Total | After send | Raft file bytes | Worker bytes | Peak anon MiB | Max contact gap | HEAD p99 |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Default | PUT | 998 | 591 | 268468224 | 0 | 28.36 | 285 | 330 |
| Worker | PUT | 1365 | 778 | 0 | 268468224 | 40.84 | 294 | 521 |
| Default | Complete | 1002 | 1001 | 268469134 | 0 | 31.89 | 336 | 1017 |
| Worker | Complete | 1193 | 1190 | 0 | 34114 | 46.47 | 301 | 1185 |

Worker bytes include file headers and part references across both
followers. Both byte columns exclude protocol framing, TLS and control
messages. Completion excludes the eight preceding UploadPart requests.
The worker reduced completion traffic by 99.987%. PUT traffic stayed
the same. On this host both operations took longer and used more memory.
The publication lock still delayed HEAD requests. Only four default and
five worker HEADs completed during the completion trials, so HEAD p99
here represents individual stalls. Run these tests on deployment hardware
before estimating latency on slower links.

The encrypted failure test killed a follower during a PUT, damaged one
saved chunk and recovered 40 MiB of verified data through the catch-up
sender. It replaced a part, completed two parts with 33,310 worker bytes
across both followers and retried completion. Checkpoint 129 retained
both manifests. `GetPart`, ranges and checksums passed after leader loss.
An abort racing a separate completion had exactly one winner, and the
successor served the expected result.
After losing another leader mid-overwrite, both acknowledged objects
still matched the original bytes.

## Publication lock and worker memory

On `main`, the S3 worker sends both copies from one buffer and hashes
most of a 128 MiB PUT before taking the publication lock. Linux applies
the HA page policy to the whole voter process tree. [Raw trials](worker-lock.jsonl)
compare these changes together against `c28baaf`. Both builds used
`KOOLER_HA_CHUNKS=1`. Run the 128 MiB command above with
`KOOLER_BENCH_IMAGE` set to each local image in turn. The order was
baseline, new, new, baseline. Each cluster converged at commit 36.

Medians of six trials per operation per build, times in milliseconds:

| Build | Operation | Total | Lock held | Peak anon MiB | HEAD p99 | Worker bytes |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| `c28baaf` | PUT | 1124.8 | 424.5 | 40.86 | 442 | 268468224 |
| New | PUT | 1135.7 | 337.0 | 31.31 | 351 | 268468224 |
| `c28baaf` | Complete | 1042.9 | 1028.5 | 43.50 | 1048 | 34114 |
| New | Complete | 1084.2 | 1070.0 | 33.33 | 1090 | 34114 |

Raft carried zero file bytes in all 24 operations. Lock time includes
checks, local changes and publication. PUT held the lock 21% less time.
Peak anonymous memory across the three voters fell about 23% for both
operations. Total latency rose 1% for PUT and 4% for completion. Multipart
assembly still holds the lock. With so few concurrent HEAD samples, the
reported p99 measures individual stalls.

The encrypted recovery test interrupted a checkpoint after compaction,
restarted the follower and checked both stored manifests against the
leader. The follower installed the checkpoint through the transfer worker.
The test then verified the acknowledged objects after two leader failures.

## Multipart verification

On `main`, followers check plaintext part metadata against the requested
digests and verify the assembled bytes against the leader's manifest.
This saves a separate SHA-256 pass over each plaintext part. Encrypted
parts retain both checks.

The [24 measurements](multipart-verify.jsonl) use the same 128 MiB
workload and run order as the lock comparison. The baseline image
(`kooler:pre-supervision`) includes the tiering APIs. The new image also
includes the Blood worker supervisor. Each row shows six local Docker
trials, summarized by median. All four clusters converged at commit 36.

| Build | Operation | Total ms | Lock held ms | Publish ms | Peak anon MiB |
| --- | --- | ---: | ---: | ---: | ---: |
| Baseline | PUT | 1185.4 | 338.0 | 321.5 | 30.62 |
| New | PUT | 1102.8 | 310.5 | 294.5 | 31.08 |
| Baseline | Complete | 1055.2 | 1042.0 | 419.5 | 32.04 |
| New | Complete | 1003.6 | 996.5 | 398.0 | 32.71 |

Completion took 4.9% less time and sent 34,114 bytes across both peers
in each build. Raft carried zero file bytes. PUT times also varied, so
these trials cannot isolate the effect of the digest change. A direct
Blood test altered a part without updating its metadata and confirmed
that the follower refused the resulting file.

## Where the time went

Run on the [baseline host](README.md#what-the-numbers-cover) with the same
Docker volumes, TLS settings and workload. To reproduce the trace locally:

```sh
make benchmark BENCH_ARGS="--mode ha --profile --sizes 1 --output /tmp/ha-profile.jsonl"
```

`KOOLER_HA_PROFILE=1` enables `ha_ms` lines in server logs. Leave it unset
for throughput tests. The driver collects logs from all voters after the
workload. Each value below is the median of three trial means, in ms.
The profile includes setup and warm-up operations. Each trial has 42 PUTs
(bucket creation, one warm-up and 40 uploads). The monotonic timer resolves
whole milliseconds. Short operations can register zero.

| Phase | [Before](ha-profile-before.jsonl) | [After](ha-profile-after.jsonl) |
| --- | ---: | ---: |
| Receive body and prepare to lock | 4.5 | 5.4 |
| Wait for global lock | 353.8 | 209.6 |
| Acquire remaining locks, confirm quorum and open journal | 27.4 | 21.7 |
| Apply request locally | 19.5 | 11.5 |
| Publish through Raft and unlock | 87.7 | 50.7 |

Publication includes the following nested measurements. Each peer RPC
includes the follower's work. Adding the rows would double-count time.

| Measurement | Before (ms) | After (ms) |
| --- | ---: | ---: |
| Leader local log append | 19.6 | 8.5 |
| Replication and commit | 64.4 | 37.8 |
| One peer RPC, including TLS and acknowledgement | 29.3 | 17.5 |
| Follower payload receive and write, before sync | 0.6 | 0.8 |
| Follower payload sync | 7.8 | 5.0 |
| Follower entry metadata and directory publication | 11.3 | 4.2 |

The leader holds the lock while contacting two followers sequentially.
The payload transfer itself took less than a millisecond on this host.
Much of the wait came from durable writes inside the peer calls.

## What changed

[179ab8d](https://github.com/kool-dev/kooler/commit/179ab8d) writes metadata
directly in the private staging directory, syncs each new file and syncs
the directory once before publishing it. An append with a verified matching
predecessor links its immutable term file. New terms and snapshots get fresh
files. Removing the old entry during compaction leaves the new link intact.
The on-disk format, payload flushes, parent directory sync, durable state
updates and quorum requirements are unchanged.

Across each profiled trial the recorded term file sync count dropped from
128 to 2. The separate 128 term-directory syncs went away. All 128 staging
directory syncs after writing the entry remained. The trace excludes the
leader's election no-op from these metadata counts.

## How much faster?

In the [full rerun](after-term-reuse.jsonl) versus the [first baseline](baseline.jsonl),
HA 1 MiB PUT p95 went from 625 to 363 ms, and throughput from 7.9 to
12.5 MiB/s. HA 16 MiB PUT p95 was essentially flat (700 to 701 ms).
HA GET p95 increased from 49 to 54 ms at 1 MiB and 70 to 95 ms at 16 MiB.
Standalone 1 MiB PUT p95 also varied, from 57 to 69 ms.

Even unchanged payload and state syncs ran faster during the second profile.
To reduce the effect of changing host load, we ran a separate
[interleaved comparison](ha-interleaved.jsonl) with profiling disabled.
Each pair used fresh stores, 40 PUTs and 40 GETs per build, with the order
reversed every other pair. Both builds include the same instrumentation.

| 1 MiB PUT p95 (ms) | Pair 1 | Pair 2 | Pair 3 | Pair 4 | Median |
| --- | ---: | ---: | ---: | ---: | ---: |
| 9e5e95f | 579 | 523 | 498 | 588 | 551 |
| 179ab8d | 507 | 501 | 530 | 496 | 504 |

The interleaved result (8.5% lower median p95) is the more useful estimate.
GET p95 was 45.7 and 45.9 ms respectively. All eight runs converged at
commit 43. Power-loss behavior still needs independent testing on persistent storage.

## Concurrent follower replication

When both followers need the same latest entry or heartbeat, a Blood task
sends one RPC while the coordinator sends the other. Both read the same
immutable log entry. The coordinator waits for both results and steps down
if either reports a higher term. A missing reply contributes no vote.
Catch-up and checkpoint installation still run serially. A slow peer can
still delay a request until the socket timeout.

We compared the serial build at `eefa9f9` with the concurrent build on the
same host. [Raw results and image IDs](parallel-interleaved.jsonl) cover
four fresh three-voter trials per build, reversing the order each pair.
Each trial ran four client threads, 40 requests per phase, peer mTLS and
no encryption at rest. All eight trials converged at commit 84.

| Request | Serial p95 ms | Concurrent p95 ms | Serial MiB/s | Concurrent MiB/s |
| --- | ---: | ---: | ---: | ---: |
| 1 MiB PUT | 510 | 247 | 10.4 | 18.8 |
| 16 MiB PUT | 581 | 466 | 125.1 | 160.8 |
| 1 MiB GET | 44 | 32 | 104.3 | 141.9 |
| 16 MiB GET | 67 | 58 | 1,174.9 | 1,365.9 |

These are medians of trial metrics. The 1 MiB PUT p95 improved in all
four pairs, but the serial runs ranged from 261 to 702 ms. At that size,
the three servers together used 0.70 CPU cores on average during PUTs,
up from 0.38. Median peak anonymous memory rose from 36.6 to 38.7 MiB.
The shared disk and cached reads limit how well these results predict
performance on separate hosts.

In a separate [encrypted Kubernetes test](../tests/ha_test.py), we paused
the leader during a 128 MiB overwrite. The two followers had staged
75,235,328 and 65,929,216 bytes. The new leader returned the previous
committed version, accepted a replacement and served the same two versions
through all three routes. The interrupted writer received no success.

## Large uploads and follower replay

On `main`, HA workers flush verified uploads of at least 4 MiB before
they take the publication lock. Followers group committed changes for
local replay and update up to 256 object rows per SQLite transaction.
Raft acknowledgements still require durable data on a majority.

Both diagnostic runs included bucket creation and warm-up:

```sh
uv run --with boto3 python tests/benchmark.py --mode ha --requests 20 --trials 1 --sizes 16 --profile
```

Compared with `9f7e13e`,
mean lock wait fell from 232.8 to 164.3 ms and local request handling
under lock fell from 26.5 to 9.7 ms. Mean staging time rose from 56.3 to
91.4 ms, including 18.6 ms in `put.preflush`. The early flush alone
shortened lock waits but didn't improve median throughput in six rounds.

For the [throughput comparison](ha-replay-interleaved.jsonl), we disabled
profiling and rotated the order of three builds over six rounds. Each
trial used fresh volumes, four workers per pool, four concurrent clients
and 20 requests per operation at each size. All 18 clusters converged at
commit 44. The table gives medians for 16 MiB objects. `local` in the
results identifies the new build.

| Build | PUT MiB/s | PUT p95 ms | GET MiB/s | PUT peak anonymous MiB | PUT peak total MiB |
| --- | ---: | ---: | ---: | ---: | ---: |
| `21005b4` | 141.08 | 483.77 | 1,115.59 | 67.56 | 1,145.53 |
| `9f7e13e` | 137.13 | 498.59 | 971.11 | 48.18 | 1,123.48 |
| `main` | 155.91 | 432.51 | 1,163.77 | 49.38 | 1,124.51 |

The new build uploaded faster than both earlier builds in all six rounds.
Median peak anonymous memory across three voters rose 1.20 MiB from
`9f7e13e`, including a 1 MiB increase in median peak anonymous huge pages.
These local Docker trials share one disk. Measure again on your own
volumes, especially for workloads with one writer or slow syncs.
