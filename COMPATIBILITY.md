# S3 compatibility

This matrix covers `main` against the 119 S3 operations in botocore 1.45.9.
**Core** means the ordinary request works within the [documented limits](https://kool-dev.github.io/kooler/limits/).
**Partial** means the operation has a specific restriction listed below.
**No** means the API is unavailable. A successful request does not establish
support for every optional header. The same S3 handler serves standalone and
HA deployments.

The [roadmap](https://github.com/kool-dev/kooler/blob/main/ROADMAP.md#partial-operation-audit)
groups partial operations by client impact and AWS service dependencies.

## Client checks

Since v0.23.0, the [Linux client suite](https://github.com/kool-dev/kooler/blob/main/tools/ci-clients.sh)
runs these checks against a fresh standalone server. These versions passed
locally. Composer resolves the Laravel test dependencies for PHP 8.3.6
on Ubuntu 24.04. CI prints the installed AWS CLI version on each run.

| Client | Verified behavior |
| --- | --- |
| Laravel filesystem 12.78.0, Flysystem 3.36.0, AWS SDK for PHP 3.416.0 | Private and public objects, temporary URLs, streams, copies and multipart uploads |
| AWS CLI 2.37.9 | Multipart upload and download of a key with spaces and a plus sign |
| Terraform 1.14.3 | S3 state write, locking and readback |
| rclone 1.76.1 | Stream upload and readback |
| DuckDB 1.4.4 with httpfs | Parquet export, wildcard listing and filtered reads over 200,000 rows |
| restic 0.20.0 | Versioned repository, backup, full pack check, uncached restore and lock cleanup |

Since v0.24.0, a separate KinD test uses Velero 1.19.0 and the AWS plugin
1.15.0 to back up a namespace to Kooler. It deletes the namespace,
restores it and checks the original ConfigMap value. This covers
Kubernetes metadata only. Volume snapshots and file backups are untested.

**Using `ghcr.io/kool-dev/kooler:0.9.0`?** That release predates directory buckets, object encryption updates, bucket metadata reports, archive restores, bucket analytics, bucket ABAC, scheduled bucket inventories,
object annotations, Intelligent-Tiering configurations, opt-in public object reads, bucket metrics configurations, bucket storage class defaults, GetPart, bucket replication rules, bucket website configuration, lifecycle transitions, local queue notifications, bucket logging, bucket encryption writes, bucket ownership controls, GetBucketPolicyStatus, bucket Public Access Block, ListBuckets pagination, bucket CORS, GetObjectAttributes, numbered part reads, multipart checksum responses,
matching XML/header request IDs and the conditional write fixes below.
In particular, a stale condition can be ignored on version and batch deletes
in 0.9.0. Check the [storage upgrade notes](OPERATIONS.md#multipart-storage-upgrade)
before switching to a newer build.

## Buckets and listings

| Operation | Status | Behavior |
| --- | --- | --- |
| CreateBucket | Partial | Local namespace, including [directory buckets](OPERATIONS.md#directory-buckets) with a matching zone label. No regional placement. |
| HeadBucket | Core | Reports `us-east-1`. |
| ListBuckets | Core | Lexicographic order, prefix, `MaxBuckets` (1–10,000) and continuation tokens. Only `us-east-1` is served. |
| GetBucketLocation | Core | Empty location constraint for `us-east-1`. |
| DeleteBucket | Core | Requires an empty bucket. Discards pending uploads. |
| ListObjects | Core | Prefix, delimiter, marker, URL encoding and optional `RestoreStatus`. |
| ListObjectsV2 | Core | Continuation token, start-after, owner, prefix, delimiter and optional `RestoreStatus`. |
| ListObjectVersions | Core | Version and key markers, delete markers, delimiter, URL encoding and optional `RestoreStatus`. |
| GetBucketVersioning | Core | Returns current status. |
| PutBucketVersioning | Partial | Enable or suspend. No MFA Delete. Object Lock prevents suspension. |
| GetBucketTagging | Core | Returns the tag set or `NoSuchTagSet`. |
| PutBucketTagging | Core | Replaces up to 50 tags while ABAC is disabled. |
| DeleteBucketTagging | Core | Clears the tag set while ABAC is disabled. |
| GetBucketAbac | Core | Returns `Disabled` by default or `Enabled`. Requires `s3:GetBucketAbac`. |
| PutBucketAbac | Partial | Enables or disables [bucket tag conditions](OPERATIONS.md#bucket-tag-conditions) for named principals. No S3 Control tag APIs. |
| GetBucketCors | Core | Returns the ordered rules or `NoSuchCORSConfiguration`. |
| PutBucketCors | Core | Replaces up to 100 rules in 64 KiB of XML. First matching rule wins. |
| DeleteBucketCors | Core | Clears the rules and restores the optional server-wide origin. |
| GetBucketOwnershipControls | Core | One rule or `OwnershipControlsNotFoundError`. |
| PutBucketOwnershipControls | Partial | Stores all three modes. [One local account](OPERATIONS.md#bucket-ownership) owns every object; cross-account ownership transfers are unavailable. |
| DeleteBucketOwnershipControls | Core | Idempotent. Removes the rule and restores legacy private ACL behavior. |
| GetBucketAcl | Partial | Fixed private ownership. |
| PutBucketAcl | Partial | Accepts only the existing `private` canned ACL when enforcement is off. |
| GetBucketPolicy | Partial | Primary credentials only. |
| GetBucketPolicyStatus | Core | Reports `IsPublic` for the [supported policy grammar](OPERATIONS.md#bucket-policies). Missing policy returns `404 NoSuchBucketPolicy`. |
| PutBucketPolicy | Partial | Local principals, explicit denies, trailing wildcards, secure transport and bucket tag equality. Public `s3:GetObject` grants apply only to the [website host](https://kool-dev.github.io/kooler/hosting/). |
| DeleteBucketPolicy | Partial | Primary credentials only. |
| GetPublicAccessBlock | Core | Returns all four bucket settings or `NoSuchPublicAccessBlockConfiguration`. |
| PutPublicAccessBlock | Partial | Replaces all four flags. Either policy block disables website reads. Either ACL block disables [public object ACLs](OPERATIONS.md#public-object-reads). |
| DeletePublicAccessBlock | Core | Idempotent. Leaves the bucket private. |
| GetBucketEncryption | Core | Reports the bucket rule, inherited AES256 default or `ServerSideEncryptionConfigurationNotFoundError`. |
| PutBucketEncryption | Partial | One [AES256 rule](OPERATIONS.md#bucket-encryption-defaults) with a configured storage key. Supports blocking SSE-C. No KMS or S3 Bucket Keys. |
| DeleteBucketEncryption | Core | Idempotently restores the installation default. Encrypted stores continue encrypting new objects. |

## Objects and multipart uploads

Since v0.18.0, GET checks the stored payload before sending 200 or 206. If
verification fails, the client receives 500 `InternalError`. On `main`,
repeated plaintext ranges can verify just the blocks they touch after a
full checksum pass. A range can succeed despite damage elsewhere in the
object. Use a full GET or `verify` to check all bytes. Encrypted ranges authenticate the
records they touch. HEAD checks metadata only. A failed HA copy can
return 503 when the leader aborts publication.

On `main`, GET and HEAD return 404 when a delete marker is current. Request
the marker by version ID and both return 405 with `Last-Modified`. Both
cases include `x-amz-delete-marker: true` and `x-amz-version-id`. GET
returns `NoSuchKey` or `MethodNotAllowed` respectively. `CopyObject` and
`UploadPartCopy` return 404 for a deleted source and 400 for an explicitly
selected marker. To copy a previous version, supply its data version ID.

| Operation | Status | Behavior |
| --- | --- | --- |
| PutObject | Partial | Streaming, metadata, [website redirects](https://kool-dev.github.io/kooler/hosting/#redirect-one-object), checksums, conditional writes and local AES256. PUT, copy and multipart initiation accept [local storage classes](OPERATIONS.md#storage-class-transitions). No SSE-C or KMS. |
| GetObject | Partial | Full body, one range or numbered part, versions, conditions and signed overrides. Restore archived versions before reading, including either Intelligent-Tiering archive tier. Returns redirect metadata alongside the original bytes. |
| HeadObject | Partial | Metadata including `WebsiteRedirectLocation`, storage class, `ArchiveStatus`, pending restore status on `main` and active restore expiry, conditionals, range and part lengths. Errors have no XML body. |
| GetObjectAttributes | Partial | Selected size, ETag, storage class, checksum and paginated parts. Old multipart files lack the index. |
| CopyObject | Partial | Local source, version selection, metadata replacement, conditional source and destination. Creates one flat object. Redirects require an explicit destination value even with `COPY`. |
| DeleteObject | Core | Idempotent missing targets, version removal, delete markers and conditional deletes. |
| DeleteObjects | Core | Up to 1,000 keys. Conditions apply per entry. Quiet mode retains errors. |
| GetObjectAcl | Partial | Owner full control plus AllUsers READ for an enabled public object ACL. Supports version IDs. |
| PutObjectAcl | Partial | `private`, `bucket-owner-full-control` and opt-in `public-read`. [Per-version ACL updates](OPERATIONS.md#public-object-reads) leave payloads intact. No XML grants, public writes or group ACLs beyond AllUsers READ. |
| GetObjectTagging | Core | Current or specified version. |
| PutObjectTagging | Core | Replaces up to 10 tags. |
| DeleteObjectTagging | Core | Clears tags on the selected version. |
| PutObjectAnnotation | Partial | [UTF-8 annotations](OPERATIONS.md#object-annotations) up to 1 MiB, 1,000 per version. Local encryption only. Supports CRC32, CRC32C, CRC64NVME, SHA1 and SHA256. |
| GetObjectAnnotation | Core | Signed and presigned reads by name and version, with stored checksum and ETag. Missing names return `404 NoSuchAnnotation`. |
| ListObjectAnnotations | Core | Name prefix, page size and continuation tokens bound to the parent generation and prefix. |
| DeleteObjectAnnotation | Core | Idempotent by name on an existing version. Checks the parent ETag when supplied. |
| CreateMultipartUpload | Partial | Negotiates checksum algorithm and type. Records the website redirect for completion. Local encryption only. |
| UploadPart | Core | Replaceable parts, numbers 1–10,000. |
| UploadPartCopy | Core | Local object or version, source conditions and optional inclusive byte range. |
| ListParts | Core | Part-number marker, checksums and up to 1,000 parts per page. |
| ListMultipartUploads | Partial | Prefix, delimiter and paired markers. Deleting an older random upload ID can invalidate its marker. |
| CompleteMultipartUpload | Partial | Ordered parts, conditional writes and checksums. On `main`, [identical retries](OPERATIONS.md#retry-a-multipart-completion) can return a retained version after overwrite or deletion. New upload IDs support direct lookup. Older IDs can require a history scan. External write quorum above one requires the completed version to be current. |
| AbortMultipartUpload | Core | Removes pending parts. |
| GetPart | Partial | Signed `?part` reads by upload ID and part number, including ranges and retained versions. Completed uploads require consecutive numbering from 1 and the [new index](OPERATIONS.md#multipart-storage-upgrade). |

Browser POST uses SigV4 policies and a 4 MiB form limit. This HTML form
operation is outside the SDK list. See [POST tests](tests/post_test.py).

## Retention and lifecycle

| Operation | Status | Behavior |
| --- | --- | --- |
| GetObjectLockConfiguration | Core | Returns lock status and optional default rule. |
| PutObjectLockConfiguration | Partial | Requires versioning. Defaults use days or calendar years. |
| GetObjectLegalHold | Core | Reads hold status for a version. |
| PutObjectLegalHold | Core | Sets ON or OFF. Governance bypass cannot remove a hold. |
| GetObjectRetention | Core | Mode and expiration for the selected version. |
| PutObjectRetention | Partial | GOVERNANCE and COMPLIANCE. Bypass requires a signed header and permission. No compliance certification. |
| GetBucketLifecycle | Partial | Legacy view of the stored rule document. |
| PutBucketLifecycle | Partial | Legacy prefix rules share the lifecycle parser. |
| GetBucketLifecycleConfiguration | Core | Returns stored rules, including IDs assigned on PUT, and the default transition size mode. |
| PutBucketLifecycleConfiguration | Partial | Supports both minimum-size modes, generated IDs and combined prefix, tag and size filters. [Local class transitions](OPERATIONS.md#storage-class-transitions) include `INTELLIGENT_TIERING` for current and noncurrent versions. [HA cleanup](deploy/kooler/README.md#ha-lifecycle-cleanup) is opt-in. |
| DeleteBucketLifecycle | Core | Idempotent removal. |

## Other SDK operations

| Operation | Status | Area |
| --- | --- | --- |
| CreateBucketMetadataConfiguration | Partial | Enables [local metadata reports](OPERATIONS.md#bucket-metadata-reports). No S3 Tables delivery, Iceberg, IAM roles or KMS. |
| CreateBucketMetadataTableConfiguration | Partial | V1 journal only. The destination ARN and name identify a local report. |
| CreateSession | Partial | Five-minute `ReadOnly` or `ReadWrite` credentials for one [directory bucket](OPERATIONS.md#directory-buckets). Local policy and storage encryption apply. |
| DeleteBucketAnalyticsConfiguration | Core | Idempotent by ID. Delivered CSV files remain in the destination. |
| DeleteBucketIntelligentTieringConfiguration | Core | Idempotent removal by ID. |
| DeleteBucketInventoryConfiguration | Core | Idempotent by ID. Existing reports remain in the destination. |
| DeleteBucketMetadataConfiguration | Partial | Removes the local configuration and journal, including V1. |
| DeleteBucketMetadataTableConfiguration | Partial | Removes a V1 configuration and its local journal. |
| DeleteBucketMetricsConfiguration | Core | Idempotent removal by ID. |
| DeleteBucketReplication | Core | Idempotent removal. Leaves previously delivered objects in place. |
| DeleteBucketWebsite | Core | Idempotent removal. Leaves objects and access settings intact. |
| GetBucketAccelerateConfiguration | No | Transfer acceleration is unavailable. |
| GetBucketAnalyticsConfiguration | Core | Returns the saved filter and storage class analysis settings or `404 NoSuchConfiguration`. |
| GetBucketDefaultStorageClass | Core | Returns the configured class or `STANDARD` for a bucket without a setting. |
| GetBucketIntelligentTieringConfiguration | Core | Returns the saved configuration or `404 NoSuchConfiguration`. |
| GetBucketInventoryConfiguration | Core | Returns the saved schedule or `404 NoSuchConfiguration`. |
| GetBucketLogging | Core | Reads the destination, prefix and key format. |
| GetBucketMetadataConfiguration | Partial | Local namespace, table states and journal retention. No AWS-managed table ARNs. |
| GetBucketMetadataTableConfiguration | Partial | V1 destination and local status. The table ARN is synthetic. |
| GetBucketMetricsConfiguration | Core | Returns the saved rule or `404 NoSuchConfiguration`. |
| GetBucketNotification | Partial | The legacy SDK model represents one queue. Use `GetBucketNotificationConfiguration` for multiple rules. |
| GetBucketNotificationConfiguration | Core | Returns all saved queue configurations in order, including IDs, events and encoded prefix and suffix filters. An unconfigured bucket returns an empty configuration. |
| GetBucketReplication | Core | Returns the saved role and rules or `404 ReplicationConfigurationNotFoundError`. |
| GetBucketRequestPayment | No | See [upgrading older buckets](OPERATIONS.md#retired-s3-operations). |
| GetBucketWebsite | Core | Returns the saved configuration or `404 NoSuchWebsiteConfiguration`. |
| GetObjectTorrent | No | Download objects with `GetObject`. |
| ListBucketAnalyticsConfigurations | Core | Sorted by ID, 100 per page. Tokens are bound to the bucket and operation. |
| ListBucketIntelligentTieringConfigurations | Core | Sorted by ID, 100 per page. Continuation tokens are specific to the bucket and operation. |
| ListBucketInventoryConfigurations | Core | Sorted by ID, 100 per page. Tokens are bound to the source bucket and operation. |
| ListBucketMetricsConfigurations | Core | Up to 100 configurations per page, ordered by ID with a bucket-specific continuation token. |
| ListDirectoryBuckets | Partial | Scoped, sorted pages with signed cursors. Use `s3express` signing or specify `MaxDirectoryBuckets` (0–1,000) with `s3v4`. |
| PutBucketAccelerateConfiguration | No | Transfer acceleration is unavailable. |
| PutBucketAnalyticsConfiguration | Partial | [Daily storage class CSV](OPERATIONS.md#bucket-analytics) with prefix and tag filters. Separate local destination, one file per day. No access history, transition recommendations or cross-account delivery. |
| PutBucketDefaultStorageClass | Core | [New writes](OPERATIONS.md#bucket-default-storage-class) inherit `STANDARD` or `INTELLIGENT_TIERING`. Both start on hot storage. |
| PutBucketIntelligentTieringConfiguration | Core | [Maintenance scans](OPERATIONS.md#intelligent-tiering-configurations) apply Archive Access and Deep Archive Access rules to idle versions of at least 128 KiB. Supports prefix, tag and `And` filters. |
| PutBucketInventoryConfiguration | Partial | [Daily or weekly CSV reports](OPERATIONS.md#bucket-inventory) to a separate local bucket. Current or all versions, prefix filters and selected optional fields. No ORC, Parquet, KMS or cross-account delivery. |
| PutBucketLogging | Partial | [Access logs](OPERATIONS.md#bucket-access-logs) with simple or partitioned prefixes. No target ACL grants. |
| PutBucketMetricsConfiguration | Partial | [Prometheus request counts, transfer bytes and processing time](OPERATIONS.md#bucket-request-metrics) for a whole bucket or prefix. No CloudWatch, tag filters or access points. |
| PutBucketNotification | Partial | Legacy queue configuration with a Kooler destination. |
| PutBucketNotificationConfiguration | Partial | Up to 100 [local queue rules](https://kool-dev.github.io/kooler/notifications/) in 64 KiB with durable retries for creation, removal and restore events. On `main`, [lifecycle events](https://kool-dev.github.io/kooler/notifications/#track-lifecycle-changes) include `s3:LifecycleExpiration:*` and `s3:LifecycleTransition`. Rejects ambiguous filters. No AWS SQS, SNS, Lambda or EventBridge. |
| PutBucketReplication | Partial | [Prefix rules](https://kool-dev.github.io/kooler/replication/) on versioned buckets. Standalone and HA copy current keys to configured peers. No IAM role assumption, tag filters, version history or replication time control. |
| PutBucketRequestPayment | No | Use [Public Access Block](OPERATIONS.md#bucket-public-access-block) to restrict anonymous reads. |
| PutBucketWebsite | Partial | [Opt-in website host](https://kool-dev.github.io/kooler/hosting/) for one bucket. Index and error documents, redirect-all, up to 50 ordered rules and per-object 301 redirects. |
| RenameObject | Partial | Atomic within a directory bucket, with source and destination conditions. Rewrites the payload. Remembers the last 256 client tokens per bucket. |
| RestoreObject | Partial | [Local restores](OPERATIONS.md#restore-an-archived-object) for `GLACIER`, `DEEP_ARCHIVE` and Intelligent-Tiering (omit `Days`). Immediate by default. Durable jobs support [speed upgrades](OPERATIONS.md#speed-up-a-pending-restore), HEAD, `RestoreStatus` and restore notifications. Duplicate or slower requests return 409. Deep archives reject `Expedited`. SELECT restores and offline retrieval are unavailable. |
| SelectObjectContent | No | S3 Select returns `501 NotImplemented`. Use `GetObject` and query the data in your client. |
| UpdateBucketMetadataAnnotationTableConfiguration | Partial | Enables or disables a local report of annotation names, sizes, ETags and timestamps by version. |
| UpdateBucketMetadataInventoryTableConfiguration | Partial | Enables or disables an on-demand report of versions and delete markers. |
| UpdateBucketMetadataJournalTableConfiguration | Partial | Changes local retention. Physical cleanup requires maintenance or HA expiry scans. |
| UpdateObjectEncryption | Partial | [Local key rotation](OPERATIONS.md#change-an-object-encryption-key) by KMS key ARN for an encrypted current or named version. Rewrites and verifies the generation. No AWS KMS, Bucket Keys or envelope rewrap. |
| WriteGetObjectResponse | No | Object Lambda and local response handoffs are unavailable. |

## Regression coverage and open cases

The [selected Ceph suite](tests/ceph.txt) runs against the standalone server.
Some upstream cases target Ceph extensions, including delete conditions on
size and modification time. AWS limits those headers to directory buckets.
Passing those cases does not imply support for directory buckets.

On `main`, a `Content-MD5` header must contain the standard Base64
encoding of 16 bytes. An empty or malformed value returns `400 InvalidDigest`.
If the digest is valid but the body differs, Kooler returns `400 BadDigest`.

For SigV4 requests signed with headers, a malformed `X-Amz-Date` returns
`403 AccessDenied`. A signing time more than 15 minutes ahead or behind
the server returns `403 RequestTimeTooSkewed`. For presigned URLs, a
malformed signing date or invalid lifetime returns
`400 AuthorizationQueryParametersError`. Expired URLs return `403 AccessDenied`.

Since v0.25.0, presigned `PutObject` and `UploadPart` requests include
checksum query parameters in the signature but ignore them when checking
the body. This lets browsers upload files when the JavaScript SDK signed
the URL before it knew the body. To require a particular checksum, sign
the checksum as a header and send it with the upload. Kooler still checks
checksum headers and streaming trailers.

Presigned `PutObject` also stores signed `x-amz-meta-*` query values.
GET and HEAD return them as metadata headers. Invalid header names,
control characters and conflicting metadata fields return 400.
When the bucket CORS rule matches, browsers can read signature errors
and expired URL responses, including their 403 status.

| Area | Covered | Still missing or unverified |
| --- | --- | --- |
| Conditional reads | [GET, HEAD and copy precedence](tests/headers_test.py), weak validators, 304 metadata. On `main`, [quoted commas and repeated ETag fields](src/objects/conditions_tests.blood) for GET, HEAD, CopyObject and UploadPartCopy | Repeated date conditions |
| Conditional writes | Quoted and bare ETags, `*`, absent keys, delete markers, multipart completion | Competing conditional completions during leader loss |
| Conditional deletes | Current and explicit versions, size, time and ETag; [mixed quiet batches](tests/version_test.py) | Concurrent replacement during conditional batch deletes |
| Headers | Metadata, response overrides, matching request IDs, [expiration and owner checks](tests/headers_test.py) | Duplicate override headers and presigned owner checks across SDKs |
| Errors | [Signing dates and Content-MD5](tests/headers_test.py), missing key with `If-Match` returns 404; stale values return 412; per-entry batch errors; `Content-Range` on 416 | XML messages for less common codes |
| Pagination | [Paired upload markers](tests/system_test.py), grouped keys, [part attributes](tests/checksum_test.py) | Listing during concurrent abort and completion with mixed legacy IDs |

Run `make test` for the SDK and matrix checks. To run Ceph, set `S3_TESTS`
to the checkout pinned in [CI](.github/workflows/conformance.yml), then run
`uv run --with boto3 python tests/clients.py ceph`.
