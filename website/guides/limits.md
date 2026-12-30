# Compatibility and limits

Check the [S3 operation matrix](COMPATIBILITY.md) for your client's API calls.
It covers `main`. The `0.9.0` image predates the multipart index, expanded
checksum responses and conditional delete fixes. **Do not rely on conditional
deletes in `0.9.0`.**

<details>
<summary>Storage limits, checksums, authentication and feature details</summary>

- Buckets: create, list, head, location, delete when empty. Recreating an
  existing owned bucket is idempotent. Deleting a bucket discards pending
  multipart uploads. [Public object reads](OPERATIONS.md#public-object-reads)
  require explicit bucket settings and an object `public-read` ACL.
  On `main`, new buckets use [BucketOwnerEnforced](OPERATIONS.md#bucket-ownership)
  and enable all four [Public Access Block settings](OPERATIONS.md#bucket-public-access-block).
  Omit upload ACLs or use `bucket-owner-full-control`.
- On `main`, [WriteGetObjectResponse](OPERATIONS.md#return-a-transformed-object)
  accepts one signed callback per local request. Each bucket can hold 32
  requests for five minutes, up to 64 MiB each outside the object quota.
  Run your own worker. AWS Lambda access points are unavailable.
- On `main`, [GetObjectTorrent](OPERATIONS.md#download-a-torrent-file)
  accepts the current object in a general purpose bucket, from 1 byte
  to less than 5 GiB. Use a separate client to seed the torrent.
- On `main`, [directory buckets](OPERATIONS.md#directory-buckets) use
  local storage and five-minute sessions. The zone label has no placement
  effect. Atomic rename rewrites the full object and retains 256 retry
  tokens per bucket. Versioning and Object Lock are unavailable.
- On `main`, [bucket acceleration](OPERATIONS.md#bucket-acceleration)
  stores the S3 configuration only. Keep SDK acceleration off. Kooler
  has no accelerated endpoint or edge network.
- On `main`, [website configuration](OPERATIONS.md#bucket-website-configuration)
  stores index and error document names and redirect rules. [Serving the
  site](/kooler/hosting/) requires a separate hostname and public read grant.
- Objects: put, get, head, copy, delete, bulk delete, single byte ranges,
  ETags, conditional reads by date, `If-Match` and `If-None-Match` on ordinary object requests, user
  metadata, common content headers and signed download response overrides.
- On `main`, `ListBuckets` accepts `Prefix`, `MaxBuckets`, `ContinuationToken`
  and `BucketRegion` (`us-east-1`). With any of these parameters, the default
  page size is 10,000. Without them the response includes all buckets. Keep
  the same prefix when resuming. Rotating `KOOLER_SECRET_KEY` invalidates
  outstanding bucket tokens. Each page scans the bucket directory.
- Listings: ListObjects and ListObjectsV2 with prefix, delimiter, URL encoding,
  markers and continuation tokens. SQLite indexes current keys. Version and
  multipart upload listings scan the filesystem and support prefix, delimiter,
  URL encoding and paired pagination markers.
- On `main`, [S3 Select](OPERATIONS.md#query-an-object) reads UTF-8 CSV
  or JSON. The request XML limit is 64 KiB. Queries allow 1,024 tokens,
  64 projected columns or [aggregates](OPERATIONS.md#calculate-aggregates),
  16 predicates and 16 levels of parentheses in `WHERE`. Each
  [null test](OPERATIONS.md#filter-null-values) counts as one predicate.
  Numeric aggregates
  use signed 64-bit integers or double precision. Input and output records are
  limited to 1 MiB each, CSV to 4,096 fields and JSON to 64 nesting levels.
  Each element of a streamed JSON array counts as a separate record.
  Gzip and BZIP2 input have a 1 GiB decoded limit per query, including
  concatenated BZIP2 streams. Legacy randomized blocks are unsupported.
  [ScanRange](OPERATIONS.md#split-a-select-query-by-byte-range)
  requires uncompressed JSON Lines or CSV with multiline fields disabled.
- On `main`, [metadata reports](OPERATIONS.md#bucket-metadata-reports)
  use one configuration per bucket. Journal retention starts at seven
  days or can run indefinitely. Reports use local JSON Lines. AWS S3
  Tables, Iceberg delivery, KMS and IAM roles are unavailable.
- On `main`, [bucket inventory](OPERATIONS.md#bucket-inventory) supports
  1,000 configurations per bucket and 100 per list page. IDs use 1–64
  ASCII letters, digits, dots, underscores or hyphens. Daily or weekly
  reports use gzip CSV and a separate local destination bucket.
- On `main`, [bucket analytics](OPERATIONS.md#bucket-analytics) has its
  own limit of 1,000 configurations per bucket, with the same ID and
  pagination limits as inventory. Filters accept a prefix, one object tag
  or an `And` with at least two terms and up to 10 distinct tag keys.
  Daily CSV files cover current objects. Access history and transition
  recommendations are unavailable.
- On `main`, [object annotations](OPERATIONS.md#object-annotations) support
  1,000 named UTF-8 payloads per version. Each name takes 1–512 bytes and
  each payload takes 1 byte to 1 MiB. They use separate permissions and
  consume disk space outside the live object quota.
- Bucket and object tags, versioning, delete markers, bucket default retention,
  legal holds and per-version GOVERNANCE and COMPLIANCE retention. Standalone
  lifecycle maintenance supports prefix, tag and size filters, date and age
  expiration, noncurrent versions, orphan markers and incomplete uploads.
  On `main`, [HA cleanup](deploy/kooler/README.md#ha-lifecycle-cleanup) is
  opt-in with `haExpirySeconds`. The `0.9.0` HA image only stores rules.
  These features have partial S3 coverage and no compliance certification.
- SigV4 browser POST using primary or scoped credentials, exact and prefix conditions
  and content length ranges. The file must come last. The whole form must fit
  in 4 MiB; use presigned PUT or multipart for larger files.
- Multipart: initiate, upload or replace parts, copy part ranges, paginate uploads and parts, complete
  and abort. Uploads survive restarts. New upload IDs include initiation time
  so clients can abort uploads as they page through a key. For older random
  IDs, fetch the next page before aborting the upload used as its marker.
  On `main`, [retrying completion](OPERATIONS.md#retry-a-multipart-completion)
  with the same upload ID and exact body returns the completed version
  while it is retained. With external write quorum above one, this works
  only while that version is current.
  New upload IDs on `main` support direct lookup of retained versions.
  Earlier IDs can require a scan of the key's version history.
  On `main`, new multipart objects support GET and HEAD by `partNumber`.
  `GetPart` reads a part by upload ID before or after completion. Number
  parts consecutively from 1 to keep that ID usable after completion.
  Byte ranges are relative to the part. Grant `s3:GetObject` for unversioned
  reads or `s3:GetObjectVersion` for versioned reads. Unfinished uploads
  also require `s3:GetIncompleteUpload`.
  `GetObjectAttributes` returns selected ETag, size, storage class, checksum
  and paginated part details, including on retained versions. Review the
  [storage upgrade notes](OPERATIONS.md#multipart-storage-upgrade) before deployment.
- On `main`, `GLACIER` and `DEEP_ARCHIVE` use the same local capacity as
  `STANDARD`. [RestoreObject](OPERATIONS.md#restore-an-archived-object)
  opens a read window of 1–36,500 days, rounded up to UTC midnight.
  `KOOLER_RESTORE_SECONDS` sets the Standard delay to 1–86,400 seconds.
  Bulk doubles it and Expedited halves it. The default `0` keeps immediate
  access. [Speed upgrades](OPERATIONS.md#speed-up-a-pending-restore) preserve
  the requested days. Deep archives support Bulk and Standard only.
  [Local queues](/kooler/notifications/#wait-for-a-restore) support restore
  initiation, completion and expiry for ordinary restores. On `main`,
  [SELECT restores](OPERATIONS.md#query-an-archive) always run asynchronously
  on `GLACIER` and `DEEP_ARCHIVE`. Specify only `BucketName` and `Prefix`
  under `OutputLocation.S3`. No SELECT notifications or offline retrieval.
- Limits: fixed-length PUT and completed multipart objects up to **5 TiB**,
  10,000 parts, 5 GiB per fixed-length part, 5 MiB minimum except the last.
  HTTP `Transfer-Encoding: chunked` remains limited to 4 GiB minus one byte.
  These are protocol limits, not tested capacity claims. Control bodies are
  buffered up to 4 MiB. Supports HTTP chunked transfer, AWS `aws-chunked`
  encoding, signed streaming payloads and trailing checksums.
- Integrity: verifies Content-MD5, SHA-256, SHA-1, CRC32, CRC32C and CRC64NVME request
  checksums. `x-kooler-sha256` reports the full stored payload digest on new
  objects. On `main`, multipart completion supports FULL_OBJECT (CRC32,
  CRC32C, CRC64NVME) and COMPOSITE (CRC32, CRC32C, SHA1, SHA256).
  Full GET and HEAD return the stored checksum with `ChecksumMode=ENABLED`.
  Range reads omit the whole-object checksum. Objects completed before this
  feature retain their original metadata.
- Server-side encryption with a locally managed key and `AES256` responses.
  On `main`, [bucket encryption rules](OPERATIONS.md#bucket-encryption-defaults)
  can block SSE-C uploads. Deleting a rule keeps the storage key active.
  Bucket policies for authenticated principals support explicit denies, exact or
  trailing-wildcard resources, and secure transport conditions. On `main`,
  [bucket ABAC](OPERATIONS.md#bucket-tag-conditions) supports literal
  `StringEquals` comparisons for named principals. Disable ABAC to retag.
  On `main`, [UpdateObjectEncryption](OPERATIONS.md#change-an-object-encryption-key)
  maps KMS key ARNs to local key files. It rewrites the full generation.
  No AWS KMS, S3 Bucket Keys, SSE-C, general IAM, anonymous writes or live erasure coding.
  Automatic failover requires HA mode. Offline snapshots support 2+1
  erasure coding. Error semantics, multipart listing filters and optional headers
  have partial S3 coverage. Blood's cryptography is pre-alpha and unaudited.

</details>
