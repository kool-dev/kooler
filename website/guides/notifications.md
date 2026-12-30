# Process new uploads

On `main`, Kooler can write a JSON event to a second bucket when a file
arrives. For example, a thumbnail worker can watch `photo-events` for new
JPEGs in `photos/incoming/`. It reads each event through the same S3 API
it uses to fetch the photo.

This is a Kooler extension. The queue ARN names a bucket on this server.
Kooler does not contact AWS or run your worker.

## Route JPEG uploads to a bucket

Use the [AWS CLI settings](/kooler/clients/) and a build from `main`.
Choose a separate destination without Object Lock. The identity setting up
the rule needs `s3:PutBucketNotification` on the source and `s3:PutObject`
under `events/` on the destination. To inspect the rule, grant
`s3:GetBucketNotification` on the source.

```sh
aws s3 mb s3://photos
aws s3 mb s3://photo-events
aws s3api put-bucket-notification-configuration --bucket photos \
  --notification-configuration '{
    "QueueConfigurations": [{
      "Id": "thumbnails",
      "QueueArn": "arn:kooler:sqs:us-east-1:local:photo-events",
      "Events": ["s3:ObjectCreated:*"],
      "Filter": {"Key": {"FilterRules": [
        {"Name": "prefix", "Value": "incoming/"},
        {"Name": "suffix", "Value": ".jpg"}
      ]}}
    }]
  }'
aws s3api get-bucket-notification-configuration --bucket photos
aws s3 cp cover.jpg s3://photos/incoming/cover.jpg
aws s3 ls s3://photo-events/events/
```

Use a local `cover.jpg` for the upload. Both filters must match. Encode
spaces as `+` and literal plus signs as `%2B`. Omit `Filter` to match all
keys. On `main`, each PUT replaces the entire configuration with up to
100 queue rules in 64 KiB of XML. Each rule selects one or more events:

| Event group | Individual events |
| --- | --- |
| `s3:ObjectCreated:*` | `Put`, `Post`, `Copy`, `CompleteMultipartUpload` |
| `s3:ObjectRemoved:*` | `Delete`, `DeleteMarkerCreated` |
| `s3:ObjectRestore:*` | `Post`, `Completed`, `Delete` |
| `s3:LifecycleExpiration:*` | `Delete`, `DeleteMarkerCreated` |

To select one event, replace the star with its name, for example
`s3:ObjectCreated:Copy`. Multipart uploads produce a record at completion.
Sending individual parts or retrying the same completed upload adds no record.

## Track lifecycle changes

On `main`, set `Events` to `["s3:LifecycleExpiration:*", "s3:LifecycleTransition"]`
to track automatic expiration and storage class changes. `s3:LifecycleTransition`
is an exact event name. Remove `Filter` to cover the whole bucket.

| `eventName` in the record | What changed |
| --- | --- |
| `LifecycleExpiration:Delete` | A lifecycle rule permanently removed an unversioned object or a specific version. |
| `LifecycleExpiration:DeleteMarkerCreated` | A current version expired. `s3.object.versionId` identifies the new delete marker. |
| `LifecycleTransition` | A current or noncurrent version changed storage class. Read `lifecycleEventData.transitionEventData.destinationStorageClass` for the new class. |

These records use event version `2.3`. Read every entry in `Records`.
One message can contain up to 16 lifecycle changes, including several
versions of the same key. A repeated scan skips changes already applied.

Events arrive when [maintenance](OPERATIONS.md#storage-class-transitions)
applies a rule. A date in `x-amz-expiration` alone produces no message.
Manual deletions use `s3:ObjectRemoved:*`. Aborted multipart uploads and
access-tier changes within `INTELLIGENT_TIERING` produce no lifecycle record.

## Route events to multiple queues

Add more entries to `QueueConfigurations`. For example, to route PNGs
to a different worker, create `png-events` and add this entry alongside
`thumbnails`:

```json
{
  "Id": "png-previews",
  "QueueArn": "arn:kooler:sqs:us-east-1:local:png-events",
  "Events": ["s3:ObjectCreated:Put"],
  "Filter": {"Key": {"FilterRules": [
    {"Name": "prefix", "Value": "incoming/"},
    {"Name": "suffix", "Value": ".png"}
  ]}}
}
```

The two rules share a prefix, but a key cannot end in both `.jpg` and
`.png`. Changing the second suffix to `jpg` would make a PUT of
`incoming/cover.jpg` match both rules. Kooler rejects that entire update
with `400 InvalidArgument` and keeps the previous configuration. It
compares decoded filters and expands event wildcards. Identical filters
are fine for different events, such as creation and removal.

Give each rule a unique ID or omit it to have Kooler generate one.
Read all rules with `GetBucketNotificationConfiguration`. Older SDKs
using `GetBucketNotification` can show only one queue.

Each matching rule writes a separate message, even if two rules name the
same bucket. A batch delete can produce several messages with the same
request ID. Use `s3.configurationId` to identify the rule. If one queue
is missing or refuses writes, Kooler still tries the others.

## Wait for a restore

On `main`, use `s3:ObjectRestore:Completed` to hear when an archived version
becomes readable. **If you use `s3:ObjectRestore:*`, check `eventName` before
downloading.** The wildcard now includes three events:

- `Post` means Kooler accepted a new restore.
- `Completed` means the version is readable. By default a wildcard subscription
  receives `Post` followed by `Completed` in the same `Records` array with
  the same request ID. With [background restores](OPERATIONS.md#restore-an-archived-object)
  on `main`, they arrive in separate messages with different IDs. Match the
  bucket, key and version. Retries can change delivery order.
- `Delete` means temporary access expired. The archived object still exists.
  Intelligent-Tiering restores have no expiry.

Overlapping event selectors produce one record per event. Failed requests,
speed upgrades and extensions of an active window produce no new `Post`.
An upgraded job still sends one `Completed` event. The latest deadline
controls expiry. Run [maintenance](OPERATIONS.md#restore-an-archived-object)
to deliver expiry events. A scan can group several expiries in one message.
If a new restore arrives first, its message can start with the old `Delete`.

Restore records use event version `2.3`. For `GLACIER` and `DEEP_ARCHIVE` completions,
read `glacierEventData.restoreEventData.lifecycleRestoreStorageClass` and
`lifecycleRestorationExpiryTime` under the same `restoreEventData` object.
Intelligent-Tiering restores have no expiry and omit `glacierEventData`.
If a worker processes an old event, check `HeadObject` for that version
before downloading. Its restore window may have closed.

## Read an event

Download the JSON object with `aws s3 cp s3://photo-events/events/NAME.json -`,
using the name from the listing. Loop over `Records`: a batch delete may
include several keys. Decode `s3.object.key` with `urllib.parse.unquote_plus`
in Python. A creation record includes `size` and `eTag`. Use `versionId` when
present so the worker reads the photo that triggered the event, even if the
client has already uploaded another photo under the same key.

On `main`, Kooler saves a pending message for each matching rule and tries
delivery before replying. If the queue runs out of quota or denies writes,
the server retries automatically, including after restart or a leader change.
Other queues can still receive their messages. Later events can arrive first.
Retries reuse the original request ID, object key and message body.
Multiple workers can read the same event, so make processing safe to repeat.

Protect the queue as you would the source bucket. Records contain object
names. Kooler rechecks write permission on delivery. If you recreate the
destination, Kooler cancels outstanding deliveries to the old bucket.
Submit the rule again to authorize future deliveries.

## Stop delivery

```sh
aws s3api put-bucket-notification-configuration --bucket photos \
  --notification-configuration '{}'
```

Clearing the configuration stops new events. Pending messages keep their
original destinations. See [retry recovery](OPERATIONS.md#bucket-notifications).
Existing event objects remain until you delete them or a lifecycle rule
expires them.
