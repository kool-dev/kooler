# Copy selected keys to another server

On `main`, you can mirror `docs/` from a versioned bucket while keeping
`drafts/` on the primary. The sender copies
current objects over signed S3 requests. Several writes to a key can
collapse into one transfer. Keep separate backups if you need every version.

In standalone mode, run `kooler replicate`. In HA, the leader starts
the sender automatically when you configure peers. A bucket rule never
changes which data the voters store.

## Choose the destination

Create a dedicated, versioned bucket named `copy-archive` on the remote
server. Give the sender credentials for that bucket only. Store the JSON
below in `KOOLER_PEERS` on the standalone primary and its sender, or in
`KOOLER_HA_PEERS` on all three voters. Replace the example URL and credentials:

```json
[{
  "url": "https://replica.example.test",
  "access": "writer",
  "secret": "REPLACE",
  "source": "copy-source",
  "destination": "copy-archive",
  "role": "arn:kooler:iam::local:role/mirror",
  "delete_markers": false
}]
```

The role is a label that must match the S3 configuration exactly. Kooler
uses the credentials above and never contacts AWS IAM. An S3 caller cannot
choose a new endpoint. In standalone mode keep `KOOLER_WRITE_QUORUM=1`.
In HA leave `KOOLER_WRITE_QUORUM` and `KOOLER_PEERS` unset.

**Check the peer format before starting.** An entry with only `url`,
`access` and `secret` enables a full mirror of all buckets, independent of
S3 rules in standalone mode. HA rejects full mirrors. You cannot mix full
and filtered peers. Never point a sender at
itself or configure a cycle.

## Set a rule

Use the [AWS CLI settings](/kooler/clients/) for the primary. The example
uses a fresh source bucket. A PUT replaces all rules for the bucket.

```sh
aws s3 mb s3://copy-source
aws s3api put-bucket-versioning --bucket copy-source \
  --versioning-configuration Status=Enabled
aws s3api put-bucket-replication --bucket copy-source \
  --replication-configuration '{
    "Role":"arn:kooler:iam::local:role/mirror",
    "Rules":[{
      "ID":"published-docs",
      "Priority":1,
      "Status":"Enabled",
      "Filter":{"Prefix":"docs/"},
      "Destination":{"Bucket":"arn:aws:s3:::copy-archive"},
      "DeleteMarkerReplication":{"Status":"Disabled"}
    }]
  }'
aws s3api get-bucket-replication --bucket copy-source
printf 'published\n' | aws s3 cp - s3://copy-source/docs/example.txt
printf 'private\n' | aws s3 cp - s3://copy-source/drafts/example.txt
```

In standalone mode, run `kooler replicate --once` against the primary
data directory with the same storage key and peer settings. Omit `--once`
for ongoing delivery. In HA, wait for `kooler_ha_replication_pending` to
reach zero. In either mode, verify that the destination has `docs/example.txt`
and no `drafts/example.txt`. A successful configuration PUT doesn't check
remote connectivity or credentials.

## Failover and retries

HA queues matching changes from the time you enable the rule. It does
not backfill existing objects. The leader checks quorum before each send.
An in-flight request can finish after leadership changes. If the destination
accepts a write and the leader loses quorum before recording the receipt,
the successor can repeat it. Duplicate versions and out-of-order arrivals
are possible. See [HA recovery and monitoring](OPERATIONS.md#external-copies-from-ha).

## Matching and deletion

- Use an empty `Filter` for all keys. Each modern rule requires a unique
  priority and `DeleteMarkerReplication.Status`. The highest priority
  enabled match wins for each destination. Legacy `Prefix` rules are also
  accepted in a separate configuration. Tag filters are unsupported.
- The XML document must fit in 64 KiB and contain 1–1,000 rules. The
  source must have versioning enabled. Delete the configuration before
  suspending versioning.
- Remote deletion requires both `delete_markers: true` on the peer and
  an enabled delete-marker action. Legacy rules enable the action by
  default. Kooler sends an ordinary DELETE for a current source marker.
  **Verify destination versioning first**: an unversioned target can lose
  the object permanently. Explicit source version deletions do not map to
  destination version IDs.
- Grant `s3:GetReplicationConfiguration` to inspect the rules and
  `s3:PutReplicationConfiguration` to replace or delete them.

```sh
aws s3api delete-bucket-replication --bucket copy-source
```

The sender checks current rules before each attempt. Removing a rule
stops queued retries for that route. An in-flight request may finish.
Existing destination objects remain. Rule edits do not replay keys the
sender already skipped. [Resync](OPERATIONS.md#standalone-s3-mirrors) is available in standalone mode.
