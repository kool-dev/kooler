# Operating Kooler

## Single node

Use a dedicated local Linux filesystem supporting `flock`, `fsync` and atomic
rename. Never share a data directory between nodes, mount new filesystems
inside it, or allow untrusted users to create symlinks there. One supervisor
holds `.owner`. It starts eight workers and exits with an error if a worker
dies unexpectedly. Run under a supervisor with restart on failure. Compose
includes a restart policy. On SIGTERM workers stop accepting requests and
finish active transfers; allow enough time for your largest copy or assembly.

Uploads write to private `.staging` files. A worker validates the request
body, writes metadata, syncs the file, renames it and syncs the destination
directory. The server removes abandoned staging files on restart. An open
download keeps reading the same inode through overwrites and deletes.
Objects have a 16 KiB metadata area. Keys are mapped to SHA-256 filenames.
Existing v0.1 files remain readable. Verification uses MD5 for old single-part
objects; old multipart ETags cannot verify a whole file. Re-upload those from
a trusted copy to populate SHA-256.

The eight workers handle one HTTP/1.1 request per connection. A shared lock
allows concurrent readers. A global exclusive lock serializes mutations,
including multipart assembly and server-side copies. Large assemblies delay
other requests. List requests scan bucket metadata. Budget space for the old
object, all parts, and a complete new copy during assembly. There is no
automatic expiry of uploads, quota enforcement or metadata index.

## Exposure and monitoring

Keep the server on a private network. Terminate TLS at a trusted proxy,
preserve the exact `Host`, escaped path and query string for SigV4, and
disable request and response buffering for large objects. Configure connection
and request rate limits upstream. Exclude credentials, signatures and
presigned URLs from logs. Restrict `/.kooler/` to administrators. Anyone with
the console credentials has full data access.

`GET /.kooler/health` checks that a worker responds. `GET /.kooler/ready`
performs a staging write and sync. Both probes are unauthenticated. For
Prometheus, use an independent random `KOOLER_METRICS_TOKEN`:

```yaml
scrape_configs:
  - job_name: kooler
    metrics_path: /.kooler/metrics
    authorization:
      credentials_file: /run/secrets/kooler-metrics
    static_configs:
      - targets: ['127.0.0.1:9000']
```

Shared counters reset on restart. Monitor the rate of `kooler_http_5xx_total`
and `kooler_io_errors_total`, readiness, free space and inodes. I/O failures
can also reflect a client disconnect. `kooler_received_bytes_total` includes
control request bodies. `kooler_sent_object_bytes_total` counts file downloads.

## Replicate a bucket

Run a second server on a separate host and disk. Use separate keys and
private HTTPS endpoints. Run the optional Python replication worker on a
trusted host with `uv`, setting these environment variables from a secret
manager:

```sh
export KOOLER_SOURCE_URL=https://primary.example.test
export KOOLER_TARGET_URL=https://replica.example.test
# Also supply KOOLER_SOURCE_ACCESS_KEY, KOOLER_SOURCE_SECRET_KEY,
# KOOLER_TARGET_ACCESS_KEY and KOOLER_TARGET_SECRET_KEY.
uv run --with boto3 python tools/replicate.py example --interval 60
```

Omit `--interval` for one pass. Use a separate process per bucket and
destination. Run only one writer for each destination bucket. Each pass
compares the current keys, stored SHA-256, size and metadata, then transfers
changed objects through signed S3 calls. The worker verifies the digest
before publication and checks destination metadata afterward. Interrupted
passes retry on the next interval. Changes made during a pass can take
another pass to converge. The worker scans the bucket on every pass.

Destination-only keys are retained by default. **`--mirror` deletes them**;
use it only with a dedicated replica. It checks for a missing source key and
the continued existence of the source bucket before deleting. Deleting a
source bucket does not delete the replica bucket. Bucket settings, pending
multipart uploads, ETags and modification times are not replicated.

## Failure and recovery

Replication is asynchronous. A successful primary write can still be lost
if the primary fails before the next pass. No quorum, leader election,
automatic failover, erasure coding or split-brain protection is provided.

1. Stop replication and fence the old primary from all writers. Confirm
   that it cannot accept writes before promoting another node.
2. Run `kooler verify` on the replica. Compare the inventory with the last
   successful replication pass and an independent backup. Verification
   checks existing payloads; it cannot detect a missing object by itself.
3. Update client endpoints and credentials. Regenerate presigned URLs
   because they include the old host.
4. Rebuild the old primary from the new authority into a clean directory.
   Verify it before configuring replication in the new direction.

Maintain separate versioned backups. Quiesce writes and snapshot the whole
data filesystem, or stop the server before copying it. Restore to a new
directory and verify before changing endpoints. A mirrored accidental
deletion or a damaged object requires an independent backup.

## Release gates

Before production use, run workload-specific sustained load, disk-full and
power-loss tests on the target filesystem, exercise backup restoration,
measure recovery time and replica lag, and arrange independent security
review. The included tests cover process failure, byte corruption and
exhaustion of a 4 MiB Docker tmpfs. These tests do not establish the same
guarantees for your deployment.
