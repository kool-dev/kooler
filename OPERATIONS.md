# Operating Kooler

## Single node

Use a dedicated local filesystem supporting `flock`, stable file and
directory syncs and atomic
rename. Never share a data directory between nodes, mount new filesystems
inside it, or allow untrusted users to create symlinks there. One supervisor
holds `.owner`. It starts eight workers by default and exits with an error if a worker
dies unexpectedly. Run under a supervisor with restart on failure. Compose
includes a restart policy. On SIGTERM workers stop accepting requests and
drain active transfers for `KOOLER_SHUTDOWN_SECONDS` (default 30, range
1–86400). The supervisor kills remaining workers at the deadline and exits
nonzero. Set the container stop timeout above this value, allowing for
cleanup. After interruption, check the destination before retrying: a
write may have committed before the connection closed.

On `main`, [Apple Silicon standalone builds](https://kool-dev.github.io/kooler/development/#macos-on-apple-silicon)
require Homebrew OpenSSL. After a supervisor crash, restart `kooler serve`
with the same data directory and encryption settings. Check the interrupted
key before retrying. For HA, use Linux on all three voters.

Uploads write to private `.staging` files. A worker validates the request
body, writes metadata, syncs the file, renames it and syncs the destination
directory. The server removes abandoned staging files on restart. An open
download keeps reading the same inode through overwrites and deletes.
Objects have a 16 KiB metadata area. Keys are mapped to SHA-256 filenames.
Existing v0.1 files remain readable. Verification uses MD5 for old single-part
objects; old multipart ETags cannot verify a whole file. Re-upload those from
a trusted copy to populate SHA-256.

### Retry a multipart completion

If you lose the `CompleteMultipartUpload` response, retry with the same
bucket, key, upload ID and exact XML body. Keep the part order and ETag
quoting unchanged. Kooler checks any supplied checksum and object size again.

On `main`, a successful retry can identify a retained version even after
another writer overwrites the key or adds a delete marker. The response
identifies the completed upload. Use its `VersionId` to read those bytes.
A plain GET still selects the latest version. Retrying leaves live usage
unchanged and emits no second completion event.

After an unversioned overwrite or permanent removal of the completed
version, expect `404 NoSuchUpload`. With `KOOLER_WRITE_QUORUM` above one,
Kooler can only confirm the current version against external mirrors.
Check version history before starting another upload. A missing upload
alone cannot tell you whether the first completion succeeded.

### Multipart storage upgrade

On `main`, new multipart upload IDs begin with `m`. Treat IDs as opaque
and preserve the prefix. Kooler accepts pending uploads and retained
versions with older IDs. Upgrade all voters together before initiating
new uploads. Before a downgrade, complete or abort uploads with prefixed
IDs. Older servers cannot resume them or use those IDs for completion
retries and `GetPart`.

On `main` after 0.9.0, multipart completion appends the ordered part sizes,
ETags and available checksums to the object file. The index shares the object's
encryption settings. The header stores its byte length and SHA-256 digest.
`verify` checks the index separately. Object sizes and downloads exclude it.

Take a verified backup before upgrading. Older binaries cannot read new
indexed files. Stop writes and upgrade all HA voters together before resuming
traffic. To roll back, restore the pre-upgrade backup to fresh storage.
Older multipart objects still support full and range reads. `ObjectParts`
is absent and `partNumber` returns `NotImplemented` for those objects;
re-upload them as multipart to record boundaries.

`GetPart` takes the upload ID and part number. The new header retains the
ID for uploads completed with consecutive part numbers starting at 1.
Earlier indexes without ETags still support `GetObject` by part number.
`GetPart` returns `NoSuchUpload` for those completions and for sparse
completions. A new multipart upload records the missing information.
Only full-part reads return a stored checksum with `ChecksumMode=ENABLED`.

Raft and native backups preserve the index. External S3 mirrors
send a single PUT and flatten multipart objects. Repair from such a mirror
requires the original index to be intact locally. Restore from a native
backup if the index or the whole multipart file was lost.

### Worker and catalog behavior

Each worker handles one connection at a time, up to 100 requests with a
350 ms idle wait between requests. Bucket and key locks allow independent
writes; namespace changes and copies take a global lock. The SQLite WAL
catalog records intent before publication and indexes the current keys.
Restart after an interrupted catalog update to trigger recovery. Run
`kooler reindex` with the server stopped to rebuild from object files.
Preserve the database and WAL for the replication queue.

On `main`, Blood's `bsqlite` limits the active WAL to 262,144 frames
(1 GiB of page data with 4 KiB pages). A long-running reader can delay
checkpointing and cause writes to fail with `Error.ResourceLimit`. Close
external readers and restart Kooler. On `main`, HA checkpoint recovery
splits the catalog rebuild into transactions of up to 8,192 objects.
Standalone `reindex` still uses one transaction. If that transaction
exceeds the limit, restarting won't fix it. Keep the original data and
catalog intact.

Budget space for old versions, parts, staged copies, headers and indexes.
`KOOLER_BUCKET_QUOTA` counts current payload bytes only. `KOOLER_MIN_FREE_BYTES`
checks space during streamed writes; concurrent requests, assembly and copies
can still consume that space. Monitor filesystem usage separately.

## Payload encryption

Create a separate protected key file once, on a trusted host, outside the
storage directory. This example refuses to replace an existing key:

```sh
export KOOLER_SSE_KEY_FILE=/run/secrets/kooler-sse
(umask 077; set -C; openssl rand 32 > "$KOOLER_SSE_KEY_FILE")
```

Keep a durable recovery copy in your secret manager before using the key.
Mount the same 32 raw bytes for every process using this directory, including
backup, restore and replication. In Helm, set `encryptionSecret` to a Secret
whose `key` entry contains these bytes. All Raft voters need the same key.
Independent standalone S3 mirrors may use their own keys.
Always use HTTPS for replication: the sender decrypts and the destination
applies its own storage configuration. Require encryption on each node.

Enabling the key encrypts new payloads and staged uploads, including parts.
Headers and the SQLite catalog expose metadata, tags and object names;
use filesystem encryption to protect those too. `GetBucketEncryption`
reports the default for new objects. The server stores a key identifier in
`.sse-key-id` and refuses a missing or mismatched key on subsequent starts.
Snapshots include this identifier and ciphertext. **Losing the key loses the
data.** Never replace the live file or remove the identifier. You cannot
rotate the installation master key in place. On `main`, you can
[change an individual object's key](#change-an-object-encryption-key).

To migrate old payloads, take and verify an independent backup, stop all
Kooler processes sharing this directory, set the key path, then run
`kooler encrypt` followed by `kooler verify`. Migration checks and atomically
replaces each plaintext generation, including historical versions and staged
multipart parts. Allow space for the largest object plus authentication tags.
The command can resume after interruption. It cannot erase old blocks from
filesystem snapshots, free space or previous backups.

The on-disk format uses a random 32-byte salt and HMAC-SHA256 with the
master key to derive a per-file key. OpenSSL AES-256-GCM authenticates
64 KiB records independently using a 96-bit big-endian block index. A
separate reserved nonce authenticates the metadata. A corrupt record aborts
the read; clients must check that the entire response arrived. This format
still requires independent security review.

### Bucket encryption defaults

On `main`, configure the storage key above before using `PutBucketEncryption`.
This example sets the AES256 rule and denies uploads that request customer
keys. It uses an AWS CLI version with `BlockedEncryptionTypes` support.

```sh
aws --endpoint-url http://localhost:9000 s3api put-bucket-encryption \
  --bucket photos --server-side-encryption-configuration \
  '{"Rules":[{"ApplyServerSideEncryptionByDefault":{"SSEAlgorithm":"AES256"},"BlockedEncryptionTypes":{"EncryptionType":["SSE-C"]}}]}'
aws --endpoint-url http://localhost:9000 s3api get-bucket-encryption --bucket photos
```

GET requires `s3:GetEncryptionConfiguration`. PUT and DELETE require
`s3:PutEncryptionConfiguration`. Raft replicates the rule and backups
include it. A rule change affects new writes only. Deleting the rule
restores the server-wide AES256 default, including for future uploads.

Without a storage key, GET returns `404 ServerSideEncryptionConfigurationNotFoundError`
and PUT returns `501 NotImplemented`. Bucket defaults support only AES256.
Blocking SSE-C returns `403 AccessDenied` on customer-key uploads. Setting
the block to `NONE` leaves SSE-C unsupported (`501`).

### Change an object encryption key

On `main`, `UpdateObjectEncryption` lets you add a second, locally managed
key to an encrypted object or switch that version to another local key.
Kooler accepts the S3 `SSEKMS` request and reports `aws:kms` on HEAD and
GET. **The ARN identifies a local key.** Kooler never contacts AWS KMS,
checks AWS account ownership or evaluates KMS policies. S3 Bucket Keys
are unsupported.

Upgrade all servers and recovery tools before the first update. Older
binaries cannot read the new header. Keep `KOOLER_SSE_KEY_FILE` set and
point `KOOLER_KMS_KEY_DIR` at a trusted absolute directory outside the
store. Each key file contains 32 independent random bytes. Its name is
the lowercase SHA-256 hex digest of the exact ARN followed by `.key`.
For example, run this once in a private directory:

```python
import hashlib, os, secrets
from pathlib import Path

arn = "arn:aws:kms:us-east-1:123456789012:key/records-2026"
directory = Path(os.environ["KOOLER_KMS_KEY_DIR"])
path = directory / (hashlib.sha256(arn.encode()).hexdigest() + ".key")
with path.open("xb") as key:
    os.fchmod(key.fileno(), 0o600)
    key.write(secrets.token_bytes(32))
```

Distribute the **same bytes** to all voters, workers, maintenance jobs
and backup tools. Mount the directory read-only. Only trusted operators
should be able to change its contents or symlinks. Back up the keys
separately. Before updating an object, verify the new file is present
on every voter. A voter missing a key can fail replay or reads.

Grant `s3:UpdateObjectEncryption` on the object ARN. This permission
allows any key in the configured directory. Ordinary read/write keys
and bucket encryption permissions do not include it. With a signed
boto3 client and the `arn` above:

```python
item = {"Bucket": "example", "Key": "records/2026.csv"}
s3.update_object_encryption(
    **item, ObjectEncryption={"SSEKMS": {"KMSKeyArn": arn}}
)
print(s3.head_object(**item)["SSEKMSKeyId"])
```

Add `VersionId` to `item` to select a specific version. Use this for
retries if another writer might replace the current object. An update
preserves the version, ETag, modification time, checksums, tags, multipart
index and storage class. Archives remain subject to their restore windows.
The server rejects plaintext sources, active retention and legal holds.
Copies use the destination's encryption defaults.

Allow space for another complete generation. The rewrite holds the
object lock and, in HA, the publication lock. Kooler verifies the staged
file before renaming it and replicates the replacement in HA. Repeating
the same key verifies the existing file without rewriting it.

Never replace the bytes behind an ARN. For rotation, provision a new
ARN and update each version. Keep earlier keys for historical versions,
Raft recovery and backups. If a key is missing or incorrect, restore the
original file and run `kooler verify` on standalone storage or
`cluster-verify` on an HA backup before retrying. Generating a replacement
under the old name cannot recover the data.

## Access and maintenance

`kooler user-add ACCESS BUCKET read|write [TTL_SECONDS]` generates a random
secret. A TTL of 1–86400 also generates a required session token. Write access
includes read, delete and bulk delete. On `main`, use comma-separated bucket
names or `'*'` for all buckets. [Manage access keys](https://kool-dev.github.io/kooler/keys/)
in the console or with `user-set`, `user-list` and `user-remove`.
Protect `.users.json`, all Raft volumes and filesystem snapshots as plaintext
secrets. Reissue scoped credentials after restoring a Kooler backup.

Set both `KOOLER_TLS_CERT` and
`KOOLER_TLS_KEY` for TLS 1.2 or later. Restart after replacing certificates.
`KOOLER_AUDIT=1` logs status, bucket and hashed target and principal at dispatch,
including failed signatures and rejected bodies. Final transfer outcomes are
outside these events.

### Directory buckets

On `main`, use a directory bucket when an application needs to rename
an object atomically. The zone in `photos--use1-az1--x-s3` must match
the creation request. The zone and `EXPRESS_ONEZONE` storage class are
local labels. Your existing disks and replication settings determine
where the data lives. Keep using the same Kooler endpoint.

With boto3 1.45.9, create the bucket with explicit `s3v4` signing. This
avoids an automatic session request before the bucket exists. The example
uses the usual AWS credential environment variables:

```python
import boto3
from botocore.config import Config

bucket = "photos--use1-az1--x-s3"
s3 = boto3.client(
    "s3", endpoint_url="http://localhost:9000", region_name="us-east-1",
    config=Config(signature_version="s3v4", s3={"addressing_style": "path"}),
)
s3.create_bucket(Bucket=bucket, CreateBucketConfiguration={
    "Location": {"Type": "AvailabilityZone", "Name": "use1-az1"},
    "Bucket": {"Type": "Directory", "DataRedundancy": "SingleAvailabilityZone"},
})
print(s3.list_directory_buckets(MaxDirectoryBuckets=100)["Buckets"])
s3.put_object(Bucket=bucket, Key="incoming/photo.jpg", Body=b"example")
s3.rename_object(Bucket=bucket, RenameSource="incoming/photo.jpg",
                 Key="published/photo.jpg", DestinationIfNoneMatch="*")
```

`ListBuckets` excludes directory buckets. For `ListDirectoryBuckets`,
use the SDK's automatic `s3express` signing or pass `MaxDirectoryBuckets`
on every page. With ordinary `s3v4` signing, a bare `GET /` means
`ListBuckets`. The server checks `s3express:ListAllMyDirectoryBuckets`
and filters the result by `s3:ListBucket`. Reapply `user-set` to older
scoped keys if they need the new listing grant.

For automatic sessions after creation, omit `signature_version` in the
example client. Grant `s3express:CreateSession` on `arn:aws:s3:::<bucket>`
to a named principal with long-lived credentials. Sessions last five
minutes and cover one bucket. `ReadOnly` blocks writes. `ReadWrite` is
the default and retains the parent's data permissions. Sessions cannot
administer buckets or create more sessions. Kooler rechecks policy on
each request. Reserve access IDs of the form `KDS-` plus 32 characters
for session credentials. Use HTTPS outside local tests.

`RenameObject` requires the session grant, `s3:GetObject` and
`s3:DeleteObject` on the source, and `s3:PutObject` on the destination.
URL-encode the source key. A destination can be overwritten unless you
set a condition such as `DestinationIfNoneMatch="*"`. A failed condition
returns 412 and leaves both keys alone. Retry with the same `ClientToken`
and parameters. Each bucket remembers its last 256 successful tokens.
After that, check both names before retrying.

Allow space for another copy of the object. A rename holds the global
publication lock while rewriting and checking the payload. If a standalone
rename is interrupted and directory requests return 503, restore free space
and restart `kooler serve`. Keep `.rename` and `.rename-data` intact.
The server finishes the operation before accepting requests. Run
`kooler verify` before taking a new backup. HA recovers through Raft.

Directory buckets support ordinary object operations, multipart uploads,
listings and bucket policies. Versioning, Object Lock, public ACLs,
archive classes and most bucket configuration APIs are unavailable.
Upgrade all voters and recovery tools before creating a directory bucket.

### Bucket acceleration

On `main`, clients can save and read the S3 Transfer Acceleration setting.
**Keep using your normal Kooler endpoint even when the status is `Enabled`.**
The setting has no effect on routing or transfer speed. Kooler provides
no edge network or `s3-accelerate` endpoint. Leave the SDK option
`use_accelerate_endpoint` off.

For an existing bucket and a signed boto3 client:

```python
s3.put_bucket_accelerate_configuration(
    Bucket="example", AccelerateConfiguration={"Status": "Enabled"}
)
print(s3.get_bucket_accelerate_configuration(Bucket="example")["Status"])
s3.put_bucket_accelerate_configuration(
    Bucket="example", AccelerateConfiguration={"Status": "Suspended"}
)
```

GET omits `Status` until the first successful PUT. Use `Suspended` to
turn off a saved setting. Bucket names containing a period cannot use
`Enabled`. Deleting and recreating the bucket resets the setting.

Grant `s3:GetAccelerateConfiguration` to read the setting and
`s3:PutAccelerateConfiguration` to change it on the bucket ARN.
Ordinary read/write credentials include neither permission.

### Bucket request payment

On `main`, use the administrator key to read or change the payer. New
buckets use `BucketOwner`. Setting `Requester` makes every anonymous
website and public object GET and HEAD return 403, including redirects and error pages.
The website configuration and public policy stay in place.

```sh
aws s3api put-bucket-request-payment --bucket example \
  --request-payment-configuration Payer=Requester
aws s3api get-bucket-request-payment --bucket example
aws s3api put-bucket-request-payment --bucket example \
  --request-payment-configuration Payer=BucketOwner
```

Check the website policy before resetting to `BucketOwner`: the reset
can make the site public again immediately. Kooler has one account, so
authorized signed requests and presigned URLs still work without a payer
header. Kooler does not charge requesters or emit `x-amz-request-charged`.
Scoped keys cannot manage the setting, even with a bucket policy grant.

### Bucket website configuration

On `main`, you can keep a site's index, error document and redirect rules
with its bucket. To [serve the site](https://kool-dev.github.io/kooler/hosting/),
set `KOOLER_WEBSITE=hostname/bucket` and explicitly grant public reads.
The signed S3 endpoint continues to return objects by exact key.

With the [AWS CLI settings](https://kool-dev.github.io/kooler/clients/),
try this on a test bucket. Each PUT replaces the whole configuration.

```sh
aws s3 mb s3://site-example
aws s3api put-bucket-website --bucket site-example \
  --website-configuration '{"IndexDocument":{"Suffix":"index.html"},"ErrorDocument":{"Key":"errors/404.html"}}'
aws s3api get-bucket-website --bucket site-example
aws s3api delete-bucket-website --bucket site-example
```

Choose an `IndexDocument` with a suffix that contains no slash, or use
`RedirectAllRequestsTo` by itself. The index form accepts an optional
`ErrorDocument` and up to 50 ordered `RoutingRules`. The XML request must
fit in 64 KiB. Invalid updates leave the saved configuration intact.

Object read and write keys need separate bucket policy grants for
`s3:GetBucketWebsite`, `s3:PutBucketWebsite` and `s3:DeleteBucketWebsite`.
After deletion, GET returns `404 NoSuchWebsiteConfiguration`. Deleting
the settings again succeeds. Deleting the bucket also removes its settings.

On `main`, [per-object redirects](https://kool-dev.github.io/kooler/hosting/#redirect-one-object)
stay with each object version. If a page still redirects after a rule change,
check `WebsiteRedirectLocation` with a signed HEAD. Replace the object
without that field to remove the redirect. Check for cached 301 responses
and bucket routing rules before testing again.

### Bucket notifications

On `main`, [route create, delete and restore events to a separate bucket](https://kool-dev.github.io/kooler/notifications/).
Upgrade all voters before saving multiple rules. Older builds can read
only single-rule configurations. For a rollback, first replace the rules
with one queue or clear the configuration and let pending messages drain.

On `main`, search stderr for `notification pending` and the source request
ID. The filename ends in the zero-based rule index. Check destination quota,
free disk space and the configuring principal's current `s3:PutObject`
permission under `events/`. The server retries up to eight messages at a
time and waits three seconds between passes. A busy server can take longer.
The HA leader runs retries even with lifecycle scans disabled.

Pending messages use disk space until delivered. There is no retry limit.
They block deletion of the source bucket. Changing a rule leaves its
pending messages intact. Deleting the destination cancels deliveries to
that bucket identity. Look for `notification cancelled`, reconcile those
events against the source and reapply the rule for a replacement bucket.
If standalone returns 500 while saving messages, check whether the source
change took effect before repeating it. Restore free space and restart
to recover any outstanding intents. Leave `.intents` and `.events` intact.

### Bucket access logs

On `main`, create a separate destination bucket without Object Lock. Give
the configuring principal `s3:PutBucketLogging` on the source and
`s3:PutObject` on the destination prefix. Reading the setting requires
`s3:GetBucketLogging`. For example, with the AWS CLI pointed at Kooler:

```sh
aws s3 mb s3://access-logs
aws s3api put-bucket-logging --bucket example --bucket-logging-status \
  '{"LoggingEnabled":{"TargetBucket":"access-logs","TargetPrefix":"example/"}}'
aws s3 ls s3://example/
aws s3 ls s3://access-logs/example/
aws s3api put-bucket-logging --bucket example --bucket-logging-status '{}'
```

Each dispatched request writes one object synchronously under an exclusive
lock. In HA this requires a separate Raft commit. Budget for extra latency,
storage and object count. Delivery is best effort with no retry. Check stderr
for failures. Kooler rechecks the configuring principal's write access and
the destination creation time. Configure logging again after recreating the
destination.

Restrict access to logs: they include encoded key names, hashed principal,
request ID and response status. They omit query strings, headers, early
authentication and body failures, preflight, logging configuration calls
and final transfer outcomes. Use `KOOLER_AUDIT` for early denials.

### Bucket metadata reports

On `main`, use a signed boto3 client to start a journal and enable two
on-demand reports for an existing bucket:

```python
s3.create_bucket_metadata_configuration(
    Bucket="example",
    MetadataConfiguration={
        "JournalTableConfiguration": {
            "RecordExpiration": {"Expiration": "ENABLED", "Days": 30}
        },
        "InventoryTableConfiguration": {"ConfigurationState": "ENABLED"},
        "AnnotationTableConfiguration": {"ConfigurationState": "ENABLED"},
    },
)
print(s3.get_bucket_metadata_configuration(Bucket="example")
      ["GetBucketMetadataConfigurationResult"])
```

Run the CLI against a standalone store or a verified backup. Set
`KOOLER_DATA` to the directory containing the buckets and supply the
original `KOOLER_SSE_KEY_FILE` for encrypted stores. For HA, use a
`cluster-backup` export. A report locks the store until it finishes.
Use a snapshot for large buckets or slow output streams.

```sh
kooler metadata example journal
kooler metadata example inventory
kooler metadata example annotations
```

Each command writes one JSON object per line in filesystem order.
Protect the output like the source bucket. The CLI uses filesystem
access and can see every version regardless of S3 policy.

- `journal` starts at configuration time. It records S3 object creation
  and removal events, including copies, completed uploads and delete
  markers. Sort by `modified` for timestamps and use `id` to identify
  distinct events. Tag edits, lifecycle jobs and internal writes are
  outside its scope. On standalone, a crash or write error after object
  publication can leave a gap. Check the object before retrying a 500.
- `inventory` reads all stored versions and delete markers, including
  older objects. For scheduled CSV delivery, use [bucket inventory](#bucket-inventory).
- `annotations` lists each annotation's parent key and version, name,
  timestamp, size and ETag. The report excludes annotation payloads.

The journal accepts 7–2,147,483,647 whole days. To keep all records,
set `Expiration` to `DISABLED` and omit `Days`. Reports hide expired
rows immediately. Run `kooler maintain --once` or set
`KOOLER_HA_EXPIRY_SECONDS` to remove them from disk. Increasing retention
can reveal rows that haven't been removed yet. Encrypted stores use
16 KiB per journal event per replica, outside the live object quota.
The header stays readable on disk and carries an authentication tag.

Grant `s3:CreateBucketMetadataTableConfiguration`,
`s3:GetBucketMetadataTableConfiguration` or
`s3:DeleteBucketMetadataTableConfiguration` on the bucket ARN for
either API version. V2 updates require the corresponding
`s3:UpdateBucketMetadataJournalTableConfiguration`,
`s3:UpdateBucketMetadataInventoryTableConfiguration` or
`s3:UpdateBucketMetadataAnnotationTableConfiguration` action.
**Deleting the configuration removes its journal.** Export any history
you need first. Object versions and annotations stay in place.

Kooler accepts one configuration per bucket. The legacy V1 API stores
the destination ARN and table name as local identifiers and supports
only the journal. `ACTIVE` refers to the local report. Kooler sends
no data to AWS and creates no Iceberg tables. It rejects IAM roles,
KMS settings and explicit `AES256` on plaintext stores.

### Bucket analytics

On `main`, use storage class analysis to see how much space current
objects occupy by storage class and age. Upgrade every voter first.
Create `example` and `reports` on the same deployment, then use a signed
boto3 client:

```python
rule = {
    "Id": "photos",
    "Filter": {"Prefix": "photos/"},
    "StorageClassAnalysis": {"DataExport": {
        "OutputSchemaVersion": "V_1",
        "Destination": {"S3BucketDestination": {
            "Format": "CSV", "Bucket": "arn:aws:s3:::reports", "Prefix": "usage"
        }},
    }},
}
s3.put_bucket_analytics_configuration(
    Bucket="example", Id=rule["Id"], AnalyticsConfiguration=rule
)
print(s3.list_bucket_analytics_configurations(Bucket="example"))
```

Look in `reports` for `usage/example/photos/analytics/YYYY-MM-DD.csv`.
The first export is due immediately. The [inventory worker](#bucket-inventory)
checks for work about every 15 seconds when idle. It writes a new file
each UTC day and skips occupied keys. After downtime it exports only the
current day. A scan can include changes made while it runs.

Read the `ALL` row for each storage class to get the live object count
and `Storage_MB` (1 MB = 1,000,000 bytes). Age rows show storage for
objects of at least 128 KiB, grouped by UTC days since last modification.
Adding these rows to `ALL` would count those objects twice. Empty results
contain only the header. Traffic, access ratios and transition recommendations
stay blank because Kooler does not retain per-object access history.

Omit `Filter` for the whole bucket, use `Tag` for one object tag, or
use `And` to combine a prefix and tags. All terms must match. Omitting
`DataExport` saves the configuration without scheduling a report.
Deleting a configuration leaves existing reports intact.

Grant `s3:GetAnalyticsConfiguration` for GET and LIST and
`s3:PutAnalyticsConfiguration` for PUT and DELETE on the source bucket.
The installer also needs `s3:PutObject` on the destination prefix.
Keep both write grants active. The destination must be a different local
bucket with Object Lock off. Omit `BucketAccountId` or use the configured
owner ID. Reports use the deployment's payload encryption and consume
destination quota. If delivery stops, check permissions, disk space,
quota and the expected key. After recreating the destination, submit the
configuration again to authorize the new bucket.

### Bucket inventory

On `main`, Kooler can write a daily or weekly list of objects to a second
bucket on the same deployment. Upgrade every voter first. Create both
buckets, then use a signed boto3 client:

```python
rule = {
    "Id": "daily",
    "IsEnabled": True,
    "Schedule": {"Frequency": "Daily"},
    "IncludedObjectVersions": "Current",
    "Filter": {"Prefix": "photos/"},
    "OptionalFields": ["Size", "LastModifiedDate", "ETag"],
    "Destination": {"S3BucketDestination": {
        "Bucket": "arn:aws:s3:::reports", "Prefix": "inventory", "Format": "CSV"
    }},
}
s3.put_bucket_inventory_configuration(
    Bucket="example", Id=rule["Id"], InventoryConfiguration=rule
)
print(s3.list_bucket_inventory_configurations(Bucket="example"))
```

The first report is due immediately. Kooler checks for work about every
15 seconds when idle. Daily periods start at midnight UTC and weekly
periods start on Sunday UTC. After downtime, Kooler generates the current
period only. A scan can include changes made while it runs.

Look under `inventory/example/daily/YYYY-MM-DDT00-00Z/` for `manifest.json`
and `manifest.checksum`. Verify the manifest's MD5 against the checksum,
then use the keys, sizes and MD5 values in `files` to read the gzip CSV
objects. The CSV has no header. Read `fileSchema` for the column order
and URL-decode the keys. `All` adds version IDs, latest flags and delete
markers. Omit `Filter` to include every key.

Supported optional fields are `Size`, `LastModifiedDate`, `StorageClass`,
`ETag`, `IsMultipartUploaded`, `EncryptionStatus`, `ObjectLockRetainUntilDate`,
`ObjectLockMode`, `ObjectLockLegalHoldStatus`, `ChecksumAlgorithm` and
`ObjectOwner`. Use `Encryption: {"SSES3": {}}` in `S3BucketDestination`
to require a configured [storage key](#payload-encryption). Omit `AccountId`.
The destination must have Object Lock off. Reports count toward its quota.

Grant `s3:GetInventoryConfiguration` on the source bucket for GET and LIST,
and `s3:PutInventoryConfiguration` for PUT and DELETE. The installing key
also needs `s3:PutObject` on the destination report prefix. Keep both
write grants active through delivery. Restrict access to the reports:
they can disclose key names and metadata across the source bucket.

If a report is missing, check permissions, free space, quota and existing
manifest keys. Kooler skips occupied keys. If you recreate the destination,
submit the rule again to authorize the new bucket. After an interrupted
standalone write, check for an incomplete report before removing leftover
objects or choosing a fresh prefix. Deleting the rule stops future reports
and leaves delivered objects in place.

### Bucket ownership

On `main`, new buckets default to `BucketOwnerEnforced`. Omit the ACL on
uploads, copies and multipart initiation, or send `bucket-owner-full-control`.
An explicit `private` object ACL returns `400 AccessControlListNotSupported`.
For Laravel Flysystem, set `'options' => ['ACL' => 'bucket-owner-full-control']`
on the S3 disk. See the [Laravel setup](https://kool-dev.github.io/kooler/clients/#laravel)
and [adapter test](tests/php/test.php).

For clients that always send `private`, select `BucketOwnerPreferred` or
`ObjectWriter` at creation or update an existing bucket:

```sh
aws --endpoint-url http://localhost:9000 s3api put-bucket-ownership-controls \
  --bucket photos --ownership-controls '{"Rules":[{"ObjectOwnership":"BucketOwnerPreferred"}]}'
```

Kooler has one local account. Its access keys share a canonical owner, so
both modes keep the same owner and accept the same private object ACLs.
Public reads also require [explicit ACL settings](#public-object-reads).
The settings replicate through Raft and
survive backup and restore. Changing modes leaves existing payloads intact.

Reading the rule requires `s3:GetBucketOwnershipControls`. Setting or deleting
it requires `s3:PutBucketOwnershipControls`. Buckets created before this feature
and buckets whose rule was deleted accept private ACLs. Reading their rule
returns `404 OwnershipControlsNotFoundError`.

### Bucket Public Access Block

On `main`, new buckets start with all four settings enabled. Existing
buckets without a configuration return `NoSuchPublicAccessBlockConfiguration`.
To set all four on an existing bucket:

```sh
aws --endpoint-url http://localhost:9000 s3api put-public-access-block \
  --bucket photos --public-access-block-configuration \
  'BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true'
```

`get-public-access-block` requires `s3:GetBucketPublicAccessBlock`.
PUT and DELETE require `s3:PutBucketPublicAccessBlock`. Each PUT replaces
the configuration; omitted flags become false. HA replicates these settings
and includes them in backups.

`BlockPublicAcls` rejects public ACL requests with `403 AccessDenied`.
`BlockPublicPolicy` does the same for wildcard Allow statements. On `main`,
either `BlockPublicPolicy` or `RestrictPublicBuckets` stops website reads.
Deleting the block configuration also stops website reads. Keep both ACL
settings on for private buckets.

### Public object reads

On `main`, use a dedicated bucket for public assets. New buckets stay
private. To opt in, select `BucketOwnerPreferred` or `ObjectWriter` and
explicitly disable both `BlockPublicAcls` and `IgnorePublicAcls`. The
[Laravel example](https://kool-dev.github.io/kooler/clients/#public-files-in-laravel)
keeps both policy protections enabled.

Apply `public-read` on PUT, COPY, multipart initiation or `PutObjectAcl`.
Publishing requires `s3:PutObjectAcl` in addition to write access for an
upload. Kooler checks permission again at multipart completion. A new PUT
or COPY without a public ACL writes a private object. Signed browser POST
does not accept `public-read`.

Anyone with the bare object URL can GET or HEAD the current version,
including byte ranges. Query parameters, listing, older versions and ACL
operations require authentication. A matching wildcard policy deny or
Requester Pays blocks anonymous reads. The website hostname has its own
policy rules. A private ACL cannot override a website policy grant.

To revoke a URL, set the object's ACL to `private`. For an emergency
bucket-wide stop, enable either ACL block or restore `BucketOwnerEnforced`.
Those controls suppress stored grants. Reopening access can expose old
grants again, including after restoring a backup. Deleting the public
access block or ownership configuration also suppresses public ACLs.
Responses use `Cache-Control: no-store`; a request already streaming can
finish. On `main`, `PutObjectAcl` atomically replaces or removes a small
record under `.acls/`. The payload, version ID, ETag and multipart index
stay unchanged. HA replicates the ACL change without resending the object.

**Upgrade all voters together.** Keep `.acls/` with the bucket when moving
or restoring data. Older `main` builds stored public grants in the object
header. Removing the directory or running a binary that ignores it can
restore access to a previously public file whose grant you revoked.
For rollback, restore a complete pre-upgrade backup to fresh storage and
review public access before serving traffic.

### Return a transformed object

On `main`, an application can ask a worker to return a transformed
response for the current object. For example, a worker could redact
columns from a report. Kooler accepts the SDK's `WriteGetObjectResponse`
call. Your application starts the job and delivers the route and token
to the worker. Kooler has no AWS Lambda runtime or access points.

Use HTTPS and separate credentials for the reader and worker. Grant the
following actions on the source object ARN, such as
`arn:aws:s3:::example/reports/item`:

- The reader needs `s3:GetObject` and the local `s3:CreateObjectResponse`
  grant. Ordinary read keys lack the second grant.
- The worker needs `s3-object-lambda:WriteGetObjectResponse`. This grant
  alone gives no access to the source bytes. If the worker must read the
  source directly, grant `s3:GetObject` separately.

The reader signs two local requests with the `s3` service scope. This
example uses boto3 1.45.9, the usual AWS credential environment variables
and an existing `example/reports/item` object:

```python
import base64, hashlib, json
from urllib.request import Request, urlopen
import boto3
from botocore.auth import S3SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.config import Config

endpoint = "http://localhost:9000"
reader = boto3.Session()

def handoff(method, route=""):
    url = endpoint + "/example/reports/item?kooler-response=" + route
    request = AWSRequest(method, url, data=b"")
    creds = reader.get_credentials().get_frozen_credentials()
    S3SigV4Auth(creds, "s3", "us-east-1").add_auth(request)
    return urlopen(Request(url, headers=dict(request.headers), method=method),
                   timeout=30)

with handoff("POST") as response:
    job = json.load(response)

# Send job privately to the worker. In this local example the same
# administrator credentials perform both roles.
worker = boto3.client("s3", endpoint_url=endpoint, region_name="us-east-1",
                      config=Config(inject_host_prefix=False))
data = b"redacted report\n"
worker.write_get_object_response(
    RequestRoute=job["RequestRoute"], RequestToken=job["RequestToken"],
    Body=data, StatusCode=200, ContentType="text/plain",
    ChecksumSHA256=base64.b64encode(hashlib.sha256(data).digest()).decode(),
)
with handoff("GET", job["RequestRoute"]) as response:
    assert response.status == 200
    print(response.read().decode())
```

Keep the token out of logs and URLs. `inject_host_prefix=False` sends
the signed `POST /WriteGetObjectResponse` to your existing host. The
SDK signs it with the `s3-object-lambda` service scope. Provide a signed
SHA-256 payload digest or the `ChecksumSHA256` argument above. Kooler
also checks any supplied CRC32, CRC32C, CRC64NVME or SHA-1 checksum.

The initiating credential can read the result until `Expires` (Unix
seconds), five minutes after creation. A pending GET returns 202 with
`Retry-After: 1`. To wait up to ten seconds, append `&wait=10` before
signing the GET. Each waiting GET occupies a worker. Leave capacity for
callbacks or use the default immediate GET. Replacing or deleting the
source invalidates access. Restore archives before use. Directory
buckets, byte ranges and historical versions are unavailable.

For status 200 the worker can forward content type, disposition, encoding,
language, ETag, last-modified time, user metadata and the checksums above.
For 400, 403, 404, 500 or 503, send `ErrorCode`, an optional `ErrorMessage`
and an empty body. Unsupported forwarded headers return 400.

**Recovery:** An interrupted upload or failed checksum leaves the token
available until expiry. After a lost acknowledgement, GET the route first.
A successful callback consumes the token even when forwarding an error.
Concurrent or repeated submissions return 403. Standalone restarts and
HA failover preserve both pending and completed requests. Backups exclude
them. After restoring a backup, open a new request.

Each bucket allows 32 pending or completed requests, up to 64 MiB each.
A full bucket returns `429 SlowDown` on new requests. Allow up to 2 GiB
per bucket plus staging, headers and HA log space. These temporary files
are outside the live object quota. Expiry blocks reads immediately.
New requests, standalone maintenance and HA expiry scans remove expired
files. The original object and its listing stay unchanged.

### Download a torrent file

On `main`, `GetObjectTorrent` returns a trackerless BitTorrent v1 file.
Use a signed boto3 client with `s3:GetObject` on the current key:

```python
from pathlib import Path

result = s3.get_object_torrent(Bucket="example", Key="releases/kooler.tar.gz")
with result["Body"] as body:
    Path("kooler.tar.gz.torrent").write_bytes(body.read())
```

To distribute the object, load the torrent in a BitTorrent client with
a matching local copy of `kooler.tar.gz` and start seeding. Kooler
provides no tracker, peer service or HTTP web seed. The torrent contains
the filename, size and piece hashes. It contains no S3 credentials or
signed URLs. **Only seed data you intend to share.** Peers can redistribute
the bytes independently of S3 permissions and restore windows.

The object must be nonempty and smaller than 5 GiB. Restore archived
objects first. Directory buckets, version IDs and byte ranges are
unsupported. Kooler reads and verifies the entire object on each request,
so allow time for a full local read before the first response byte.
The torrent stays tied to those bytes after a replacement. Generate a new
one when the contents change.

### Query an object

On `main`, `SelectObjectContent` reads the current object with
`s3:GetObject` permission. Use a signed client. A public ACL alone
doesn't authorize a query. For a CSV file with a `name,qty` header:

```python
import sys

response = s3.select_object_content(
    Bucket="example",
    Key="orders.csv",
    ExpressionType="SQL",
    Expression="SELECT s.name, CAST(s.qty AS INT) AS qty FROM S3Object s "
               "WHERE CAST(s.qty AS INT) >= 10 LIMIT 100",
    InputSerialization={"CSV": {"FileHeaderInfo": "USE"}},
    OutputSerialization={"JSON": {}},
    RequestProgress={"Enabled": True},
)
complete = False
for event in response["Payload"]:
    if "Records" in event:
        sys.stdout.buffer.write(event["Records"]["Payload"])
    elif "Stats" in event:
        print(event["Stats"]["Details"], file=sys.stderr)
    elif "End" in event:
        complete = True
if not complete:
    raise RuntimeError("Incomplete Select result")
```

Treat `Records` as a byte stream. A query can fail after sending rows,
even with HTTP 200. Wait for `End` before accepting the result. If a
leader fails midstream, discard partial results and retry. A retry reads
the current generation, which may have changed.

Use `SELECT *`, a list of columns with optional `AS` aliases, or
[aggregates](#calculate-aggregates). `WHERE` supports comparisons (`=`, `!=`, `<>`, `<`, `<=`,
`>`, `>=`) against string, number or boolean literals. On `main`, combine
up to 16 comparisons or [null tests](#filter-null-values). `NOT` applies
to the next predicate or parenthesized group, then `AND` takes precedence
over `OR`. Parentheses can nest up to 16 levels deep.

For example, `WHERE s.name = 'tea' OR s.name = 'coffee' AND s.qty >= 10`
selects all tea orders and only coffee orders with at least 10 units.
To apply the minimum to both, use
`WHERE (s.name = 'tea' OR s.name = 'coffee') AND s.qty >= 10`.
Kooler skips comparisons once the result is known. A row that matches
both alternatives appears once. The same rules apply to [archive SELECT
jobs](#query-an-archive).

Use single quotes around strings and double quotes around field names
with spaces. Field names are case-sensitive. `CAST` supports `INT`,
`INTEGER`, `FLOAT` and `STRING`. Joins, `GROUP BY` and `ORDER BY`
are unavailable.

- **CSV:** Use `FileHeaderInfo: USE` for names, `IGNORE` to skip a header,
  or `NONE` for headerless input. With `IGNORE` or `NONE`, use `_1`, `_2`
  and so on. Input uses LF or CRLF, a single-byte field delimiter, double
  quotes and doubled quotes for escapes. Lines starting with `#` are
  comments by default. Set `AllowQuotedRecordDelimiter` for multiline fields.
- **JSON:** Use `{"JSON": {"Type": "LINES"}}` for one value per line.
  For `DOCUMENT`, use `FROM S3Object` for one value or `FROM S3Object[*] s`
  to stream a top-level array. Use an alias for nested paths like `s.user.id`.
- **Compression:** Set `CompressionType` alongside `CSV` or `JSON` in
  `InputSerialization`. Use `GZIP` for a [bucket inventory](#bucket-inventory)
  data file. On `main`, use `{"CSV": {}, "CompressionType": "BZIP2"}` for
  a headerless `.csv.bz2` file. Both formats also work with
  [archive SELECT jobs](#query-an-archive).

Kooler accepts BZIP2 levels 1–9 and concatenated streams. Legacy randomized
blocks are unsupported. The 1 GiB decoded limit applies across the entire
query, including all members. `MaxDecompressedSizeExceeded` means the
decoder reached that limit. Split the input into smaller objects and query
them separately. For `TruncatedInput`, check the compression setting and
verify the file with `bzip2 -t` before uploading it again.

`BytesScanned` counts source bytes read, `BytesProcessed` counts decoded
input consumed and `BytesReturned` counts result bytes before event
framing. `LIMIT` can stop a query before the end of the object.

#### Filter null values

On `main`, use `IS NULL` to find an explicit JSON `null`, a missing JSON
path or a missing field in a short CSV row. `IS NOT NULL` includes zero,
`false`, empty strings and the literal text `NULL`. An empty CSV cell is
an empty string. A column absent from a `USE` header still raises
`InvalidColumnName`.

An ordinary comparison with null has an unknown result. `NOT` leaves it
unknown, and `WHERE` returns only rows where the condition is true.
For example, `NOT (s.qty = 5)` excludes rows with no quantity. To keep
those rows, include them explicitly:

```sql
SELECT s.name FROM S3Object s WHERE s.qty IS NULL OR NOT (s.qty = 5)
```

Use `IS NULL` in place of `= NULL` and `IS NOT NULL` in place of `<> NULL`.
Kooler treats missing values as null and has no separate `IS MISSING` test.

#### Calculate aggregates

On `main`, replace the `Expression` in the `orders.csv` example with:

```sql
SELECT COUNT(*) AS orders, SUM(CAST(s.qty AS INT)) AS units,
       AVG(s.qty) AS mean, MIN(s.qty) AS smallest, MAX(s.qty) AS largest
FROM S3Object s WHERE s.name = 'tea'
```

For two tea orders with quantities 3 and 8, the JSON result is
`{"orders":2,"units":11,"mean":5.5,"smallest":3,"largest":8}`.
Without `AS`, JSON labels follow column position (`_1`, `_2`, and so on).
Use only aggregate expressions in the list. `DISTINCT` is unavailable.

`COUNT(*)` counts matching rows. `COUNT(field)` and the four numeric
functions skip missing and null values. If there are no values, counts
return zero and the numeric functions return JSON `null` or an empty CSV
field. Invalid numeric text, including an empty CSV field, can end the
stream with `CastFailed`. Filter it out with `WHERE` before aggregating.

Integer sums and extrema use signed 64-bit arithmetic. Fractional inputs,
`CAST(... AS FLOAT)` and averages use double precision. A running total
that exceeds its numeric range can end the stream with `IntegerOverflow`
or `FloatOverflow`. Use `CAST(... AS FLOAT)` for larger sums if rounding
is acceptable.

Kooler reads every matching record before emitting one result row.
`LIMIT 1` still scans the full input. `LIMIT 0` suppresses the result.
The same functions work in [archive SELECT jobs](#query-an-archive).

#### Split a Select query by byte range

On `main`, add `ScanRange={"Start": 0, "End": 1048575}` to the
`select_object_content` call above to query the first MiB. Start the next
request at `1048576`. Both offsets are zero-based and inclusive. A row
belongs to the range containing its **first byte**. Kooler finishes that
row even if it crosses the boundary. The next query skips the partial row.

`{"Start": 1048576}` reads from that offset through EOF.
`{"End": 1048576}` alone selects the last MiB. To scan just the first
byte, specify both `Start: 0` and `End: 0`.

Use uncompressed CSV with `AllowQuotedRecordDelimiter` disabled or JSON
Lines. CSV headers come from the beginning of the object for every range.
`BytesScanned` includes header reads, boundary checks and block read-ahead.
`BytesProcessed` counts bytes fed to the record parser in the selected
interval, including the rest of the last row. Each request applies its own
`LIMIT` and computes its own aggregates. To combine averages, divide the
combined sum by the combined `COUNT(field)`. Keep the key unchanged across
requests so all ranges read the same generation.

Empty or reversed ranges, compressed input, JSON documents and multiline CSV return
`400 InvalidRequest` when used with `ScanRange`. Archive SELECT restore
jobs do not accept ranges.

### Object annotations

On `main`, attach UTF-8 text to a specific object version without changing
the object's data, ETag or modification time. This example uses boto3
1.45.9 and an existing object:

```python
item = {"Bucket": "example", "Key": "photos/one.jpg"}
parent = s3.head_object(**item)
if "VersionId" in parent:
    item["VersionId"] = parent["VersionId"]
note = dict(**item, AnnotationName="review")
s3.put_object_annotation(
    **note, AnnotationPayload=b"approved", ObjectIfMatch=parent["ETag"]
)
print(s3.get_object_annotation(**note)["AnnotationPayload"].read().decode())
print(s3.list_object_annotations(**item, AnnotationPrefix="rev"))
s3.delete_object_annotation(**note, ObjectIfMatch=parent["ETag"])
```

Without `VersionId`, each request selects the current version. Two versions
can have the same ETag. Supply the version ID when you need the exact
generation. `ObjectIfMatch` checks the **parent** ETag. Replacing or deleting
an annotation is permanent, even in a versioned bucket. Kooler blocks
annotation changes on held or retained versions unless a governance bypass
applies. A delete marker hides the current object; you can still address
annotations on earlier versions by ID.

Grant `s3:PutObjectAnnotation`, `s3:GetObjectAnnotation`,
`s3:ListObjectAnnotations` and `s3:DeleteObjectAnnotation` separately
on the object ARN. A scoped read/write key or a public-read object ACL
alone gives no annotation access.

Names use 1–512 bytes of letters, ASCII digits, `_`, `.` or `-`. Prefixes
`aws` and `s3` are reserved regardless of case. Each version holds up to
1,000 annotations of 1 byte to 1 MiB each. To page through a list, set
`MaxAnnotationResults` to 1–1,000 and pass `NextContinuationToken` as
`ContinuationToken` with the same version and prefix.

Upgrade all voters before writing annotations. Keep `.annotations/` with
the bucket. Raft and backups preserve it. Object copies and external S3
mirrors omit annotations. Configure [payload encryption](#payload-encryption)
to encrypt them at rest. Budget disk space separately: live object quotas
and storage gauges exclude annotation bytes.

### Bucket policies

Use `put-bucket-policy`, `get-bucket-policy`, and `delete-bucket-policy` with
the primary credential. Only this credential manages policies, even when
a policy denies all data access. Example granting an existing user read
access while blocking insecure transport for everyone:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {"Effect":"Allow","Principal":{"AWS":"app"},"Action":"s3:GetObject","Resource":"arn:aws:s3:::example/docs/*"},
    {"Effect":"Deny","Principal":"*","Action":"s3:*","Resource":["arn:aws:s3:::example","arn:aws:s3:::example/*"],"Condition":{"Bool":{"aws:SecureTransport":"false"}}}
  ]
}
```

Principals are local access IDs. Wildcard principals can deny access or
grant `s3:GetObject` on the configured website bucket's objects. A matching
deny overrides identity and bucket grants, including for
the primary credential. Actions and resources accept a single final `*`.
`Bool` on `aws:SecureTransport` tests Kooler's own TLS connection, ignoring
proxy headers. On `main`, named principals can also use
[bucket tag conditions](#bucket-tag-conditions). Policies apply to S3
requests, including presigned requests. Local administrative commands and
scheduled lifecycle operations run with filesystem privileges. Policy
documents are limited to 20 KiB and must be configured independently on peers.

On `main`, `aws --endpoint-url http://localhost:9000 s3api get-bucket-policy-status --bucket example`
requires `s3:GetBucketPolicyStatus` on the bucket. You can grant this
permission without granting access to the policy document. Named grants
and wildcard denials return `IsPublic: false`. A missing policy returns
`404 NoSuchBucketPolicy`. Ceph returns `false` for that case.

`IsPublic: true` reports a wildcard grant even when the current connection
fails its TLS condition or the website is disabled. Kooler marks approved
website policies when it stores them. A restored public policy without
that marker blocks data access until the primary credential replaces or
deletes it. Review restored grants before enabling a website hostname.

#### Bucket tag conditions

On `main`, attribute-based access control (ABAC) starts disabled. Review
the bucket's tags and policies before enabling it. The following bucket
policy grants the local key `reports` permission to read objects in
`example` when the **bucket** has the tag `team=blue`:

```json
{
  "Version": "2012-10-17",
  "Statement": [{
    "Principal": "reports",
    "Effect": "Allow",
    "Action": "s3:GetObject",
    "Resource": "arn:aws:s3:::example/*",
    "Condition": {"StringEquals": {"s3:BucketTag/team": "blue"}}
  }]
}
```

Install the policy with the primary credential. With a configured boto3
client and the bucket already tagged, enable and check ABAC:

```python
s3.put_bucket_abac(Bucket="example", AbacStatus={"Status": "Enabled"})
assert s3.get_bucket_abac(Bucket="example")["AbacStatus"]["Status"] == "Enabled"
```

Grant `s3:PutBucketAbac` and `s3:GetBucketAbac` separately on the bucket.
`StringEquals` accepts literal strings under `s3:BucketTag/` or
`aws:ResourceTag/`. Names and values are case-sensitive. All comparisons
must match, including any `Bool` transport check. Missing tags never
match. Wildcard principals, principal tag variables and lists of values
are unsupported in tag conditions.

**Retagging changes access.** When ABAC is disabled, conditional grants
and conditional denies based on bucket tags both stop matching. Other
permissions still apply. Protect sensitive data with an unconditional
deny during maintenance if needed. Kooler has no S3 Control tag API.
You can read tags at any time. To change them, set the status to
`Disabled`, replace or delete the tags, verify them and re-enable ABAC.

### Object Lock and maintenance

Enable Object Lock at bucket creation or on a bucket with versioning enabled.
Enabling it prevents suspension of versioning. A bucket default covers new
object versions, including copies and completed uploads, unless the request
specifies its own retention. Configure 1–36500 days or 1–100 calendar years.
Changing or removing the default leaves existing versions unchanged.
Active GOVERNANCE retention requires both a signed bypass header and
`s3:BypassGovernanceRetention` permission to shorten, remove or change its
mode, or to permanently delete the version. The caller still needs permission
for the operation. Bypass never overrides legal holds or active COMPLIANCE
retention. These protections apply through the S3 API; restrict host, PVC,
backup and clock administration separately.

Run `kooler maintain` separately with the same data and replication settings
as the server. It runs immediately and every `KOOLER_SCRUB_SECONDS` (86400).
It removes incomplete uploads idle for `KOOLER_UPLOAD_TTL_SECONDS` (604800;
zero disables this default), applies lifecycle rules and verifies payloads
including version history. Use `--once` for cron on standalone stores.
Lifecycle rules support a single prefix, tag, strict lower size bound or
strict upper size bound. Expiration supports days, a UTC midnight date,
or removal of a delete marker with no older versions. Versioned expiry adds
a delete marker. Noncurrent expiration counts days from the immediately newer
version and can preserve the newest 1–100 noncurrent versions. Removing an
intermediate version can delay expiration. Incomplete uploads support
DaysAfterInitiation. Tag filters cannot abort uploads or target orphan markers.
On `main`, use `And` to combine at least two conditions. Every condition
must match. For example, this filter selects completed jobs under `tmp/`
from 1 byte through 1 MiB. Both bounds are exclusive.

```json
{
  "Filter": {
    "And": {
      "Prefix": "tmp/",
      "Tags": [{"Key": "job", "Value": "done"}],
      "ObjectSizeGreaterThan": 0,
      "ObjectSizeLessThan": 1048577
    }
  }
}
```

On `main`, Kooler assigns an ID such as `kooler-1` when you omit `ID`
on PUT. Read the configuration back to get the assigned IDs. The stored
XML must fit in 64 KiB including generated IDs. Older rules keep their
original IDs or lack of IDs until you resubmit them.

`x-amz-expiration` reports the earliest matching current-object expiration
in UTC. The date indicates eligibility for cleanup. Scheduled expiration
skips protected versions.
HA persists rules and reports dates even when cleanup is off. To run them
on `main`, enable [leader-driven cleanup](deploy/kooler/README.md#ha-lifecycle-cleanup)
after reviewing existing rules. Keep standalone maintenance off HA volumes.
Standalone maintenance exits
on error; monitor its exit status and schedule scans outside peak traffic.

On `main`, subscribe to [lifecycle events](https://kool-dev.github.io/kooler/notifications/#track-lifecycle-changes)
before enabling cleanup. Use `s3:LifecycleExpiration:*` for permanent
deletions and new delete markers, and `s3:LifecycleTransition` for storage
class changes. Run `kooler maintain --once` with the server's data directory,
access key ID, encryption key, quota and free-space settings. If a destination
denies writes, the change still takes effect. Restore the configuring
principal's permission and keep the server running for [automatic retries](#bucket-notifications).

#### Bucket default storage class

On `main`, new buckets default to `STANDARD`. To change the default with
an S3 client that supports the operation, call:

```python
s3.put_bucket_default_storage_class(
    Bucket="example",
    DefaultStorageClassConfiguration={"DefaultStorageClass": "INTELLIGENT_TIERING"},
)
print(s3.get_bucket_default_storage_class(Bucket="example")["DefaultStorageClassConfiguration"])
```

PUT, browser POST, copy and multipart initiation use the destination
bucket's default unless you specify a class. Multipart uploads keep the
class selected at initiation. Changing the default leaves existing objects
and versions untouched. To reset it, put `STANDARD`. Grant
`s3:GetBucketDefaultStorageClass` to read the setting and
`s3:PutBucketDefaultStorageClass` to change it.

`INTELLIGENT_TIERING` keeps bytes on the same volume. To require a
restore after a period of inactivity, configure an archive tier.

#### Intelligent-Tiering configurations

On `main`, this rule archives each `INTELLIGENT_TIERING` version of at
least 128 KiB after 90 days without access. It leaves the bucket default
unchanged. Run `kooler maintain --once` on standalone or enable
[HA lifecycle cleanup](deploy/kooler/README.md#ha-lifecycle-cleanup).
You can use these rules without a lifecycle configuration.

```python
rule = {
    "Id": "cold",
    "Status": "Enabled",
    "Tierings": [{"Days": 90, "AccessTier": "ARCHIVE_ACCESS"}],
}
s3.put_bucket_intelligent_tiering_configuration(
    Bucket="example", Id=rule["Id"], IntelligentTieringConfiguration=rule
)
print(s3.get_bucket_intelligent_tiering_configuration(Bucket="example", Id="cold"))
```

Omit `Filter` for the whole bucket or supply a `Prefix`, a `Tag`, or an
`And` combining at least two conditions. Use up to ten distinct tag keys.
Archive Access accepts 90–730 days and Deep Archive Access accepts 180–730
days. If you set both, Deep Archive Access must come later.

Upgrade all voters and review saved rules before running scans. Earlier
builds recorded no reads. **The first scan can archive existing versions**
based on their modification time. A lifecycle move into the class starts
a fresh timer. Each version has its own timer, including versions in history.
Downloads (including ranges and completed parts), Select and source copies
reset it. HEAD, listings and tag changes leave it alone. Kooler records
access before streaming, so a disconnected reader can reset the timer.
Each tracked download incurs a durable metadata write, including a quorum
commit in HA, even before you configure a rule.

`HeadObject` reports `ArchiveStatus` as `ARCHIVE_ACCESS` or
`DEEP_ARCHIVE_ACCESS`. The deepest eligible tier wins. Removing or
disabling a rule leaves archived versions in place. Reads return
`403 InvalidObjectState` until a caller with `s3:RestoreObject` restores
the version. Omit `Days`:

```python
s3.restore_object(Bucket="example", Key="photos/cover", RestoreRequest={})
```

When the restore completes, the version becomes readable and its timer restarts. Add
`VersionId` for a historical version. Kooler has no physical cold storage
or separate pricing tiers for online data.

Each bucket holds up to 1,000 configurations. IDs use 1–64 ASCII letters,
digits, dots, underscores or hyphens. The XML limit is 64 KiB per PUT.
Writing an existing ID replaces the configuration. List up to 100 at a
time and pass `NextContinuationToken` as `ContinuationToken` for the next
page. Grant `s3:GetIntelligentTieringConfiguration` to read or list and
`s3:PutIntelligentTieringConfiguration` to write or delete.

#### Storage class transitions

On `main`, all storage classes use the same disks and replica count.
Changing class saves no disk space. `GLACIER_IR` remains immediately
readable. `GLACIER` and `DEEP_ARCHIVE` require a
[restore](#restore-an-archived-object) before you can read the bytes.

For example, add this rule to the `Rules` array of your lifecycle
configuration. A PUT replaces the entire configuration, so keep any
existing rules you still need.

```json
{
  "ID": "photos",
  "Status": "Enabled",
  "Filter": {"Prefix": "photos/"},
  "Transitions": [
    {"Days": 30, "StorageClass": "STANDARD_IA"},
    {"Days": 90, "StorageClass": "GLACIER_IR"}
  ]
}
```

Kooler counts days from creation and rounds up to the next UTC midnight.
You can use UTC midnight `Date` values instead. For older versions, use
`NoncurrentVersionTransitions` with `NoncurrentDays` counted from the
next version's creation. Set `NewerNoncurrentVersions` to keep the newest
1–100 noncurrent versions in their existing class.

- The default minimum is 128 KiB (131,072 bytes). A version exactly
  that size is eligible. An explicit size filter overrides the minimum
  for its rule.
- On `main`, set `TransitionDefaultMinimumObjectSize` to
  `varies_by_storage_class` in `put_bucket_lifecycle_configuration` to
  let smaller versions move to `GLACIER` or `DEEP_ARCHIVE`. `GLACIER_IR`,
  `STANDARD_IA`, `INTELLIGENT_TIERING` and `ONEZONE_IA` keep the 128 KiB
  minimum. A small version can skip an IA transition and move directly
  to an archive class when that step comes due. This applies to current
  and noncurrent versions.
- Each PUT replaces the mode along with the rules. Omitting the setting
  restores `all_storage_classes_128K`. The PUT and GET responses report
  the mode in `x-amz-transition-default-minimum-object-size`. Upgrade all
  voters and maintenance processes before using the new mode.
- On `main`, rules advance from `STANDARD` through `STANDARD_IA`,
  `INTELLIGENT_TIERING`, `ONEZONE_IA`, `GLACIER_IR`, `GLACIER` and
  `DEEP_ARCHIVE`. You can skip classes. A rule targeting `STANDARD_IA`
  now leaves `INTELLIGENT_TIERING` versions in place.
  Use `INTELLIGENT_TIERING` for current or noncurrent versions. This
  changes the local class and preserves the payload, tags and lock settings.
  [Archive settings](#intelligent-tiering-configurations) control when
  an idle version requires a restore.
- Both IA classes require at least 30 days for day-based rules. The
  furthest eligible class wins.
- Removing a rule leaves existing classes in place. To change one manually,
  copy the object with the desired storage class. Copies use the destination
  bucket's default when you omit the class.
- Look for `lifecycle_transitioned=` in maintenance output or leader logs.
  Verify the result with `HeadObject`. A transition preserves the version
  ID, modification time, tags and Object Lock protections.

#### Restore an archived object

On `main`, upgrade every voter before using archive classes. Older servers
do not enforce restore windows. Set `StorageClass` on PUT, copy or multipart
initiation, or use a lifecycle transition. This example uses a signed
boto3 client and an existing bucket:

```python
import time

item = {"Bucket": "example", "Key": "records/2025.csv"}
s3.put_object(**item, Body=b"year,count\n2025,42\n", StorageClass="GLACIER")
s3.restore_object(**item, RestoreRequest={
    "Days": 7, "GlacierJobParameters": {"Tier": "Standard"}
})
while s3.head_object(**item).get("Restore") == 'ongoing-request="true"':
    time.sleep(2)
print(s3.get_object(**item)["Body"].read())
```

Grant `s3:RestoreObject` on the object's ARN. Readers still need
`s3:GetObject` or `s3:GetObjectVersion`. A restore lets **all existing
readers** access that generation, including public readers if enabled.
Add `VersionId` to the restore and read requests for a particular version.
Restoring one version leaves others unchanged.

On `main`, subscribe to [`s3:ObjectRestore:Completed`](https://kool-dev.github.io/kooler/notifications/#wait-for-a-restore)
to receive the version and its restore expiry when access begins. Extending
an active window leaves the original event unchanged. Check `HeadObject`
for the current expiry. [Notification retries](#bucket-notifications) apply.

`s3:ObjectRestore:Post` signals initiation. `s3:ObjectRestore:Delete`
signals expiry of temporary access. Reads stop at the deadline even if
scans are off. To deliver expiry events, run `kooler maintain --once`
or continuous maintenance on standalone, or enable [HA lifecycle cleanup](deploy/kooler/README.md#ha-lifecycle-cleanup).
No bucket lifecycle rule is required. Use the server's `KOOLER_ACCESS_KEY`,
storage key, data directory, quota and free-space settings for maintenance.
If the access key ID is missing, maintenance defers expiry notifications.
After setting it, run another scan. Older grants lack the key information
needed for scan delivery until renewed on `main`.

The first request returns 202. By default the bytes are available immediately.
A repeat during the window returns 200 and sets a new deadline from
the request time. Choose 1–36,500 days. Kooler adds that many days and
rounds up to the next midnight UTC. `Standard` and `Bulk` work for both
classes. `GLACIER` and Intelligent-Tiering `ARCHIVE_ACCESS` also accept
`Expedited`. Both deep archive tiers reject it with `400 InvalidRequest`.

On `main`, use `KOOLER_RESTORE_SECONDS=0` (default) for immediate access
or `1`–`86400` for background jobs. This sets the Standard delay in seconds.
For example, `KOOLER_RESTORE_SECONDS=10` schedules Bulk after 20 seconds,
Standard after 10 and Expedited after 5. The bytes stay on the same volume.
Worker zero checks jobs automatically, even with lifecycle scans disabled.
Allow extra time for a busy worker or a backlog.

While a job is pending, HEAD reports `ongoing-request="true"`, listings
with `RestoreStatus` report `IsRestoreInProgress=true`, and reads remain blocked.
Wait for `Completed` or check HEAD again. Temporary access starts at
completion. For Intelligent-Tiering, both `ArchiveStatus` and the pending
restore header disappear when access resumes.

Upgrade all voters before enabling jobs and set the same delay on each.
A restart or leader change resumes pending jobs with their latest saved deadlines.
Setting the delay back to zero affects new requests only. Before downgrading,
stop submitting restores and let all pending jobs finish. If a job stalls,
check quorum, disk space and server logs for `restore job deferred`. Correct
the cause and let the worker retry. Preserve `.restore-jobs` and `.restores`
together when recovering a store.

Check `HeadObject` for `StorageClass` and the `Restore` header, or pass
`OptionalObjectAttributes=["RestoreStatus"]` when listing objects or
versions. After expiry, the restore field disappears. GET, range and
completed part reads, copies from the archive, `GetObjectTorrent` and S3 Select return
`403 InvalidObjectState` until you restore again. A transition to
`DEEP_ARCHIVE` also closes the previous window. Object expiration and
retention schedules continue independently.

Keep voter clocks synchronized. Restore deadlines survive restarts,
HA failover and backup recovery. External S3 mirrors have independent
restore windows. To keep a readable copy, use `CopyObject` with
`StorageClass="STANDARD"` during the window.

##### Speed up a pending restore

On `main`, repeat `RestoreObject` for the same version with a faster tier.
Keep the original `Days` value. Omit it for Intelligent-Tiering. For example,
to upgrade a pending seven-day Bulk restore to Standard:

```python
s3.restore_object(**item, RestoreRequest={
    "Days": 7, "GlacierJobParameters": {"Tier": "Standard"}
})
```

Kooler returns 202 and halves the remaining delay for Bulk to Standard
or Standard to Expedited. Going directly from Bulk to Expedited cuts the
remaining delay to a quarter. A job already due stays due. An upgrade
keeps the same job and sends no second `ObjectRestore:Post` event.

Repeating the same tier, choosing a slower tier or changing `Days` while
pending returns `409 RestoreAlreadyInProgress`. Jobs created before Kooler
recorded retrieval speeds also return 409 and finish on their original
schedule. Once a temporary grant is active, another restore renews it
and returns 200.

##### Query an archive

On `main`, use `Type="SELECT"` to extract rows from `GLACIER` or
`DEEP_ARCHIVE` without opening a read window. Omit `Days`. Each request
queues a separate job, even with `KOOLER_RESTORE_SECONDS=0`. The response
returns 202 and the S3 URI of the future result. Save that URI before
waiting. Retrying the request creates another result.

This example uses the archived CSV above and an existing `reports` bucket:

```python
from urllib.parse import unquote, urlsplit

response = s3.restore_object(**item, RestoreRequest={
    "Type": "SELECT", "Tier": "Standard",
    "SelectParameters": {
        "ExpressionType": "SQL",
        "Expression": "SELECT s.year FROM S3Object s WHERE s.count = '42'",
        "InputSerialization": {"CSV": {"FileHeaderInfo": "USE"}},
        "OutputSerialization": {"CSV": {}},
    },
    "OutputLocation": {"S3": {"BucketName": "reports", "Prefix": "years/"}},
})
uri = urlsplit(response["RestoreOutputPath"])
result = {"Bucket": uri.netloc, "Key": unquote(uri.path[1:])}
s3.get_waiter("object_exists").wait(**result)
print(s3.get_object(**result, ChecksumMode="ENABLED")["Body"].read())
```

Use the [S3 Select SQL and formats](#query-an-object). The caller needs
`s3:RestoreObject` and `s3:GetObject` on the source (`s3:GetObjectVersion`
for an explicit `VersionId`), plus `s3:PutObject` on the result prefix.
Reading the result requires separate read permission. Results use Standard
storage and the installation's encryption settings. They count toward
quota and remain until deleted or expired by lifecycle rules.

Check the output key for completion. SELECT leaves the source's restore
status unchanged and sends no restore notifications. If the waiter times
out, check the server logs. `SELECT restore deferred` means the worker
will retry. Check free space, quota and quorum. A malformed input record,
lost permissions, a deleted source version or a replaced destination bucket
can cancel the job. Correct the cause and submit a new request.

#### Standalone snapshots

`kooler backup PATH` copies bucket files and history into a new directory
and verifies payloads before publication. `KOOLER_DATA=NEW kooler restore PATH`
requires a nonexistent destination. A failed copy can leave a `.partial`
directory. Back up credentials separately. Snapshots exclude pending uploads,
the catalog and replication state. First startup rebuilds the catalog.

New snapshots include a SHA-256 digest of the copied tree, covering bucket
settings, object headers, version history and file names. Restore checks the
source and staged output before publishing. Older `kooler-v1` snapshots lack
this inventory check. Protect the snapshot and its marker from tampering;
the digest detects accidental damage and provides no proof of origin.

### Erasure-coded backups

`split` takes an immutable v2 snapshot and three new destination paths.
Put each on a separate failure domain. `recover` reconstructs the snapshot
from any two distinct shards. Both commands operate on the stored bytes
and can run without the encryption key.

```sh
kooler split /backups/001 /disk-a/001 /disk-b/001 /disk-c/001
kooler recover /disk-c/001 /disk-a/001 /backups/recovered
KOOLER_DATA=/stores/recovered kooler restore /backups/recovered
```

Each file is split into two equal halves with one optional padding byte.
The third shard contains XOR parity. Allow approximately 1.5 times the
snapshot bytes across all three destinations, plus filesystem overhead.
This tolerates one lost shard. Recovery verifies the reconstructed digest
and rejects a mismatching result. Try another pair if one shard is corrupt.
Shard placement and removal of failed `.partial` directories are manual.
Keep all shards private; parity provides no confidentiality. The live
storage engine continues to store full copies on each replica.

## Kubernetes and Grafana

Build and push the image to your private registry. Provide an existing Secret
containing `KOOLER_ACCESS_KEY` and `KOOLER_SECRET_KEY` and any optional settings.
Follow the [chart installation and recovery guide](deploy/kooler/README.md).
`mode: ha` runs three Blood Raft voters with separate claims.
Chart 0.6.0 changes the HA storage format. Use fresh claims and
the chart migration procedure for a 0.5.0 HA installation.
For permanent loss of a single claim, use the [voter replacement procedure](deploy/kooler/README.md#replace-one-lost-ha-volume).
It requires both surviving claims, fresh peer credentials and downtime.
Never re-enable bootstrap or run standalone
storage commands on Raft volumes or modify their working directories.
The remaining instructions in this section cover `mode: single`.
Use a local ReadWriteOnce volume for a single node or a replicated CSI block
volume with ReadWriteOncePod to restart on another node. Each release runs one
writer. Enable `replication` (optional S3 mirror, independent of CSI) or
`maintenance` to add the respective worker. Keep the service internal and
terminate TLS upstream.

## Exposure and monitoring

Keep the server on a private network. If terminating TLS at a trusted proxy,
preserve the exact `Host`, escaped path and query string for SigV4, and
disable request and response buffering for large objects. Configure connection
and request rate limits upstream. Exclude credentials, signatures and
presigned URLs from logs. Restrict `/.kooler/` to trusted clients. The
administrator credentials grant full data access and can issue new keys.
Use scoped credentials for ordinary console users.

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
and `kooler_io_errors_total`, readiness, free space and inodes. Broken pipes
and connection resets are counted in `kooler_client_disconnects_total`.
`kooler_received_bytes_total` includes
control request bodies. `kooler_sent_object_bytes_total` counts file downloads.

### Storage usage

On `main`, the authenticated Prometheus endpoint reports the following
gauges. Import the [Grafana dashboard](https://github.com/kool-dev/kooler/blob/main/deploy/grafana.json)
and select your Prometheus data source.

| Gauge | Meaning |
| --- | --- |
| `kooler_storage_live_bytes` | Sum of current object payload sizes across all buckets |
| `kooler_storage_live_objects` | Current objects, including zero-byte objects |
| `kooler_storage_available_bytes` | Filesystem space available to the serving process, before the upload reserve |
| `kooler_storage_min_free_bytes` | Upload reserve set by `KOOLER_MIN_FREE_BYTES` |
| `kooler_bucket_quota_bytes` | Limit applied to each bucket by `KOOLER_BUCKET_QUOTA`; zero means unlimited |
| `kooler_bucket_live_bytes{bucket="example"}` | Current payload bytes in one bucket, opt-in |
| `kooler_bucket_live_objects{bucket="example"}` | Current objects in one bucket, opt-in |

Set `KOOLER_METRICS_BUCKETS=1` to add two series per bucket, including
empty buckets. This exposes bucket names to anyone who can read the
scrape or dashboard. Keep the token and raw metrics private. For a
managed service, attach a stable deployment label to the scrape target
and map buckets to customer accounts in your control plane. Restrict
customer queries there. A dashboard filter alone cannot enforce access.

Scrape **one stable endpoint per HA cluster**. All routes forward to the
leader. Summing three routes would triple the usage. A leader without
quorum refuses the scrape. On `main`, if the leader steps down before
replying, the gateway returns HTTP 503. Treat a failed or interrupted
scrape as missing data. Alert on `up == 0` for the Kooler job and
monitor free space and inodes on every volume independently. For example,
this query finds buckets using more than 90% of their configured quota:

```promql
kooler_bucket_live_bytes / ignoring(bucket) group_left() (kooler_bucket_quota_bytes > 0) > 0.9
```

Overwriting a key replaces its contribution to live usage. A delete
marker hides the current object. Archived versions, incomplete parts,
encryption overhead, indexes and Raft data still consume disk space.
Scrapes can miss short-lived objects and changes during outages. Use
these gauges for monitoring; invoice calculations need a separate,
durable usage history and explicit rules for those other storage costs.

The first start on an older catalog counts its current objects once.
Allow time for that migration on each voter. Older binaries do not
maintain the new counts. Avoid switching a migrated volume back to an
older writer.

### Bucket request metrics

On `main`, create a rule to count signed object requests for a bucket or
prefix. This example uses the [AWS CLI settings](https://kool-dev.github.io/kooler/clients/)
and the `example` bucket. Omit `Filter` to count all keys.

```sh
aws s3api put-bucket-metrics-configuration --bucket example --id images \
  --metrics-configuration '{"Id":"images","Filter":{"Prefix":"photos/"}}'
aws s3api get-bucket-metrics-configuration --bucket example --id images
aws s3api list-bucket-metrics-configurations --bucket example
printf 'sample\n' | aws s3 cp - s3://example/photos/test.txt
```

Look for these counters on `/.kooler/metrics` with labels
`{bucket="example",id="images"}`. The first matching request creates
the worker snapshot. Rules expose bucket names even when
`KOOLER_METRICS_BUCKETS` is off.

| Counter | What it measures |
| --- | --- |
| `kooler_bucket_requests_total` | Signed object requests that reach the handler, including errors there |
| `kooler_bucket_received_bytes_total` | Decoded request bodies, including uploaded parts and object control XML |
| `kooler_bucket_sent_object_bytes_total` | Object payload bytes sent, including ranges. HEAD and server-side copies add zero |
| `kooler_bucket_processing_seconds_total` | Time from the start of body handling through lock waits, object handling and HA publication, measured in milliseconds and exported in seconds |

Processing time excludes authentication and response streaming.
Download counters update when the transfer ends. If the connection breaks,
Kooler counts completed sends and can miss part of the last buffer.
Authentication failures, bucket operations, browser POST, CORS preflight
and anonymous or website traffic are excluded. Kooler sends no data to CloudWatch.

For bucket totals, create one rule with ID `all` and no `Filter`.
Select that ID alone because each matching prefix also counts the request.
For example, to get average download bytes per second over five minutes:

```promql
rate(kooler_bucket_sent_object_bytes_total{id="all"}[5m])
```

Use `s3:GetMetricsConfiguration` for GET and LIST, and
`s3:PutMetricsConfiguration` for PUT and DELETE. Each bucket supports
1,000 rules. IDs accept 1–64 ASCII letters, digits, dots, underscores and
hyphens. The query and document IDs must match. Prefixes can be up to
1,024 bytes. Tag, access point and combined filters are unsupported.

Counters reset on restart, leader change or rule replacement. Each matching
request writes a temporary worker snapshot, so limit the number of rules on
busy buckets. Updates are best effort. Check `kooler_io_errors_total` if
counts stall. To stop counting:

```sh
aws s3api delete-bucket-metrics-configuration --bucket example --id images
```

## Interrupted HA uploads

On `main`, if the gateway loses the leader after `100 Continue` and
before the final response, it returns `503 ServiceUnavailable`. The
interim response only tells the client to send the body. A 503 or
broken connection can leave the outcome uncertain. Once quorum returns,
check the key and, for versioned buckets, list its versions before
retrying. Compare the expected checksum and metadata. Repeating a
successful PUT can create another version.

## Resumable HA transfers

On `main`, upgrade all three voters before setting `KOOLER_HA_CHUNKS=1`
on each. In Helm, set `haChunks: true`. Allow TCP 9003 only between
voters. Each voter starts a transfer worker that uses the peer certificate
and mutual TLS. Leave the option unset for the default whole-file transfer. The setting
affects new publications. A voter receiving an existing manifest must
support the chunk protocol even after you turn the setting off. Keep all
voters and restore tools on a compatible build. Older receivers cannot
acknowledge a new manifest. Do not downgrade a volume in place.

For files of at least 4 MiB, a follower keeps one private partial file
at `.raft/incoming` across restarts. The next transfer can reuse matching
4 MiB chunks and replaces damaged or incomplete chunks. Budget space
for a partial file and a complete staging file per voter in addition to
the log and working tree. The worker keeps at most one verified generation
under `.raft/staged/`. A restart discards this slot.

For a voter that falls behind compaction, allow room for an incoming
checkpoint alongside its existing data. The worker builds it under
`.raft/assembling/` and moves it to `.raft/received/` for Raft to install.
After a restart, the worker rebuilds the checkpoint and can reuse matching
chunks from `.raft/incoming`. If catch-up stalls, check free space, peer
certificates and TCP 9003 connectivity even if Raft heartbeats work on
9001. Restore connectivity and let the leader retry. Leave Raft files
alone during recovery.

On multipart completion each follower tries to assemble the object from
its local parts. A missing or mismatched part triggers a full transfer.
The leader still finishes receiving the upload before replication starts.
The worker reduces network traffic on completion at the cost of extra
local work and memory. Compare the [HA measurements](benchmarks/ha-writes.md#transfer-workers)
with your own network and disk limits before enabling it.

## External copies from HA

On `main`, set `KOOLER_HA_PEERS` on all three voters using the
[filtered peer format](https://kool-dev.github.io/kooler/replication/).
Only the leader sends copies. Leave the variable unset to disable delivery.
Keep peer settings identical across elections. Stop writes and let
`kooler_ha_replication_pending` reach zero before changing routes.
The gauge counts pending keys for configured sources. A value of `-1`
means the scan failed. Removing a route can leave work pending until you
restore the same URL, source, destination and role.

If the count grows, check the leader logs for `HA external replication failures`,
then check destination availability, versioning and credentials. The sender
retries failed passes after five seconds. A slow peer can delay other copies.
Allow disk space for one pending record per key and Raft entries for receipts.
Deleting the bucket replication configuration discards its pending work.

Backups include pending copies. Restore with `KOOLER_HA_PEERS` unset until
you review the destinations: replaying an older backup can overwrite newer
objects or send old delete markers. Never run `kooler replicate` on HA volumes.

## Standalone S3 mirrors

`kooler replicate` copies current objects to other S3 endpoints. The sender
cannot elect a leader or promote a mirror. For automatic failover, use
[cluster mode](deploy/kooler/README.md#three-voter-ha). Raft
manages the replicas and requires two of three voters.

On `main`, [bucket replication rules](https://kool-dev.github.io/kooler/replication/)
let the standalone sender filter by prefix and write to another bucket
name. Set `source`, `destination` and `role` on every peer for this mode.
Pre-create the destination and verify its versioning. The role must match
exactly. Filtered peers cannot participate in synchronous write quorum
or `kooler repair`.

If a filtered copy is missing, check the role, bucket names, enabled
prefixes and sender logs. A missing destination leaves matching writes
pending. An unmatched key leaves the queue without delivery. After
correcting rules, use `KOOLER_RESYNC=1 kooler replicate --once` to recheck
all current objects. This can add versions at healthy destinations.
Stop the continuous sender first and restart it afterward.

### Full mirrors

Full mirrors ignore bucket replication rules. They copy all buckets
under their original names.

Configure only the primary and its sender with the same `KOOLER_PEERS`, a
JSON array like `[{"url":"https://replica.example.test","access":"writer","secret":"REPLACE"}]`.
Supply it through a secret manager. Use `KOOLER_PEER_CA` for a private CA.
On `main`, the sender and repair command connect directly to each peer
over HTTP/1.1. They ignore proxy environment variables and refuse redirects.
If you previously used a proxy, check that the primary and each HA voter
can reach the destination directly. Prefer HTTPS: Kooler verifies the
certificate chain and the hostname or IP address in the URL. Allow five
seconds for TCP connection attempts after DNS resolution. The socket
timeout for reads and writes during transfer is 30 seconds per operation.

Use dedicated targets with no other writers. Never configure circular peers.
Start `kooler replicate` separately against the primary data directory after
initialization. `--once` drains one pass and exits nonzero on failed delivery.
The sender persists a receipt for each successful destination and current
key. A peer outage or change in peer order does not force healthy destinations
to receive the same write again. New URLs trigger a backfill. Delivery is
at least once: a lost acknowledgement or process crash between delivery and
receipt persistence can create a duplicate destination version. Treat a
replacement node using an old URL as empty and force a resync.
The sender checks the catalog before sending a delete. If a current file
is missing while its catalog record still exists, delivery stays pending.
Preserve the catalog and use the repair procedure below before resuming.
`KOOLER_RESYNC=1 kooler replicate --once`
replays every current object, overwriting matching destination keys.
New standalone stores skip replication tracking. Configuring peers on the
server or starting the first sender turns tracking on persistently. The first
sender backfills current objects; start with empty destinations because
deletions before activation are unavailable. Once enabled, the queue coalesces
changes by key, including deletions, even when the sender is down. Upgrades
preserve existing queues and receipts. Watch `kooler_replication_tracking`
(1 when enabled) and `kooler_replication_pending` on the primary.

The default `KOOLER_WRITE_QUORUM=1` acknowledges local publication.
Set it to 2 for at least one synchronous remote acknowledgement. The primary
attempts all peers sequentially. **A 503 may follow a committed write**.
Read back and check the digest or version before retrying. Run the sender
for failed deliveries. The sender uses fixed-length PUT for current objects.
History, retention, legal holds,
empty buckets and bucket settings do not replicate. A replica is unsuitable
as an independent retention archive. Adding a peer does not purge older
destination-only keys. Synchronous acknowledgements do not provide consensus.

## Optional Python bucket mirror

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

## Failure and recovery for standalone mirrors

With asynchronous replication, a successful primary write can still be lost
if the primary fails before the next pass. There is no leader election,
automatic failover, erasure coding or split-brain protection.

1. For planned failover run `kooler fence` against the old primary's data
   directory. It waits for active commits, then blocks S3 mutations and
   lifecycle cleanup across restarts. Reads and outgoing replication continue.
   Stop the sender, drain it with `kooler replicate --once`, and verify zero
   backlog. If the old primary is unreachable, isolate it externally before
   promoting another node. A network partition alone cannot prove it is off.
2. Run `kooler verify` on the replica. Compare the inventory with the last
   successful replication pass and an independent backup. Verification checks
   existing payloads and compares current keys against the local catalog if
   present. It cannot identify writes that never reached this replica.
3. Update client endpoints and credentials. Regenerate presigned URLs
   because they include the old host.
4. Rebuild the old primary from the new authority into a clean directory.
   Verify it before configuring replication in the new direction. Use
   `kooler unfence` only when it is safe for that directory to accept writes.
   Restored snapshots do not carry the local fence.

Maintain separate versioned backups. Quiesce writes and snapshot the whole
data filesystem, or stop the server before copying it. Restore to a new
directory and verify before changing endpoints. A mirrored accidental
deletion or a damaged object requires an independent backup.

### Recovering from local disk damage

Preserve the data directory, SQLite database and WAL before attempting repair.
**Do not run `reindex` first**: rebuilding from disk discards the catalog
records needed to discover missing payloads. Stop the primary, sender and
maintenance processes. With `KOOLER_PEERS` and any local encryption key set,
run `kooler repair`. This reads the existing catalog in a transaction and
checks each current object. For missing or unreadable payloads, it stages
replica bytes, checks size and SHA-256 against the primary catalog, restores
the primary metadata and version ID, and syncs before atomic replacement.
Each repaired object commits independently. A nonzero exit may follow some
successful repairs. Run `kooler verify` before restoring traffic.

Repair requires a trusted, consistent catalog. It refuses unfinished catalog
transactions and conflicting readable generations. Restore an independent
backup for damaged history, deleted buckets, missing catalog records, legacy
objects without SHA-256 or cases where every peer has different bytes.

## Release gates

On `main`, allow space on each HA volume for a local SQLite catalog and
working directory. Immutable object files share storage with the local
Raft log through hard links. A follower normally checkpoints after 128
entries, but can retain up to 256 while its index catches up. Keep a
quorum running during maintenance and check readiness before proceeding
to the next voter.

After a restart, `resuming local catalog at N through M` means the voter
found a saved position and will try to apply commits after N through M.
The first start after upgrading from a build without saved positions
requires a rebuild. An interrupted write or replay can also force a
rebuild. Allow for that delay in startup timeouts.

If the logs repeatedly report `failed to apply committed files`, check
free space, filesystem errors and the storage key on that voter. Kooler
retries from the committed log. Never edit `.work` or `.raft` to advance
the index manually.

If a voter runs out of space during Raft replication or checkpointing,
expand the volume or remove unrelated files. Leave Kooler's files intact.
Restart any stopped voter on its original volume and check that its
commit index catches up. If a PUT lost its reply, check the object's
checksum and version history before retrying. A failed checkpoint can
leave a committed version even when the client saw a connection error.

Before production use, run workload-specific sustained load, disk-full and
power-loss tests on the target filesystem, exercise backup restoration,
measure recovery time and replica lag, and arrange independent security
review. The included tests cover process failure, byte corruption,
upload space exhaustion, full Raft volumes and guest power loss on virtual ext4 disks.
`make power-test` drops the guest's RAM and filesystem cache. The host
and its drives stay powered. Test the actual storage controller, write
cache and volume provider separately before relying on their durability.
