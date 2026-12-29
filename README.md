# Kooler

Kooler is a Linux S3-compatible storage server written in Blood. It streams object
data to local disk and supports optional asynchronous replication to another node.
It listens on `127.0.0.1:9000` and stores objects under `./data` by default.
This is a pre-production release. Review [operational limits](OPERATIONS.md)
before storing important data.

## Run

Install Blood 0.0.23, Clang 16+, and the OpenSSL development headers
(`libssl-dev` on Debian). A small C binding handles Linux process supervision,
socket timeouts, shared counters and streaming OpenSSL MD5 for S3 ETags.

```sh
blood pkg fetch
blood build --release -o kooler
export KOOLER_ACCESS_KEY=local
export KOOLER_SECRET_KEY="$(openssl rand -hex 32)"
./kooler serve
```

Keep the credentials for the client and future restarts. Use a dedicated, trusted
data directory with one server instance. The server requires both variables, and
that one identity has full access to every bucket.

Open [the console](http://127.0.0.1:9000/.kooler/) and enter those credentials.
It signs API requests with Web Crypto and keeps credentials in page memory.
Use `localhost`, `127.0.0.1`, or HTTPS. The console supports creating and
deleting buckets, listing and filtering keys, uploading, downloading and deleting
files. Downloads in the browser use a Blob; use an SDK for large transfers.

For Docker, export the same credentials and run `make image` then `docker compose up`.
The local image uses the release binary and its Linux shared libraries. Compose
binds the host port to loopback, runs without root privileges and persists data
in the `objects` volume. `docker compose down` keeps the volume; `down -v` erases it.

Optional settings:

| Variable | Meaning |
| --- | --- |
| `KOOLER_DATA` | Storage directory, default `./data` |
| `KOOLER_PORT` | HTTP port, default `9000` |
| `KOOLER_BIND` | `127.0.0.1` or `0.0.0.0`. The Docker image uses `0.0.0.0` inside the container. |
| `KOOLER_UI` | Trusted console asset directory, default `./console`. Keep it separate from object storage. |
| `KOOLER_METRICS_TOKEN` | Optional bearer token for Prometheus; SigV4 authentication also works. |
| `KOOLER_DOMAIN` | Lowercase hostname without a port, e.g. `storage.test`, to accept `bucket.storage.test` in addition to path-style requests. Configure DNS separately. |
| `KOOLER_CORS_ORIGIN` | Single allowed browser origin, e.g. `http://localhost:5173`. Unset disables CORS. |

## Operations

```sh
./kooler health    # probe the running local server and its staging directory
./kooler stats     # count committed buckets, objects and payload bytes
./kooler verify    # read and verify each committed object; nonzero exit on error
```

`stats` and `verify` use `KOOLER_DATA` and hold a shared lock that delays writes.
See [OPERATIONS.md](OPERATIONS.md) for replication, monitoring and recovery.

## Use an existing S3 client

Configure the client with the same credentials, endpoint `http://127.0.0.1:9000`,
region `us-east-1`, Signature Version 4 and path-style addressing. In a shell
with the server credentials available:

```sh
export AWS_ACCESS_KEY_ID="$KOOLER_ACCESS_KEY"
export AWS_SECRET_ACCESS_KEY="$KOOLER_SECRET_KEY"
export AWS_DEFAULT_REGION=us-east-1
export AWS_ENDPOINT_URL_S3=http://127.0.0.1:9000
aws s3 mb s3://example
aws s3 cp README.md s3://example/docs/readme.md
aws s3 ls s3://example/ --recursive
aws s3 presign s3://example/docs/readme.md --expires-in 300
```

For a presigned upload, generate the URL on a trusted backend using boto3:

```python
import boto3
from botocore.config import Config

s3 = boto3.client("s3", endpoint_url="http://127.0.0.1:9000",
                  region_name="us-east-1", config=Config(
                      signature_version="s3v4", s3={"addressing_style": "path"}))
url = s3.generate_presigned_url("put_object", ExpiresIn=300,
    Params={"Bucket": "example", "Key": "uploads/photo.jpg", "ContentType": "image/jpeg"})
```

Send a `PUT` to that URL with `Content-Type: image/jpeg` and the raw bytes.
The HTTP method, host, path, query and signed headers must match. Treat the
URL as a bearer credential. URLs can be valid for up to seven days.

## Compatibility and limits

- Buckets: create, list, head, location, delete when empty.
- Objects: put, get, head, copy, delete, bulk delete, single byte ranges,
  ETags, `If-Match` and `If-None-Match` on ordinary object requests, user
  metadata, common content headers and signed download response overrides.
- Listings: ListObjects and ListObjectsV2 with prefix, delimiter, URL encoding,
  markers and continuation tokens. Each listing scans the bucket's metadata.
- Multipart: initiate, upload or replace parts, copy part ranges, paginate uploads and parts, complete
  and abort. Uploads survive restarts. Abort unfinished uploads to free disk space.
- Limits: **4 GiB minus one byte per streamed PUT**, **5 TiB per multipart
  object** in the implementation, 10,000 parts, 5 MiB minimum except the last.
  These are protocol limits, not tested capacity claims. Control bodies are
  buffered up to 4 MiB. HTTP chunked transfer is supported; AWS `aws-chunked`
  encoding, signed streaming payloads and trailing checksums are unsupported.
- Integrity: verifies Content-MD5, SHA-256, SHA-1, CRC32 and CRC32C request
  checksums. `x-kooler-sha256` reports the full stored payload digest on new
  objects. Composite S3 checksum responses and CRC64NVME are incomplete.
- One credential pair, plain HTTP, no IAM, native TLS, server-side encryption,
  versioning, lifecycle rules, object locks, presigned POST forms or cluster
  consensus. Error semantics, multipart listing filters and optional headers
  have partial S3 coverage. Blood's cryptography is pre-alpha and unaudited.

## Verify

```sh
make test          # Blood tests, AWS CLI v2, boto3 and system tests; needs uv
make js-test       # AWS SDK v3; needs Node 24+ and npm
make console-test  # Playwright; needs Chromium on PATH or installed by Playwright
make image
python3 tests/docker_test.py
```

The suite uses temporary storage, credentials and local ports. It exercises
concurrent writes, stale reads, a worker crash during overwrite, restart,
corruption detection, a 136 MiB multipart transfer, replica downtime and
client interoperability. The GitHub Actions workflow repeats these checks on Linux.
