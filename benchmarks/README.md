# Streaming benchmarks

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
