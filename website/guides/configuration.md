# Configuration

On `main`, set `KOOLER_OWNER_ID` to a unique account ID for each deployment
if clients send `ExpectedBucketOwner` or `ExpectedSourceBucketOwner`. Use
the same value on all voters. By default, Kooler checks against the canonical
owner ID returned by `ListBuckets`, which is shared across installations.
The `0.9.0` image does not enforce these checks.

Pass these settings as environment variables. The image sets `KOOLER_DATA=/data`
and `KOOLER_UI=/console`. The defaults below apply to the standalone binary.

| Variable | Meaning |
| --- | --- |
| `KOOLER_DATA` | Storage directory, default `./data` |
| `KOOLER_PORT` | HTTP port, default `9000` |
| `KOOLER_BIND` | `127.0.0.1` or `0.0.0.0`. The Docker image uses `0.0.0.0` inside the container. |
| `KOOLER_UI` | Trusted console asset directory, default `./console`. Keep it separate from object storage. |
| `KOOLER_METRICS_TOKEN` | Optional bearer token for Prometheus; administrator SigV4 authentication also works. On `main`, add [bucket request metrics](OPERATIONS.md#bucket-request-metrics) by prefix. |
| `KOOLER_METRICS_BUCKETS` | On `main`, set to `1` to expose [live bytes and object counts](OPERATIONS.md#storage-usage) with bucket labels. Off by default. |
| `KOOLER_DOMAIN` | Lowercase hostname without a port, e.g. `storage.test`, to accept `bucket.storage.test` in addition to path-style requests. Configure DNS separately. |
| `KOOLER_WEBSITE` | On `main`, one [static website](/kooler/hosting/) as `hostname/bucket`. Disabled by default. Requires an explicit public read policy. |
| `KOOLER_CORS_ORIGIN` | Optional default browser origin, e.g. `http://localhost:5173`. On `main`, [bucket rules](#bucket-cors) take precedence. |
| `KOOLER_WORKERS` | Prefork processes, 1–128, default 8 |
| `KOOLER_TLS_CERT`, `KOOLER_TLS_KEY` | PEM chain and private key; set both to enable HTTPS |
| `KOOLER_SSE_KEY_FILE` | Path to 32 raw random bytes. Encrypts new payloads with AES-256-GCM. See [key handling and migration](OPERATIONS.md#payload-encryption). |
| `KOOLER_KMS_KEY_DIR` | On `main`, optional absolute directory for [local object keys](OPERATIONS.md#change-an-object-encryption-key). Requires `KOOLER_SSE_KEY_FILE`. Use the same files on all voters and recovery tools. |
| `KOOLER_BUCKET_QUOTA` | Maximum current payload bytes per bucket; zero disables |
| `KOOLER_MIN_FREE_BYTES` | Stop streamed uploads below this free-space threshold; zero disables |
| `KOOLER_AUDIT` | Set to `1` for JSON events on stderr for S3 dispatch, authentication denials and rejected bodies |
| `KOOLER_PEERS`, `KOOLER_WRITE_QUORUM` | Optional [standalone S3 mirrors](OPERATIONS.md#standalone-s3-mirrors). On `main`, [filtered peers](/kooler/replication/) require quorum 1. Leave both unset in cluster mode. |
| `KOOLER_PEER_CA` | PEM CA bundle for HTTPS replication and repair. The image uses `/etc/ssl/certs/ca-certificates.crt`. Include all required roots if you supply a custom bundle. |
| `KOOLER_HA_PEERS` | On `main`, optional [filtered peers](/kooler/replication/) for HA. Set the same JSON on every voter. Only the leader sends copies. |
| `KOOLER_HA_CHUNKS` | On `main`, set to `1` on all three upgraded voters for [resumable transfers and multipart reuse](OPERATIONS.md#resumable-ha-transfers). Requires private TCP 9003 between voters. Off by default. |

## Bucket CORS

On `main`, allow a web app to read objects using presigned URLs:

```sh
aws --endpoint-url http://localhost:9000 s3api put-bucket-cors \
  --bucket photos --cors-configuration \
  '{"CORSRules":[{"AllowedOrigins":["https://app.example.org"],"AllowedMethods":["GET","HEAD"],"ExposeHeaders":["ETag"]}]}'
```

Use `get-bucket-cors` to inspect the rules. `delete-bucket-cors` restores
`KOOLER_CORS_ORIGIN` if configured. Leave that variable unset to disable
cross-origin access by default. The first rule matching the origin, method
and every requested header applies. Clients still need S3 authorization.

## Operations

For a running Docker container, use `docker exec kooler /kooler health`.
With Compose, use `docker compose exec kooler /kooler health`. The standalone
examples below assume you have a local binary. Run offline recovery commands
with the server stopped. For HA, use the [cluster procedures](deploy/kooler/README.md#online-ha-backups).

```sh
./kooler health    # probe the running local server and its staging directory
./kooler stats     # count committed buckets, objects and payload bytes
./kooler verify    # read and verify each committed object; nonzero exit on error
./kooler repair    # offline recovery of current objects from trusted peers
./kooler user-add app example write 3600  # prints credentials; keep output private
./kooler user-list
./kooler user-remove app
./kooler backup /mnt/backups/kooler-001
./kooler split /mnt/backups/kooler-001 /disk-a/001 /disk-b/001 /disk-c/001
./kooler recover /disk-a/001 /disk-c/001 /mnt/backups/recovered
KOOLER_DATA=/mnt/new-store ./kooler restore /mnt/backups/kooler-001
./kooler maintain --once
```

`stats`, `verify`, backup and maintenance hold exclusive locks during their scans.
See [OPERATIONS.md](OPERATIONS.md) for replication, monitoring and recovery.
