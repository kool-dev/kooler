# Kooler roadmap

Goal: a simple, lightweight S3 replacement with practical S3 compatibility,
written in Blood. Run one server on Linux or Apple Silicon, or a highly available cluster
on Kubernetes. Keep standalone setup independent of cluster services.
Protect acknowledged writes in both modes.

**Current release:** [v0.25.0](https://github.com/kool-dev/kooler/releases/tag/v0.25.0)
for Linux amd64 and arm64 and standalone macOS arm64.
Both deployment modes still need production qualification.

For v0.25.0, all 129 Blood tests passed in debug and release builds.
The [JavaScript SDK tests](tests/js/aws.mjs) cover browser uploads and
signed checksum headers. [CORS tests](tests/cors_test.py) check that
allowed origins can read signature failures. A [single-worker test](tests/shutdown_test.py)
checks readiness with an unused connection open.

## Priorities and proposed releases

The version numbers are planning targets. Each release needs the checks in
[release verification](#1-release-verification). Work on Blood portability
and failure testing continues throughout.

| Priority | Target | Evidence needed |
| --- | --- | --- |
| 1. Practical S3 compatibility | v0.11.0 released | Signed clients verified versioned reads, copies and multipart retries after standalone restart and encrypted HA failover. See the [release notes](releases/v0.11.0.md). |
| 2. Storage and replication efficiency | v0.12.0 released | [Streaming PUTs and multipart assembly](benchmarks/ha-writes.md) reduced median lock time by 35% and 68% respectively. [Million-key recovery](benchmarks/README.md#ha-recovery-with-one-million-keys) peaked at 69.0 MiB of anonymous memory across three voters. |
| 2. [Physical storage tiering](#physical-storage-tiering) | Local tiers on `main` | Qualify local tiers and [separate Helm PVCs](#helm-deployment-for-local-tiers) on independent disks before adding a remote S3 archive. |
| 3. Move remaining application logic into Blood | Each release | Review the four native files (378 lines at the macOS port) against each Blood upgrade. Require process crash, shutdown, TLS and encrypted recovery tests for replacements. Keep maintained cryptographic libraries. |
| 4. Managed storage | v0.13.0 released | [Usage audits](tests/usage_test.py) cover failover and backup restoration. Kooler enforces bucket quotas and scoped access keys. Kool Cloud maps buckets and keys to customers and manages pricing and billing history. |
| Concurrent writes | v0.14.0 | [Measure publication time and memory](benchmarks/performance-checks.md) and verify fallback after a damaged multipart copy. |
| Local volumes | v0.15.0 | [Verify encrypted versions](tests/cold_test.py) on separate mounts, including leader loss and backup. |
| HA operations | v0.16.0 | [Interrupt replay and restore](tests/ha_recovery.py) into a fresh group. |
| S3 conditions | v0.17.0 | [Check signed validators](tests/headers_test.py) on reads, copies and multipart uploads. |
| HA failover | v0.17.1 | [Journal fault tests](tests/publication_fault_test.py) recovered writes on all gateways in 2.2 s after a failed sync and 2.3 s after failed removal. The v0.17.0 baseline still returned 503 after 30 s on the sync fault. |
| Leader health | v0.17.1 | [Three failure drills](tests/leader_fault_test.py) passed twice within 20 s per recovery. The baseline missed the deadline with lost replies, a full 64 MiB volume and persistent replay sync errors. |
| Stored bytes | v0.18.0 | [Damaged leader](tests/verified_read_test.py): full and range GET returned 500, copy aborted, and the lagging voter rejected damaged bytes with current and legacy descriptors. |
| Voter repair | v0.18.0 | A recurring scan found a damaged object. Offline repair from a healthy voter restored the working copy after restart. [Donor tests](tests/cluster_scrub_test.py) also covered a 4 MiB + 17 byte chunked file and a cold snapshot. |
| Recovery | v0.19.0 | [Crash and rolling upgrade checks](tests/durability.py) verified 22 standalone and 51 HA encrypted versions locally, including rollback to v0.18.2. A single polling worker delayed notification recovery by 15.04 seconds on v0.18.2. The new build passed an eight-second deadline. Delayed disk sync and peer reads also passed. |
| Integrity and performance | v0.20.0 | [One-worker range test](tests/range_integrity.py): 48 signed 64 KiB reads of a 16 MiB + 17 byte object took 1.60 ms median locally versus 15.49 ms on the v0.19 build. The first two-byte range crossing a block boundary took 31.94 ms versus 15.85 ms. See the subsequent [mixed workload comparison](benchmarks/README.md#mixed-standalone-traffic). |
| Operator diagnostics | v0.21.0 | [CLI tests](tests/doctor_test.py) checked free space, a reserve above capacity, offline usage and a serving cluster with one unavailable voter. |
| Local tiers | v0.22.0 | [Docker placement test](tests/cold_test.py) moved encrypted current and historical versions on a live follower without changing its PID. A second follower used offline placement. Reads, ranges, copy and backup passed after leader loss. Physical disk replacement remains open. |
| Client compatibility | v0.23.0 | [Six client checks](COMPATIBILITY.md#client-checks) passed locally, including an uncached restic restore of 9 MiB + 17 bytes and a DuckDB query on 200,000 rows. The v0.24 candidate also passed Velero namespace recovery on KinD. |
| Scale and soak tests | v0.24.0 | The [encrypted workload](tests/soak.py) checked 2,321 standalone versions after a three-minute run and restart. [Fault injection](tests/leader_fault_test.py) delayed both followers’ syncs by 800 ms. The original PUT returned 503. The new probe confirmed the entry and reads passed after leader loss. Concurrent reads and a write during [live placement](tests/cold_test.py) passed. |
| 5. Production qualification | v1.0.0 | Publish separate standalone and HA results for sustained loads, maximum sizes, prolonged partitions, physical power loss and recovery on deployment volumes. Close critical findings from independent security and consensus reviews. |

The [v0.24.0 hosted workload](https://github.com/kool-dev/kooler/actions/runs/53172723937)
ran for 30 minutes per mode with four clients, each pausing 500 ms between
requests. After killing and restarting all containers, the test verified
every acknowledged encrypted version and the latest version of each key.
Restart time includes readiness and voter catch-up. Verification ran
afterward. The pauses limit traffic, so these results don't measure capacity.

| Mode | Versions verified | Restart time | Peak anonymous memory | Request p95 upper bound |
| --- | ---: | ---: | ---: | ---: |
| Standalone | 2,989 | 0.203 s | 23.82 MiB | 8 ms |
| Three voters | 2,877 | 2.819 s | 51.93 MiB | 80 ms |

The local v0.24 HA candidate verified 837 versions after a three-minute
encrypted run and a full cluster restart. Readiness and catch-up took
3.46 seconds. Aggregate peak anonymous memory was 69.23 MiB. A separate
standalone run with a shared HTTP pool verified 3,042 versions in four
minutes of traffic followed by restart. Earlier shared-pool runs lost
connections during GET and LIST. The successful run doesn't explain those
failures.

The [listing benchmark](tests/listing_bench.py) checked the first and last
payloads, then verified 100,000 keys in 100 signed HA pages in 6.30 seconds.
In a separate standalone test, `maintain --once` expired ten of 100,000
empty objects and verified the rest in 2.63 seconds. A second pass took
2.48 seconds and expired none. A signed listing matched all 99,990 survivors.
These local tests used synthetic headers and one host filesystem.

The integrity comparison used three alternating local Docker trials,
four clients and 16 requests per size, operation and build. Across 384
measured plaintext downloads, median standalone GET throughput fell from
281.0 to 190.4 MiB/s at 1 MiB and from 1195.2 to 1035.3 MiB/s at 16 MiB
against the v0.17.1 candidate. HA 16 MiB GET medians were 362.8 and
576.1 MiB/s respectively. Host load varied too much to infer an HA gain.

**Next:** measure the remaining
time spent on follower assembly and Raft publication.
Investigate the high GET p95 through Docker's published port.
Repeat the [HA retry profile](benchmarks/README.md#gateway-and-coordinator-time-on-slow-retries)
when three independent persistent volumes are available.

For [v0.18.1](https://github.com/kool-dev/kooler/actions/runs/52998088157),
Clang analyzed all four native files and the storage encryption
tests passed under ASan and UBSan on Linux amd64. The [HTTP checks](tests/http_security_test.py)
verified rejection of ambiguous requests. The [storage checks](tests/storage_tamper_test.py)
verified that reads failed after swapping, replacing or truncating encrypted blocks.

The [Actions update](https://github.com/kool-dev/kooler/pull/8) passed
[conformance](https://github.com/kool-dev/kooler/actions/runs/53001401814)
and the [security checks](https://github.com/kool-dev/kooler/actions/runs/53001401706).
After GHCR rejected the v0.18.0 push, the
[recovery workflow](https://github.com/kool-dev/kooler/actions/runs/53001413199)
published the original image archives, chart and binaries without moving
the tag. Both Linux architectures pulled anonymously, all three archive
checksums matched and the public Helm chart matched the release asset.

On `main`, [1 MiB reads](benchmarks/README.md#standalone-1-mib-reads)
used about 2 MiB less anonymous memory than `21fa42a`. Throughput varied
by network path. Four rounds verified 65,536 downloads across both builds,
RustFS and SeaweedFS. All 113 Blood tests passed in debug and release.
The local S3 suite passed with a separate worker available for the metrics
scrape while eight HEAD connections stayed open.

On `main`, [shared catalog commits](benchmarks/README.md#small-standalone-puts)
improved 4 KiB PUT throughput in all six pairs at four and eight clients.
All 112 Blood tests passed in debug and release. Killing the supervisor
with eight waiting reservations left all 128 acknowledged encrypted
objects readable after restart. SQLite integrity and usage checks passed
with no pending reservations.

## Partial operation audit

The [botocore 1.45.9 matrix](COMPATIBILITY.md) covers 119 operations on
`main`: 61 Core, 51 Partial and seven unsupported. The exclusions are
S3 Select, BitTorrent, Object Lambda, Transfer Acceleration and Requester Pays.
The groups below assign each Partial operation
one primary reason for follow-up. Some span both categories. For example,
local queue filters matter to self-hosted clients even when AWS SQS is absent.

### Client behavior to verify or extend (33)

| Priority | Operations | What to check |
| --- | --- | --- |
| Reads and writes | `PutObject`, `GetObject`, `HeadObject`, `GetObjectAttributes`, `CopyObject` | Version selection, conditional requests, ranges and checksum headers. |
| Multipart | `CreateMultipartUpload`, `ListMultipartUploads`, `CompleteMultipartUpload`, `GetPart` | Retry safety, deleted pagination markers and older part indexes. |
| Access control | `GetBucketAcl`, `PutBucketAcl`, `PutBucketPolicy`, `PutPublicAccessBlock`, `GetObjectAcl`, `PutObjectAcl` | Policy conditions, XML grants and public access blocks. Preserve private defaults. |
| Data protection | `PutObjectLockConfiguration`, `PutObjectRetention`, `GetBucketLifecycle`, `PutBucketLifecycle`, `PutBucketLifecycleConfiguration`, `PutBucketReplication` | Retention boundaries, legacy rules, tag filters and replication of version history. |
| Reports and events | `GetBucketNotification`, `PutBucketNotification`, `PutBucketNotificationConfiguration`, `PutBucketAnalyticsConfiguration`, `PutBucketInventoryConfiguration`, `PutBucketLogging`, `PutBucketMetricsConfiguration` | Legacy queue responses, event coverage, report formats and tag filters. |
| Specialized clients | `CreateSession`, `ListDirectoryBuckets`, `PutBucketWebsite`, `RenameObject`, `RestoreObject` | Session scope, pagination, redirects, token replay and archive retrieval. |

### Local design or AWS service dependencies (18)

| Boundary | Operations | Decision |
| --- | --- | --- |
| Accounts and placement | `CreateBucket`, `PutBucketVersioning`, `PutBucketAbac`, `PutBucketOwnershipControls`, `GetBucketPolicy`, `DeleteBucketPolicy` | Keep one local account and administrator controls. Document differences in regions, MFA Delete and S3 Control. |
| Encryption | `PutBucketEncryption`, `PutObjectAnnotation`, `UpdateObjectEncryption` | Keep local encryption usable without AWS KMS. Review SSE-C separately for key handling and recovery risks. |
| Metadata tables | `CreateBucketMetadataConfiguration`, `CreateBucketMetadataTableConfiguration`, `DeleteBucketMetadataConfiguration`, `DeleteBucketMetadataTableConfiguration`, `GetBucketMetadataConfiguration`, `GetBucketMetadataTableConfiguration`, `UpdateBucketMetadataAnnotationTableConfiguration`, `UpdateBucketMetadataInventoryTableConfiguration`, `UpdateBucketMetadataJournalTableConfiguration` | Keep local reports and journals. Document differences from S3 Tables and Iceberg. |

## Verification checklist

Update this page with each milestone. Check an item only when its test,
measurement or review is recorded here or linked from the change. A release
tag identifies a build; production readiness requires the checks below.

## 1. Release verification

- [x] Verified [v0.17.0](https://github.com/kool-dev/kooler/releases/tag/v0.17.0)
  at `9dab214`, all three native checksums, anonymous Linux amd64 and
  arm64 pulls and `latest`. The first public Helm request returned a
  stale index despite a successful Pages deployment.
  Image digest: `sha256:155a7a32515e8969462c48d2a21571fca5c4d48c99eb583c113cc7449652b3cd`.

- [x] Verified [v0.16.0](https://github.com/kool-dev/kooler/releases/tag/v0.16.0)
  at `bc64bf3`, all three native checksums, anonymous Linux amd64 and
  arm64 pulls, `latest` and the public Helm package.
  Image digest: `sha256:1ce162620988bf777430821ceef50b41c99490147917e79cbb77a64b0f1f89ef`.

- [x] Verified [v0.15.0](https://github.com/kool-dev/kooler/releases/tag/v0.15.0)
  at `4f11ee3`, all three native checksums, anonymous Linux amd64 and
  arm64 pulls, `latest` and the public Helm package.
  Image digest: `sha256:37f253ab3bd8c6d14682a9df343027c1369a823b949b3a911b6298d676e49b05`.

- [x] Verified [v0.14.0](https://github.com/kool-dev/kooler/releases/tag/v0.14.0)
  at `27519af`, all three native checksums, anonymous pulls on both
  Linux architectures, `latest` and the public Helm package.
  Image digest: `sha256:fa9773c5207e5401c34b95646b925f98d38a2dcb9af402b137b30efa2c97468e`.

- [x] Verified [v0.13.0](https://github.com/kool-dev/kooler/releases/tag/v0.13.0)
  at `f3b6799`, three native archive checksums, anonymous Linux amd64
  and arm64 pulls, `latest` and the public Helm package against the
  release asset. Image digest: `sha256:ea204b301478f534d1ae389cc6a366fbb0b7ef1a13897ba67bea7b41e146a9b1`.

- [x] On `main`, verify [usage and quota](tests/usage_test.py) through
  eight concurrent writers, multipart retry, standalone restart, two
  encrypted leader failures and backup restoration in both modes. Offline
  checks rejected swapped sizes, orphan rows, pending writes and stale
  counters. All 118 Blood tests passed in debug and release. Promtool
  verified [alert thresholds](tests/storage_alerts.yml) with synthetic data.

- [x] Release [v0.12.0](https://github.com/kool-dev/kooler/releases/tag/v0.12.0)
  at `49f8a39`. [Conformance](https://github.com/kool-dev/kooler/actions/runs/52882728505)
  and [macOS standalone](https://github.com/kool-dev/kooler/actions/runs/52882728506)
  passed. Verified the annotated tag on origin, three native archive checksums
  and anonymous pulls for both Linux platforms after [publication](https://github.com/kool-dev/kooler/actions/runs/52884070387).
  The version and `latest` shared digest
  `sha256:38b28e8ab9c1c48b5d82d6d3d0b64fe2cf01e64ac71f64f90c24c29b572c5589`.

- [x] Release v0.11.0 at `4fb7945`. [Parallel conformance](https://github.com/kool-dev/kooler/actions/runs/52789247041)
  took 9m12s, down from [20m20s](https://github.com/kool-dev/kooler/actions/runs/52786958483)
  on the earlier candidate. [Publication](https://github.com/kool-dev/kooler/actions/runs/52791064233)
  took another 5m17s. Verified three native archive checksums and anonymous
  pulls for both Linux platforms. The version and `latest` shared digest
  `sha256:2b723aa833c573fba80b3d730c7afaa4f50eda4697c649cf08ff9466896082ed`.

- [x] Release [v0.10.0](https://github.com/kool-dev/kooler/releases/tag/v0.10.0)
  at `ae2cd50`. Both [native runners](https://github.com/kool-dev/kooler/actions/runs/52764590322)
  passed 115 Blood tests and the Docker S3 smoke test. [Full conformance](https://github.com/kool-dev/kooler/actions/runs/52764590321)
  passed on amd64. Verified public archive checksums, chart download and
  anonymous pulls for both platforms at index digest
  `sha256:ccb341b94cd2c03c3ed6720e9f465f1f672568db5454fc2712be427c002abc4e`.
  The tag checkout replaced the local annotated tag with its commit. The
  [recovery workflow](https://github.com/kool-dev/kooler/actions/runs/52768962559)
  published the chart from the original tag.
- [x] Port standalone supervision to [macOS arm64](website/guides/development.md#macos-on-apple-silicon)
  on `main`. [Native CI](https://github.com/kool-dev/kooler/actions/runs/52772924129)
  passed 115 Blood tests, signed multipart requests, TLS, storage recovery
  and notification retries. The extracted archive passed graceful drain,
  forced shutdown and supervisor SIGKILL during a PUT. The four native
  files now total 378 lines including the Darwin pipe watcher.
- [ ] Qualify macOS file and directory durability under power loss and
  evaluate Developer ID signing and notarization. HA remains Linux-only.
- [x] Verify the untagged Docker image anonymously. The `latest` manifest
  matched 0.9.0 and all three layer digests passed. A client-side dry run
  of the unversioned Helm install selected the 0.9.0 image.

- [x] Confirm anonymous pull of `ghcr.io/kool-dev/kooler:0.8.0`.
- [x] Publish the source and [Helm repository](https://kool-dev.github.io/kooler/).
  Pulled 0.8.0 and 0.9.0 anonymously after [publication](https://github.com/kool-dev/kooler/actions/runs/52588253638)
  and rendered one and three replicas with matching images.
- [x] Align package, CLI and Helm versions at `0.9.0`. Run `make chart-test`,
  package the chart and verify the [annotated tag](https://github.com/kool-dev/kooler/tree/v0.9.0)
  resolves to `accbe6a` on GitHub.
- [x] Pull `ghcr.io/kool-dev/kooler:0.9.0` anonymously. Digest matched the
  [image build](https://github.com/kool-dev/kooler/actions/runs/52559084891):
  `sha256:0391868a890163ad32b981a70146a9b2c7fc443c93b3a163563235d80c97ca5c`.
- [x] Start the published image with [Compose](compose.yaml), write an object,
  restart the container and read back all 65,536 bytes unchanged.
- [x] Confirm [release conformance CI](https://github.com/kool-dev/kooler/actions/runs/52559084545).

## 2. S3 compatibility

- [x] On `main`, [signed tests](tests/headers_test.py) sent repeated
  source ETag headers to `CopyObject` and `UploadPartCopy`. Both accepted a
  match in the second field, rejected a missing signed field with 403 and
  preserved the previous object and part after a 412. Standalone and HA
  forwarding passed, with all voters at commit 8. All 123 Blood tests
  passed in debug and release.
- [x] On `main`, [conditional read tests](src/objects/conditions_tests.blood)
  verified 200, 304 and 412 for repeated GET and HEAD validators. Commas
  inside quoted tags no longer cause false matches on reads or copy sources.
  SigV4 rejected a changed or missing second `If-Match` field.
- [x] On `main`, [multipart retries](tests/completion_retry_test.py) returned
  the retained version after overwrite and a delete marker. Standalone tests
  recreated leftover parts across two restarts with versioning on and off.
  Encrypted HA passed after leader loss with whole-file and chunk replication.
  The newer three-byte object counted once, a marker counted zero and the
  consumed completion notification stayed deleted. All 119 Blood tests passed
  in debug and release.
- [x] Retire [BitTorrent, Object Lambda, Transfer Acceleration and Requester Pays](OPERATIONS.md#retired-s3-operations)
  on `main`. All six SDK operations returned `501` before and after
  encrypted HA leader loss. The original object remained readable.
  [Website](tests/site_test.py) and [public object](tests/visibility_test.py)
  tests verified that existing Requester Pays buckets still block anonymous
  reads. All 109 remaining Blood tests passed in debug and release.
- [x] Remove S3 Select and SELECT restore jobs on `main`.
  [Signed requests](tests/restore_test.py) returned `501 NotImplemented`
  for both APIs. Ordinary encrypted restores survived standalone restart
  and two HA leader losses in both replication modes. All 117 remaining
  Blood tests passed in debug and release.
- [x] Audit all 51 Partial operations. [The matrix test](tests/compatibility_test.py)
  checks that each appears once in the audit.
- [x] On `main`, [signed marker tests](tests/delete_marker_test.py) verified
  GET, HEAD, CopyObject and UploadPartCopy after standalone restart and
  encrypted HA leader loss. Failed copies left no destination version or part.
- [x] Add [lifecycle expiration and transition notifications](website/guides/notifications.md#track-lifecycle-changes)
  on `main`. [Standalone scans](tests/transitions_test.py) delivered 18
  expired versions in two messages without duplicates. [Encrypted QEMU](tests/power/power.py)
  verified 20 permanent deletions and two class transitions after denied
  delivery, failover and reboot. One marker event survived scans and
  leader changes on days 60, 91 and 181.
- [x] Persist pending local notifications on `main`. [Signed tests](tests/notifications_test.py)
  recovered from two standalone SIGKILLs, replayed the pre-acknowledgement
  disk state and retried denied writes across two encrypted HA leader losses.
  Consumed messages stayed deleted with whole-file and chunk replication.
- [x] Support [multiple local notification queues](website/guides/notifications.md)
  on `main`. [Signed tests](tests/notifications_test.py) verified 100 rules,
  rejection of a 101st rule and ambiguous filters, standalone restart and
  two leader losses with both encrypted replication modes. Two rules
  delivered distinct messages to one bucket after another destination
  disappeared. All 114 Blood tests passed in debug and release.
  `GetBucketNotificationConfiguration` now meets the core criteria
  (62 core, 57 partial).
- [x] On `main`, [upgrade pending restore speeds](OPERATIONS.md#speed-up-a-pending-restore).
  Bulk to Standard survived standalone SIGKILL and encrypted HA leader loss
  with both whole-file and chunk replication. Standalone accepted Expedited
  after restart. HA rejected Expedited on Deep Archive and preserved the
  completed grant across another election. Each job emitted one initiation
  and one completion. All 123 Blood tests passed in debug and release.
- [x] On `main`, add [durable background restores](src/objects/restore_jobs.blood).
  [Signed tests](tests/restore_test.py) checked pending HEAD and list status,
  duplicate rejection, blocked reads and separate initiation and completion
  events. An encrypted standalone job survived SIGKILL and two restarts.
  Both HA transfer modes recovered a job after leader loss and retained its
  grant after a second leader loss. Identical bytes in a newer version stayed
  locked. All 122 Blood tests passed in debug and release.
- [x] Add `s3:ObjectRestore:Post` and `s3:ObjectRestore:Delete` on `main`.
  [Standalone tests](tests/restore_test.py) verified one expiry after two
  scans, restart and encryption migration. [Encrypted QEMU](tests/power/power.py)
  verified one initiation, completion and expiry for the same historical
  version across three leader changes and reboots at days 60, 91 and 181.
  Intelligent-Tiering emitted initiation and completion only. All 112 Blood
  tests passed in debug and release.
- [x] Deliver `s3:ObjectRestore:Completed` on `main`. [Signed tests](tests/restore_test.py)
  verified version IDs, expiry times, filters and request IDs across restart
  and two encrypted leader losses with both replication modes. Extensions
  produced no duplicate events. [QEMU](tests/power/power.py) verified an
  Intelligent-Tiering event without expiry after failover on day 181.
- [x] Apply [Intelligent-Tiering rules](src/objects/access_tier.blood) on `main`.
  Bytes stay on one volume. [Physical storage tiering](#physical-storage-tiering)
  is planned separately.
  [Encrypted QEMU tests](tests/power/power.py) ran standalone maintenance
  and HA scans with leader changes on days 60, 91 and 181. A range read
  delayed archival. HEAD left the timer alone. Current and historical
  versions with identical bytes reached different tiers. Restored bytes
  survived failover. All 111 Blood tests passed in debug and release.
  The [matrix](COMPATIBILITY.md) now counts 61 core and 58 partial operations.
- [x] Add `INTELLIGENT_TIERING` as a lifecycle destination on `main`.
  [Standalone maintenance](tests/transitions_test.py) verified current
  and noncurrent versions, size limits and repeated scans. The [KinD
  successor](tests/ha_test.py) moved an encrypted `STANDARD_IA` version
  without changing its ID, checksum, tags or legal hold. The class
  survived a full restart and encrypted restore at commit 375.
- [x] Review the 61 partial operations in the pinned model: 11 bucket
  and listing operations, 12 object and multipart operations, 6 retention
  and lifecycle operations and 32 other SDK calls. Prioritize lifecycle
  filters because they determine which versions expire or change class.
  On `main`, [standalone cleanup](tests/lifecycle_test.py) kept both size
  boundaries and objects with a different tag or prefix. Encrypted KinD
  preserved the generated rule ID and transition across leader loss.
  `GetBucketLifecycleConfiguration` now meets the core criteria (59 core,
  60 partial).
- [x] Support both lifecycle transition size modes on `main`. Blood tests
  cover current and noncurrent versions across five destinations. Encrypted
  [standalone maintenance](tests/transitions_test.py) checked empty objects
  and the 131,071/131,072-byte boundary. In [KinD](tests/ha_test.py), the
  successor archived a one-byte upload. A full restart and encrypted restore
  at commit 371 preserved the mode and storage classes.

- [x] Enable [bucket ABAC](OPERATIONS.md#bucket-tag-conditions) on `main`.
  [Signed requests](tests/abac_test.py) verified grants and explicit denies
  after standalone restart and encrypted HA leader loss. Both deployments
  rejected tag changes while enabled and reset the status on bucket recreation.
- [x] Add all four [analytics configuration APIs](OPERATIONS.md#bucket-analytics)
  on `main`. [Blood tests](src/buckets/analytics_tests.blood) covered all
  12 age bands and revoked permissions during a 300-object scan.
  [Signed clients](tests/analytics_test.py) verified 100+1 pagination
  across restart and the same encrypted CSV after two leader failures.
- [x] Add [local archive restores](OPERATIONS.md#restore-an-archived-object)
  on `main`. [Blood tests](src/objects/restore_tests.blood) checked the
  exact expiry boundary and separate restore permissions. [Signed clients](tests/restore_test.py)
  verified standalone restart, unchanged payload inode and timestamps,
  encryption migration, multipart access and two encrypted HA leader losses.
  With the [QEMU guest clock](tests/power/power.py) three days ahead,
  the one-day restore had expired and the seven-day restore remained
  readable after failover and reboot. An encrypted standalone snapshot
  preserved the deadline and bytes. Corrupting the restore record's
  authentication tag caused GET to fail.
- [x] Implement all nine [bucket metadata operations](OPERATIONS.md#bucket-metadata-reports)
  on `main` with local JSON Lines reports. [Blood tests](src/buckets/metadata_tables_tests.blood)
  checked permissions, validation and retention. [Signed clients](tests/metadata_test.py)
  verified standalone restart, expiry cleanup and encryption migration.
  After two encrypted HA leader failures, a verified backup yielded three
  journal rows, three versions including the delete marker and one annotation.
  With whole-file and chunked replication, deleting a V1 journal preserved
  its source object and removed the rows from the next backup.
- [x] Add [UpdateObjectEncryption](OPERATIONS.md#change-an-object-encryption-key)
  with locally provisioned keys on `main`. [Signed tests](tests/update_encryption_test.py)
  verified scoped authorization, Object Lock, archived current objects,
  historical multipart versions, unchanged checksums and standalone
  snapshot recovery. Damaged headers, payloads and final tags blocked
  publication. Whole-file and chunked HA each survived two leader failures
  and produced a verified encrypted backup.
- [x] Add [directory buckets](OPERATIONS.md#directory-buckets) on `main`.
  [Signed tests](tests/directory_test.py) covered scoped sessions, pagination,
  conflicting renames of a multipart object, standalone snapshot recovery,
  two encrypted HA leader failures and backup verification.
  [Blood tests](src/objects/rename_tests.blood) reconstructed three interrupted
  rename states and checked the surviving key, usage and pending rows.
- [x] Move bucket permissions, scoped keys, policy validation, storage
  defaults and lifecycle validation into [direct Blood tests](src/buckets/bucket_controls_tests.blood).
  The permission tests check GET, PUT and supported DELETE actions across
  16 bucket settings. Signed integration tests cover
  policy persistence, presigned POST, multipart completion and maintenance.
- [x] Exercise ACL storage and all 12 combinations of ownership mode and
  ACL blocks in [direct Blood tests](src/auth/visibility_tests.blood). Run
  `blood test -k public` without starting a server. Keep signed requests,
  migration and failover checks in the integration suites.
- [x] Change visibility without rewriting payloads on `main`. In a local
  [4 GiB + 17 byte test](tests/large_test.py), ten signed ACL changes
  averaged 4.08 ms (8.82 ms maximum). The grant used 515 bytes. The inode,
  size, mtime and ctime stayed unchanged. [Regression tests](tests/visibility_test.py)
  cover encrypted updates, stale grants and revocation of legacy grants.
  HA restored the encrypted public object and grant at commits 334 and 335.
- [x] Verify opt-in [Laravel public visibility](tests/php/test.php) with
  public uploads, `url()`, `getVisibility`, `setVisibility`, copy and a
  17 MiB multipart round trip. [Standalone tests](tests/visibility_test.py)
  cover scoped grants, ownership, Public Access Block, policy denies,
  and versions. [HA tests](tests/ha_test.py) verified leader
  loss, revocation, minority refusal, restart and encrypted restoration at
  commit 334.
- [x] Add the four [bucket inventory APIs](OPERATIONS.md#bucket-inventory)
  and scheduled gzip CSV delivery on `main`. [Blood tests](src/buckets/inventory_tests.blood)
  cover weekly scheduling, 300 catalog rows, revoked access and a recreated
  destination. [Signed tests](tests/inventory_test.py) verified 100+1 rules
  across restart, archived versions, delete markers, both MD5 checks and
  encrypted reports across two leader losses. A separate run exported 400
  long Unicode keys into two files and verified an empty prefix result.
- [x] Implement all four [object annotation operations](OPERATIONS.md#object-annotations)
  in Blood on `main`. [Direct tests](src/objects/annotations_tests.blood)
  cover separate permissions, the 1,000-name limit, UTF-8, version isolation
  and pagination. [Signed clients](tests/annotations_test.py) verified a
  1 MiB payload, restart, checksums, public ACL denial and cleanup.
  [Encrypted HA recovery](tests/chunk_recovery.py) preserved distinct notes
  on identical versions through an interrupted checkpoint and leader loss.
  Annotation deletion and promotion of the older version survived a second
  leader failure.
- [x] Add signed [bucket metrics configuration APIs](tests/bucket_metrics_test.py)
  on `main`. Verified pagination across restart, policy grants, rule
  replacement and filtered Prometheus counts across four workers.
- [x] Export received bytes, object download bytes and processing seconds
  per metrics rule on `main`. A range GET and full GET recorded eight
  bytes across two overlapping rules (eight per rule). KinD verified a
  five-byte PUT and GET after leader loss.
  [HA tests](tests/ha_test.py) verified failover, minority refusal, restart,
  deletion and rule restoration at commit 330.
- [x] Add signed [bucket storage class defaults](tests/default_class_test.py)
  on `main`. Verified COPY, PUT, browser POST, multipart initiation,
  explicit overrides and reset. [HA tests](tests/ha_test.py) covered leader
  loss, minority refusal, restart and restoration at commit 322.
  `INTELLIGENT_TIERING` records a class on the same volume.
- [x] Support the four [Intelligent-Tiering configuration APIs](OPERATIONS.md#intelligent-tiering-configurations)
  on `main`. [Blood tests](src/buckets/tiering_tests.blood) cover malformed
  replacements, filters and pagination. Signed boto3 tests listed 101
  rules across restart and retrieved a rule after leader loss.
- [x] Implement [GetPart](tests/get_part_test.py) on `main`. Verified signed
  and presigned reads, part-relative ranges, SHA-256, aborted uploads,
  sparse numbering and archived versions after restart. [Policy tests](tests/policy_test.py)
  require separate permission to read unfinished uploads. [HA tests](tests/ha_test.py)
  verified leader loss, minority refusal and encrypted reads by upload ID
  after restoring commit 320 on three fresh volumes.
- [x] Exercise [Laravel 12's S3 disk](tests/php/test.php) with Flysystem
  3.35.3. Verified streams, metadata, copies, moves, temporary uploads and
  downloads, directories, a 17 MiB multipart round trip and public ACL rejection.
- [x] Add [signed bucket replication rules](tests/bucket_replication_test.py).
  Verified standalone prefix matching, destination restrictions, priority,
  delete markers, retries and revocation. [HA tests](tests/ha_test.py)
  verified configuration failover, minority refusal, restart, removal and
  restoration at commit 305.
- [x] Add leader-only external replication on `main`. [HA tests](tests/ha_test.py)
  verified encrypted delivery after failover, per-destination receipts,
  minority refusal, overwrite coalescing, delete markers and revocation.
  The same run restored bucket rules at commit 320 on three fresh volumes.
- [x] Support [per-object website redirects](tests/site_test.py) on `main`.
  Verified signed PUT, COPY, browser POST, multipart replay and version reads.
  [HA tests](tests/ha_test.py) completed a multipart redirect on the next
  leader and recovered redirects and original bytes from commit 299 on
  three fresh volumes.
- [x] Store [S3 website configuration](tests/website_test.py) on `main`.
  Signed tests covered 50 ordered rules, rejected replacements, separate
  policy grants and bucket recreation. [HA tests](tests/ha_test.py) verified
  failover, minority refusal, restart, deletion and recovery of the rules
  from commit 287 on three fresh volumes.
- [x] Serve [static websites](tests/site_test.py) on an opt-in hostname.
  Verified index and error documents, redirects, ranges, explicit denies
  and revocation. [HA tests](tests/ha_test.py) served encrypted pages after
  leader loss and restore of commit 294, and refused minority reads.
- [x] Apply [local storage class transitions](tests/transitions_test.py) to
  current and noncurrent versions. Verified the 128 KiB threshold, encrypted
  multipart reads and legal holds. [HA tests](tests/ha_test.py) checked the
  class after leader loss, full restart and restore of commit 283 on three
  fresh volumes. All classes share the same disks.
- [x] Deliver [local queue notifications](tests/notifications_test.py) for object
  creation and removal. Verified filters, multipart retries, batch deletes
  and the [AWS CLI example](https://kool-dev.github.io/kooler/notifications/).
  [HA tests](tests/ha_test.py) verified leader loss, minority refusal, restart
  and fresh delivery after restoring the encrypted queue at commit 276.
- [x] Manage [scoped access keys](tests/keys_test.py) from the CLI and
  [browser console](tests/console_test.py). Verify read/write changes,
  filtered listings, revocation, HA leader loss and minority refusal.
  Restoring commit 264 on fresh volumes excluded the old credentials.
- [x] Verify [access log delivery](tests/logging_test.py), permission revocation,
  HA failover and recovery of encrypted records at commit 261.

- [x] Pass 284 [selected Ceph cases](tests/ceph.txt), including 39 Object Lock
  and 19 lifecycle cases. Verify JavaScript and Go SDKs, Laravel Flysystem,
  Terraform state locking and rclone with [client tests](tests/clients.py).
- [x] [Configure AES256 bucket defaults](tests/encryption_test.py). Verify
  encrypted staging, rejection of unsupported rules and SSE-C blocking.
  [HA tests](tests/ha_test.py) cover leader loss, minority refusal,
  encrypted writes after rule deletion and restoration at commit 253.
- [x] [Test bucket ownership controls](tests/ownership_test.py) and ACL
  enforcement. Added Ceph's ownership deletion case. Two Ceph cases
  require `private` object ACLs on new buckets; their response header and
  canned ACL checks now run locally under both ACL-compatible modes.
  [HA tests](tests/ha_test.py) verified failover, minority refusal,
  deletion across restart and `ObjectWriter` restoration at commit 248.
- [x] Report bucket policy status with [separate read permission](tests/policy_test.py).
  [Signed tests](tests/public_access_test.py) cover named grants, wildcard
  denials, missing policies and restored public grants. The [HA suite](tests/ha_test.py)
  verified leader loss, minority refusal, denial after restart and deletion.
- [x] [Configure bucket Public Access Block](tests/public_access_test.py).
  Seven upstream cases passed. [HA tests](tests/ha_test.py) verified
  enforcement after failover, minority refusal, deletion across restart
  and restoration of settings and enforcement at commit 242.
- [x] [Paginate ListBuckets](tests/buckets_test.py) with signed SDK requests,
  prefix and region filters. Resume after restart, deletion of the last
  returned bucket and [HA leader loss](tests/ha_test.py).
- [x] Support bucket CORS configuration and browser preflight. Test [private
  presigned URLs](tests/cors_test.py) locally. The [HA suite](tests/ha_test.py)
  verified failover, minority refusal, deletion across restart and preflight
  after restoring commit 235 on three fresh volumes. Three additional upstream
  presigned CORS cases assume public ACLs are enabled during setup.
- [x] Test bucket defaults, retention bypass permissions, legal holds and
  [standalone lifecycle expiration](tests/lifecycle_test.py).
- [x] Return full-object and composite checksums on multipart completion, GET
  and HEAD. [SDK tests](tests/checksum_test.py) cover seven combinations,
  bad checksums, retries and encrypted restarts. The HA suite also completes
  a restored upload and checks the composite SHA-256 value.
- [x] Serve paginated object attributes and individual parts. All 15 added
  upstream tests passed. Encrypted restart tests check seven checksum modes.
  The [HA restore test](tests/ha_test.py) reads both parts and validates
  their SHA-256 checksums from an archived generation after failover.
- [x] Publish the [operation matrix](COMPATIBILITY.md) and check it against all
  119 SDK operations with [a model comparison](tests/compatibility_test.py).
- [x] Add 40 upstream regression cases. Fix missing-key responses, bare ETags,
  request IDs and single, batch and version-specific delete conditions.
- [x] Add nine upstream cases and [signed SDK tests](tests/headers_test.py)
  for mixed validators, copy and destination owner checks, expiration dates,
  combined tag filters and unsatisfiable byte ranges.
- [x] Distinguish malformed `Content-MD5` from a payload mismatch on `main`.
  All 288 selected Ceph cases passed, including four digest cases.
  [Signed SDK tests](tests/headers_test.py) verified malformed SigV4 dates,
  clock skew in both directions and unchanged bytes after rejected overwrites.
- [ ] Track unsupported features explicitly, including AWS KMS, SSE-C and broader IAM.

## 3. Lightweight Blood implementation

- [x] On `main`, use the upload ID to locate a retained completion or
  `GetPart` version directly. [Three paired trials](benchmarks/README.md#multipart-completion-retries)
  at 1,024 versions reduced retry p95 from 8.04 to 4.56 ms standalone and
  39.24 to 32.52 ms in encrypted HA. Retried after six leader losses.
  Verified pending and retained uploads from `79e7ec1`, mixed pagination
  markers during aborts, and encrypted part reuse on both followers.
  All 120 Blood tests passed in debug and release.
- [x] [Profile 16-version retries](benchmarks/README.md#shallow-encrypted-ha-profile).
  With concurrent reads the two majority calls averaged 11.37 ms combined,
  lock wait 2.00 ms and the handler 0.18 ms across 400 requests.
- [x] On `main`, return verified read-only receipts under the first quorum
  check. In four paired trials with a competing GET, retry p95 fell from
  30.22 to 19.15 ms across separate tmpfs mounts and 45.53 to 30.17 ms
  on shared Btrfs. Whole-file and chunk replication both rejected a retry
  with 503 after a second voter failed. All 120 Blood tests passed.
- [ ] Verify on independent persistent volumes, including mixed hits and
  misses. The earlier 16-version regression (33.72 to 39.03 ms) included
  misses, which still follow the original path.
- [x] Export [Prometheus storage gauges](OPERATIONS.md#storage-usage) on
  `main`. Standalone tests covered empty objects, overwrites, archived
  versions, incomplete parts and restart. KinD verified live bytes across
  leader loss and refused a minority scrape during a 30-second partition.
  A catalog from `b891eb2` migrated with five live objects across three
  buckets. All 12 dashboard PromQL expressions parsed.
- [x] Return HTTP 503 on `main` when demotion interrupts a pending scrape
  before the leader replies. In KinD, both pending and fresh minority
  scrapes returned 503. The isolated voter stayed at commit 303 for 30
  seconds. After healing, live bytes matched the majority and all 23
  acknowledged versions survived a full restart.
- [x] Measure [standalone scrapes](benchmarks/README.md#prometheus-scrapes-on-main)
  at 100 and 5,000 buckets. At 5,000 buckets, SQL aggregation reduced
  median peak anonymous memory by 4,720 KiB. Continuous scraping raised
  PUT p95 from 1.937 ms without scrapes to 2.748 ms with totals.
- [ ] Test alert delivery during leader changes and low space on
  individual voter volumes.
- [x] Upgrade `main` to Blood 0.0.27 and pin all seven dependencies.
  Use service defaults for catalog queries and `std.sys.Random` for IDs
  and election timing. All 50 Blood tests passed in debug and release
  builds, along with 288 selected Ceph cases. Alternating 0.0.26 and
  0.0.27 builds on one encrypted volume preserved 12 versions. Mixed
  Raft quorums committed writes in both directions. KinD restored commit
  360 and the full-disk VM recovered 251 versions at commit 259.
- [x] Run standalone and three-voter Blood Raft from one executable and image.
  Verify a 4 GiB + 17 byte upload, replication, ETag and range reads.
- [x] Run [standalone and three-voter benchmarks](benchmarks/README.md).
  Three trials per mode measured idle and peak memory, CPU, image size,
  throughput and p95 latency. [Raw results](benchmarks/baseline.jsonl)
  cover 1 and 16 MiB objects at four concurrent requests.
- [x] [Profile HA writes](benchmarks/ha-writes.md) and reduce metadata flushes.
  Interleaved 1 MiB PUT p95 fell from 551 to 504 ms. Encrypted failover,
  replacement, restart and restore of commit 229 passed.
- [x] [Overlap follower transfers](benchmarks/ha-writes.md#concurrent-follower-replication)
  for current peers. Four interleaved trials per build measured 1 MiB PUT
  p95 at 510 ms serial and 247 ms concurrent. Test higher-term precedence
  in Blood and interrupt both transfers during a 128 MiB encrypted overwrite
  in Kubernetes. Verify minority refusal, leader change and recovery.
- [x] Set [HA regression limits](benchmarks/performance-checks.md) for
  16 and 128 MiB requests. A signed listing checked a million keys in
  68.33 seconds. Larger payloads still need qualification.
- [x] Move CRC64/NVME from C into Blood. Check the standard vector across
  chunks and compare multipart results with AWS Common Runtime.
- [x] Move the SQLite catalog to Blood's `bsqlite` on `main`. The standalone
  suite passed, including quotas, listings, replication and repair. The
  1,000-key HA test recovered interrupted replay and publication. The VM
  test recovered 125 versions and a delete marker. KinD restored commit
  359 on fresh volumes. The executable no longer links `libsqlite3`.
- [x] Move [external replication and repair](src/replication/transport.blood) to Blood on
  `main`. Removing libcurl reduced the local Docker image from 39,245,243
  to 30,659,936 bytes. A 64 MiB + 17 byte encrypted object round-tripped
  over HTTPS. Peak RSS was 16,764 KiB for the sender and 16,632 KiB for
  repair. The SigV4 test matches botocore. KinD verified leader loss,
  minority refusal, overwrite coalescing, delete markers and revocation.
- [x] Move worker startup, exit handling and shutdown deadlines to Blood.
  Graceful drain, stalled uploads and restart passed. Four native files
  remain, totaling 407 lines.
- [x] [Inventory the native bindings](website/guides/development.md#native-dependencies-on-main)
  and move [Raft framing and file streaming](src/cluster/peer_stream.blood) to Blood on
  `main`. Mixed quorums with `0802350` accepted writes in both directions
  and converged at commit 7. Tests covered empty objects, a 128 KiB file
  boundary and a 5 MiB + 17 byte payload. KinD restored commit 359 and
  the power-loss test recovered all 125 versions and the delete marker.
- [x] Move encrypted file layout, streaming, range reads and ETag input
  into [Blood](src/storage/encryption.blood) on `main`. OpenSSL still handles key
  derivation and AES-256-GCM. The previous build (`16ba9f8`) and this one
  both verified 14 encrypted objects written across the two builds. The
  [range test](tests/encryption_test.py) rejected a one-byte read from a
  block with a damaged tag. HTTPS replication and repair verified
  67,108,881 bytes. KinD restored encrypted history at commit 359. The
  encrypted VM recovered 125 versions and a delete marker at commit 131.
- [x] Move the [gateway relay and connection setup](src/server/sockets.blood) to
  Blood on `main`. KinD verified a signed 2 MiB + 17 byte upload through
  a follower with `100 Continue`, leader failover, 23 acknowledged
  versions after a 30-second partition and restore at commit 361.
- [x] Reduce gateway memory on `main`. In six [paired HA trials](benchmarks/README.md#ha-worker-memory)
  per build, median peak anonymous memory across all voters for 16 MiB
  PUTs fell from 70.32 MiB on `21005b4` to 49.98 MiB. KinD verified leader
  failover, 23 acknowledged versions after a 30-second partition and
  encrypted restore at commit 360.
- [x] Recover HA upload throughput on `main`. In six [interleaved rounds](benchmarks/ha-writes.md#large-uploads-and-follower-replay),
  16 MiB PUT throughput rose from 137.13 MiB/s on `9f7e13e` to 155.91 MiB/s.
  Median peak anonymous memory across three voters was 49.38 MiB, up
  1.20 MiB from `9f7e13e` and down 18.18 MiB from `21005b4`. KinD verified
  conditional refusal after staging, interrupted 128 MiB replication and
  encrypted restore at commit 362. Interrupted replay rebuilt the catalog
  and quota. The encrypted VM recovered 125 versions and a delete marker.
- [x] Move HTTP mirror I/O and TLS transfer loops into Blood on `main`.
  [Socket tests](src/replication/transport_tests.blood) cover split responses,
  chunk boundaries and premature EOF. HTTP and HTTPS retries preserved
  queued writes and rejected incomplete repairs. In [six paired HA rounds](benchmarks/README.md#socket-io-on-main)
  against `4e0617c`, median peak anonymous memory for 16 MiB PUTs was
  49.50 MiB across three voters, compared with 49.54 MiB previously.
  KinD verified all 23 acknowledged versions after a 30-second partition
  and restored encrypted history at commit 361.
- [ ] Profile the lower throughput observed in the socket I/O comparison:
  median 16 MiB PUT fell from 161.19 to 152.73 MiB/s.
- [x] Move environment parsing, TLS selection, child configuration, client
  deadlines and hard-link retries to Blood on `main`. Four native files
  remain, down from 407 to 365 lines. All 98 Blood tests passed. KinD
  verified 23 acknowledged versions after a 30-second partition, restored
  encrypted history at commit 360 and preserved both acknowledged versions
  through disk exhaustion and leader loss.
- [x] Profile [1 MiB standalone writes](benchmarks/README.md#standalone-catalog-writers-on-main)
  and queue concurrent catalog writers on `main`. Across six rounds of
  200 PUTs, median throughput reached 146.64 MiB/s versus 132.14 on
  `43d950c`. PUT p95 fell from 73.85 to 35.81 ms and p50 rose from
  23.00 to 26.07 ms. All 99 Blood tests passed. Four encrypted HA
  benchmark clusters converged at commit 28.
- [x] Return a final 503 after `100 Continue` on leader loss and drain
  rejected uploads on `main`. On `1b4d523` a pending PUT ended at EOF
  and 36 of 40 direct 128 KiB PUTs reset after the error. With the fix,
  all 40 closed cleanly. Three [KinD partitions](tests/ha_test.py) held
  minority commits at 304, 328 and 351. All 68 minority PUTs and 62
  DELETEs returned 503. All 68 acknowledged versions survived healing
  and a full cluster restart. Encrypted restore reached commit 409.
- [x] Reproduce a [QEMU setup 503](website/guides/development.md#guest-power-loss)
  on `main` by pausing both followers for 950 ms. No voter appended at
  either failure (commits 13 and 137). After quorum returned, one retry
  per setup preserved the expected checkpoint boundaries. Two ordinary
  runs needed no retries and verified 251 and 250 versions respectively.
  The injected run recovered 251 versions and a delete marker at commit 259.
- [x] Capture voter positions on a spontaneous setup 503. In the
  [79e7ec1 guest run](https://github.com/kool-dev/kooler/actions/runs/52781736465/job/163372091677),
  all three voters were at term 4, last index 138. Commits were 137, 138
  and 138. Leader 2 reported ready before the single retry of `checkpoint/139`.
- [x] Reproduce a second setup `503` on `e59386d` by stalling both
  followers twice. All three voters stayed in term 1 at last index 18,
  with commits 17, 17 and 18. The second PUT never appended. The original
  CI failure lacked a second state sample, so its exact cause remains unknown.
  On `main`, a single fresh heartbeat round handled four 950 ms pauses
  without a client retry. [QEMU](tests/power/power.py) recovered 250 versions
  and a delete marker at commit 258. In both encrypted replication modes,
  a longer isolation rejected PUT, GET and DELETE with `503`. All voters
  converged after healing and returned the last acknowledged bytes.
- [x] Compare standalone [Kooler, RustFS and SeaweedFS](benchmarks/README.md#standalone-s3-comparison).
  Three rounds verified 3,096 downloads plus warmups. Kooler used 9.2 MiB
  median peak anonymous memory. SeaweedFS handled 682 small PUTs/s to
  Kooler's 222. All 110 Blood tests passed in debug and release.
- [x] Upgrade `main` to Blood 0.0.28 and lock all seven dependencies.
  All 110 debug and release tests passed. Encrypted KinD verified 23
  acknowledged versions across a 30-second partition and restored commit
  374 on fresh PVCs. Interrupted 1,000-key replay rebuilt the catalog.
- [x] Pin v0.18.2 and all seven dependencies to Blood 0.0.30. All 125
  tests passed in debug and release builds. The shared
  [CI installer](tools/ci-blood.sh) verified the Linux amd64 archive, and
  a fresh checkout passed `blood --frozen check`. Version listing and
  lifecycle sorting now parse timestamps at most once per generation.
- [x] [Audit Linux process and shared-counter bindings](website/guides/development.md#native-dependencies-on-main).
  Move child waits, exit decoding, termination, polling, listener shutdown,
  SIGPIPE handling and monotonic time to Blood. Native code fell from 365
  to 319 lines. Seven pending uploads and an eighth worker reading metrics
  verified the shared count. Graceful drain and forced shutdown passed.
- [ ] Test the documented transfer and multipart limits on suitable storage.
  Publish the largest verified sizes and measured resource usage.

### Physical storage tiering

On `main`, [local tiers](OPERATIONS.md#local-storage-tiers) are optional.
Docker tests covered encrypted historical ranges, copies, verified HA
backups after leader loss, restore, mismatched mounts and offline cleanup.
HA placement requires one stopped voter at a time. Independent physical
disk and power-loss tests remain open.

At `9dab214`, a 2 MiB move exhausted a 1 MiB tmpfs. The hot object
retained its bytes and ETag. A smaller overwrite then moved successfully.
A separate SIGKILL during a 64 MiB copy left a partial file and the
complete hot generation. After restart, the original ETag and bytes
matched, a retry finished the move and deletion succeeded. Starting
without the paired cold mount failed.

With chunk replication enabled, both stopped followers retained the
encrypted multipart generation through `cluster-tier-gc`. Each usage
audit reported one object and 5,287,880 bytes at commit 6. After leader
loss, the new leader served the full object, part two and a range across
the part boundary. The same checks passed after restoring its verified
backup onto three fresh voters without cold mounts.

**Local disks first.** A server with a 1 TB SSD and an 8 TB HDD should
be able to keep recent uploads on the SSD, move inactive versions to the
HDD automatically and restore them without changing the application's S3 keys.

- [x] Let operators map hot storage to NVMe or SSD and cold storage to
  a separate HDD volume. Use lifecycle transitions and Intelligent-Tiering
  inactivity rules to schedule moves. Keep online classes readable from
  either disk. For archive classes, honor `RestoreObject` and restore expiry.
- [x] Copy one version at a time with bounded memory. Verify the destination
  checksum and sync the file and directory before switching the recorded
  location. Recheck the generation before switching. Reclaim the source
  only after the switch is durable and readers and backups have released it.
- [ ] Interrupt each migration step and restart. Test full, missing and
  corrupt disks, concurrent overwrites, deletes and restores. Preserve
  version IDs, ETags, encryption, retention and legal holds. Count temporary
  copies in physical disk usage without double-counting logical quota.
- [ ] Give each HA voter independent hot and cold volumes. Verify reads,
  repair, backup, restore and voter replacement across leader loss mid-move.
  Preserve quorum durability even when voters finish moving at different times.

#### Helm deployment for local tiers

The [chart](deploy/kooler/README.md) creates one data PVC per pod by
default. KinD tests verified provisioning and retention with two standalone
claims and six HA claims.
The three-worker KinD run at `9dab214` replaced `storage-0`, read both
versions through S3 and retained the same six claim UIDs after uninstall.

- [x] Add opt-in hot and cold `volumeClaimTemplates` to the StatefulSet.
  Give each tier its own size and `storageClassName`. Document an example
  with `1Ti` of SSD and `8Ti` of HDD **per pod**. Keep the backup claim
  separate. Reject shared writable data claims across voters.
- [ ] Test `helm template` and live installs for standalone (two data PVCs)
  and three-voter HA (six data PVCs). Verify both volumes can attach on the
  same node, including topology-aware provisioning and pod rescheduling.
  Refuse writes if a configured mount is missing. Alert on free space per PVC.
- [ ] Rehearse migration from one PVC using a verified backup. Account for
  immutable StatefulSet claim templates. Document claim retention, expansion,
  rollback and replacement of either disk. Verify object versions and usage
  after a Helm upgrade, pod restart and HA leader loss.

#### Remote archive after local tiers

- [ ] Add an optional S3-compatible archive destination. Verify encrypted
  transfers and checksums before reclaiming local bytes. Persist asynchronous
  migration and restore jobs across restart and failover. Test endpoint
  outages, credential rotation and retries. Document which copies must remain
  available for recovery before allowing operators to enable remote eviction.

## 4. HA and recovery

- [x] Pin `helixlog` v0.14.0 in v0.25.0. The [qualification runs](benchmarks/helix.md#release-qualification)
  verified 132 encrypted versions through upgrade, rollback and four
  crashes. All six leader fault tests passed, including failed payload
  syncs on both followers. The [30-minute workloads](https://github.com/kool-dev/kooler/actions/runs/53344125581)
  checked 2,996 standalone and 2,917 HA versions on the same storage
  code. The v0.14.0 pin produced an identical Linux executable locally.
- [x] Test [Helix follower catch-up](benchmarks/helix.md#helix-review-branch-versus-the-original-pin)
  in a temporary build. Replaying 24 entries took 24 state syncs instead
  of 48. Median restart through commit fell from 2.854 to 2.136 seconds
  over four alternating pairs. Helix v0.13.0 includes this change.
- [x] On `main`, use the Helix external log for elections, prefix checks
  and quorum decisions. The [v0.24.0 comparison](benchmarks/helix.md)
  covers an upgrade, rollback, four crash cycles and 116 verified
  encrypted versions. Both PUT sizes had lower median throughput on
  local Docker volumes.
- [x] On `main`, [the Docker drill](tests/ha_recovery.py) used
  `cluster-recovery` to detect interrupted replay, a cold rebuild and an
  unavailable voter. The voter caught up to commit 8 in 0.774 seconds from
  restart. Restoring the verified encrypted backup on three empty volumes
  took 4.721 seconds from shutdown through S3 checks and a write/read probe.
  All three saved keys matched, including the overwrite. The deleted key and
  one acknowledged write after the backup were absent. These are local timings.
- [x] Batch HA checkpoint inserts on `main` and commit every 8,192 objects.
  The [million-key test](benchmarks/README.md#ha-recovery-with-one-million-keys)
  reached readiness in 305.37 seconds cold and 2.49 seconds after SIGKILL.
  Both followers had one million rows and six bytes of usage before failover.
  A 100,000-key run also recovered interrupted replay and publication.
- [x] Read committed file lists in 256 KiB pages. Peak anonymous memory
  across three voters fell from 514.6 to 69.0 MiB in the
  [million-key run](benchmarks/README.md#ha-recovery-with-one-million-keys).
  Cold readiness took 305.20 seconds, failover 4.76 seconds and restart
  3.56 seconds. All three catalogs reached commit 8. A separate 5,000-key
  run recovered interrupted follower replay and an interrupted leader write.
- [x] Cut guest power during checkpoint creation and immediately after
  an acknowledged overwrite on `main`. [The QEMU test](tests/power/power.py)
  recovered two standalone versions and all 125 HA versions plus a delete
  marker. The isolated voter refused GET, PUT and DELETE at commit 128.
  All three voters reached commit 131 with 121 current keys, 65,659 bytes
  and no pending SQLite writes. Two runs passed on four virtual ext4 disks.
- [x] Persist each voter's applied position on `main`. In a second
  [million-key run](benchmarks/README.md#ha-recovery-with-one-million-keys),
  initial reconstruction took 322.54 seconds. After SIGKILL, three voters
  reused their catalogs and reached readiness in 3.30 seconds. The stale
  follower caught up from commit 6 to 8. A separate 1,000-key test
  interrupted both follower replay and leader publication. KinD verified
  recovery after a 30-second partition and restored commit 359.
- [x] Apply committed files to each follower's local SQLite catalog on
  `main`. The [million-key recovery benchmark](benchmarks/README.md#ha-recovery-with-one-million-keys)
  timed out during startup at 420 seconds on the old build. One-pass
  reconstruction reached readiness in 314.01 seconds. Warm failover took
  10.10 seconds. [KinD](tests/ha_test.py) verified 23 versions across
  partition and restart, then restored commit 359 on three fresh volumes.
- [x] Reproduce a 45-second replacement election timeout with controlled
  election timing. [Blood regressions](src/cluster/election_tests.blood) cover a paused
  leader, a lost ballot and a higher term. On `main`, the same replay
  elected the replacement in 6.39 seconds. Twelve local Docker failovers
  with normal timers took 3.50–5.01 seconds. Each recovered the last
  acknowledged write. These timings describe local runs only.
- [x] Exercise minority refusal, failover, rolling restart, lost PVC replacement
  and stale-volume rejection in the [Kubernetes suite](tests/ha_test.py).
- [x] Restore an encrypted online backup after concurrent writes and failover.
  The `0.9.0` test restored commit 157 on three fresh PVCs and enforced
  COMPLIANCE retention. Wrong digests and missing metadata were rejected.
- [x] Execute [HA lifecycle cleanup](deploy/kooler/README.md#ha-lifecycle-cleanup)
  through Raft. The [encrypted Kubernetes test](tests/ha_test.py) paused the
  leader after 15 of 50 markers. Its successor finished the scan. All three
  voters reached commit 205. After disabling the rules and restarting all
  pods, marker IDs, archived bytes, legal hold, COMPLIANCE retention and an
  unversioned deletion survived.
- [x] Verify [aged HA cleanup](tests/power/power.py) on encrypted ext4
  volumes. After 12 expirations at commit 359, the successor finished
  at 363. With scans disabled after reboot, all three voters applied
  the removal of 20 archived versions and 20 incomplete uploads. All
  28 surviving versions and four completed uploads matched byte for byte,
  including recent, out-of-prefix, legal hold and COMPLIANCE cases.
- [ ] Measure lifecycle latency and memory for large buckets and deep histories.
- [x] Isolate the leader in [KinD](tests/ha_test.py) on `main`. During
  30 seconds of writes, the minority refused PUT and DELETE and stayed at
  commit 302. All 23 acknowledged versions matched byte for byte after
  healing and a full cluster restart. Backup restoration reached commit 358.
- [x] Exhaust upload space on `main` using a 4 MiB [standalone Docker
  volume](tests/docker_test.py) and 8 MiB per HA voter, all on tmpfs.
  Both modes preserved the previous object and accepted a smaller write.
  Both encrypted HA versions survived leader isolation.
- [x] Fill [virtual ext4 disks](tests/power/power.py) during Raft log and
  checkpoint writes on `main`. Both followers stopped at 438,272 bytes
  and commit 131. The overwrite received no acknowledgement. Electing
  from the matching prefixes preserved all 125 versions and the delete
  marker. The leader then ran out of space building checkpoint 257.
  Its previous base stayed at 129. After restart and another overwrite,
  all 251 versions and the marker matched at commit 259. All three
  catalogs passed integrity and quota checks with no pending writes.
- [ ] Test prolonged partitions and physical power loss on deployment storage.
  Compare recovered versions and bytes against the acknowledged write history.
- [ ] Measure failover and restore times on real persistent volumes. Rehearse
  upgrade, rollback and disaster recovery using the published runbooks.
- [ ] Evaluate online voter replacement, rebalancing and live erasure coding
  against measured recovery needs and the cost to operate a small cluster.

### Large-object replication (proposal)

By default, the leader finishes receiving the upload before it replicates
the file. [Hard links](src/cluster/cluster_store.blood) avoid a second local payload
copy, and [bounded buffers](src/cluster/peer_stream.blood) keep memory use independent
of object size. Recovery can replay complete files from the log.

By default the [peer transport](src/cluster/peer_log.blood) handles file transfers while
other requests wait. The default transfer restarts at byte zero.
On `main`, [dedicated workers](OPERATIONS.md#resumable-ha-transfers)
can stage a large file and reuse multipart data on each voter.

- [x] [Measure large PUTs and multipart completion](benchmarks/ha-writes.md#resumable-transfers).
  Record file bytes sent, response delay, peak memory, gaps between
  leader contacts and concurrent HEAD latency.
- [x] Add opt-in resumable transfers in Blood. The [encrypted recovery
  test](tests/chunk_recovery.py) reused 36 MiB after follower loss and
  repaired a corrupt chunk. All three manifests matched, checkpoint 129
  retained the manifest and the object survived two leader failures,
  including one during an uncommitted overwrite.
- [x] Move the primary large file and committed delta retries to
  [Blood transfer workers](src/cluster/chunk_worker.blood). The
  [128 MiB comparison](benchmarks/ha-writes.md#transfer-workers) recorded
  zero file bytes on the coordinator for healthy PUTs and completions.
  Extra files and staging misses on new writes can still use the coordinator.
- [x] On `main`, [stream complete chunks](src/cluster/upload_stream.blood)
  during upload with `KOOLER_HA_CHUNKS=1`. Both followers held 20 MiB of
  encrypted data during a paused PUT. The recovery test damaged a chunk
  on each peer and killed one voter. All three manifests matched after
  repair. A bad digest left the prior generation intact. All 114 Blood
  tests passed in debug and release. In [six trials per build](benchmarks/ha-writes.md#streaming-during-upload),
  median 128 MiB PUT lock time fell from 348.5 to 227 ms. Multipart
  completion took longer and peak anonymous memory increased.
- [x] Commit a compact per-file manifest through Raft. Require the same majority
  of voters to verify and durably store **every** referenced chunk before
  they acknowledge the entry. Bind chunk order, lengths, checksums and
  encryption metadata to the object version. Return success only after
  commit. A new leader must have the committed bytes before serving.
- [x] Assemble multipart objects from selected local parts on followers.
  Completion traffic fell from 268,469,134 to 34,114 file and recipe bytes.
  The encrypted recovery test checked part replacement, retries, ETags,
  checksums, ranges and `GetPart` after leader loss. A concurrent abort
  and completion produced one winner whose result survived failover.
- [x] Move checkpoint and multi-file catch-up for committed entries with
  manifests to workers on serving leaders. The encrypted test interrupted
  checkpoint 129 and verified both manifests after restart.
- [x] Reduce PUT lock time and worker memory. In [six trials per build](benchmarks/ha-writes.md#publication-lock-and-worker-memory),
  median PUT lock time fell from 424.5 to 337 ms and peak anonymous memory
  fell about 23% for both PUT and completion.
- [x] Remove redundant plaintext part hashing on followers. [Median completion](benchmarks/ha-writes.md#multipart-verification)
  fell from 1,055 to 1,004 ms. A damaged part failed manifest verification.
- [x] Move large HA multipart assembly on the leader before publication.
  In [six trials per build](benchmarks/ha-writes.md#leader-assembly-before-publication),
  median lock time fell from 1,003 to 318 ms and total completion time
  rose from 1,009 to 1,035 ms. Encrypted races covered replacement, abort,
  destination conditions and retries in both transfer modes. All 115 Blood
  tests passed in debug and release, along with local S3 conformance and
  encrypted checkpoint recovery.
- [x] On `main`, overlap unencrypted follower assembly with the leader.
  Both followers prepared all six measured completions. A damaged copy
  was discarded. Median 128 MiB lock time fell from 305 to 285 ms but
  completion took longer. [Results](benchmarks/performance-checks.md#parallel-follower-assembly).
- [ ] Reduce total write latency. Move remaining
  staging misses, new multi-file writes and election-time transfers off Raft.
- [ ] Keep referenced chunks through compaction, backup, restore and voter
  replacement. Reclaim abandoned uploads without deleting bytes needed by
  versions, in-flight reads, pending entries or pinned backups.
- [ ] Repeat the baseline under slow links, disk exhaustion, partitions
  and power loss before and after commit. Verify that every acknowledged
  version survives, uncommitted bytes stay invisible and small requests
  keep making progress. Document upgrade and rollback before adoption.

## 5. Production decision

- [ ] Obtain independent security and consensus reviews. Resolve critical
  findings and add tests for each fix.
- [ ] Publish supported configurations, measured limits, backup requirements
  and remaining S3 differences in [operations](OPERATIONS.md).
- [ ] Qualify standalone and HA separately. Record the exact release, test
  results and unresolved risks before removing either pre-production warning.
