# How Kooler stores an object

Suppose a client replaces `photos/cover.jpg` while someone else is
downloading it. The download should finish with the old photo, and the
next reader should get the new one. Here's how Kooler keeps those two
requests apart.

## On one server

On `main`, the standalone supervisor uses Blood's POSIX wait APIs on
Linux and macOS. Linux shuts down the shared listener and signals workers
if the supervisor dies. On macOS a watcher in each worker waits on two
pipes. Closing the first retires every copy of the listening socket while
active requests drain. Loss of the supervisor closes both pipes and exits
the workers, including ones blocked on a client. Restart removes abandoned
uploads from staging and recovers pending catalog changes.

```text
S3 client or console
        │ signed PUT
        ▼
  kooler serve ──► staging file ──► current object
                                         │
                                         └──► SQLite listing index
```

1. **Check the request.** A worker verifies the signature and checks
   write access before staging a streamed PUT. It calculates checksums
   as the bytes arrive. With [payload encryption](OPERATIONS.md#payload-encryption)
   enabled, Kooler encrypts the staged bytes too.
2. **Publish the file.** The worker takes the publication locks and
   rechecks permissions and conditions. If another client replaced the
   photo during the upload, an `If-Match` request with the old ETag fails
   here. A successful write syncs the file and renames it into place.
3. **Update the index.** The object file holds its metadata and payload
   together. SQLite makes listings faster. Kooler can rebuild that index
   from the files. Back up the object store, including its bucket settings.

The first reader opened its file before releasing the lock. Its file
descriptor still refers to the old photo after the rename. A new GET
opens the replacement. Enable versioning if you also want to retrieve
the old photo by version ID later.

On `main`, Kooler reads the first 2 KiB of the object header and checks
the file size to locate the payload. It reads the rest of the 16 KiB
block for longer headers and for every encrypted object so it can
authenticate the header. The on-disk format stays the same.

Before sending a successful GET response, the worker verifies the open
file after releasing the namespace locks. Since v0.20.0, each worker keeps
block digests for its last plaintext range request on a SHA-256 object
larger than 256 KiB. A miss computes block and whole-object hashes from
the same buffers. Only a successful whole-object check can populate the
table. Blocks start at 256 KiB and double until at most 4,096 fit.
The worker matches both size and SHA-256, rechecks the multipart index
and rereads every block touched by a subsequent range. Full reads and
older objects without SHA-256 still get a full pass. Encrypted
ranges can verify each affected 64 KiB record independently. A full GET
checks the multipart index when present. The worker streams the response
from the same descriptor. This adds a read pass and delays the first byte.

Since v0.18.0, new whole-file Raft entries carry a SHA-256 digest of the
stored bytes, including the header and any authentication tags. The
receiver verifies it before acknowledging the entry. Compaction and
backups preserve the original digest. Chunk transfers keep their manifest
and recheck staged files before use. For older entries without either
digest, upgraded receivers check object and part payloads against their
headers. Legacy control files lack independent checksums. Upgrade all
three voters before relying on these checks.

An optional scrub worker walks the retained committed log in pages.
It reports damage without changing files. Offline repair takes both
owner locks and compares a read-only donor snapshot with the target's
committed file identity. It verifies and syncs the replacement, removes
the saved replay position durably, then renames the file and syncs its
directory. Restart rebuilds working links from the log. See
[voter repair](OPERATIONS.md#check-and-repair-a-voter).

On `main`, standalone servers with multiple workers use a file lock on
`.catalog-open` to queue writers for SQLite's single WAL writer slot.
Each worker takes the lock for the quota reservation and again for the
index update. It releases the lock after each commit or rollback, so
other workers can use the catalog during the file rename and directory
sync. An interrupted publication still leaves a durable intent for
restart recovery. HA already serializes publication under its global
lock and skips this extra step.

On `main`, when standalone workers compete for that lock and bucket
quotas are off, a worker can commit up to 16 catalog changes together
for ordinary PUTs of 64 KiB or less. Each requester keeps its bucket
and key locks. It waits for a durable reservation before renaming the
file and for a durable index update before returning success. Both
transactions still use `synchronous=FULL`.

Waiting workers leave a locked file with the key and catalog fields in
`.staging/commits`. A worker that finds its file gone checks SQLite
and retries the change if the transaction rolled back. Startup discards
these files. Recovery still uses pending reservations and object files.

On `main`, the [Blood encryption code](src/storage/encryption.blood) buffers up to
64 KiB of plaintext per staged write. Multipart completion uses the same
buffer across part boundaries and the part index. OpenSSL authenticates
each record separately. Even a one-byte range request verifies the entire
record containing that byte before sending it to the client. The 16 KiB
metadata header has its own authentication tag and remains readable on
disk.

On `main`, [UpdateObjectEncryption](OPERATIONS.md#change-an-object-encryption-key)
uses a `#` header marker for objects with a second local key. Existing
AES256 generations keep the `!` format. The new header holds the ARN
and reserves 32 bytes before the salt for its SHA-256 digest. Blood uses
that digest to locate the external key. HMAC-SHA256 with the local key
and random salt supplies the input to the existing master-key derivation.
Both external keys are required. The header tag covers the ARN, digest
and salt. The keys remain outside the store and its backups.

The worker reads and authenticates the source, writes a new generation
with fresh salt, checks the multipart index and verifies the staged bytes
before atomic replacement. The version ID stays fixed. The catalog changes
only for current versions. Raft commits the full replacement. A failed
integrity check leaves the source untouched. The new format still needs
independent security review.

On `main`, `GetPart` reads an unfinished upload directly from its part
file. After completion, Kooler looks for the upload ID in the current
object header and, for callers with version access, in that key's history.
The multipart index
stores each part's size, ETag and available checksum. Kooler streams the
requested bytes from the object file without keeping separate part files.

On `main`, new upload IDs start with `m` followed by the initiation time
and a random token. When versioning is enabled, the first 128 bits of
SHA-256 over `multipart-version:` and the full upload ID give the version
ID. A retry or `GetPart` can therefore open the historical file directly.
It also checks `null.ver` for uploads completed before versioning or during
suspension. No separate index needs replication or recovery.

Kooler verifies the key, version and upload ID in the header. Completion
retries also check the receipt that binds the upload ID to the exact body.
A match returns the saved version ID, ETag and checksums without republishing
the object or sending another notification. Older IDs still require a scan
of that key's history. See the [retry measurements](benchmarks/README.md#multipart-completion-retries).

Standalone publication can leave part files behind if the worker exits
after renaming the completed object. Before replacing or removing that
generation, Kooler removes the leftover upload directory and syncs its
parent. Sparse completions store the directory name for cleanup so their
IDs cannot match a numbered `GetPart` lookup. HA commits the object and
part removal together.

On `main`, [bucket ABAC](OPERATIONS.md#bucket-tag-conditions) stores an
`Enabled` marker in `.abac`. Without that file, bucket tag conditions
do not match. The worker reads `.tags` when evaluating the bucket policy
with ABAC enabled. HA commits changes to the marker, tags and policy
through Raft. Deleting a bucket removes all three.

On `main`, a [directory bucket](OPERATIONS.md#directory-buckets) stores a
random generation ID in `.directory`. Session tokens carry this ID, the
parent principal, bucket, mode, expiry and a random nonce. Voters derive
the signing secret from those claims, the installation secret and the
parent key. A new leader can validate a session without a session database.
Recreating the bucket changes the ID and invalidates earlier credentials.

The object header contains the key name. `RenameObject` writes a verified
replacement with the new name while holding the global lock. Standalone
syncs `.rename-data` before publishing a `.rename` intent. It installs the
destination, removes the source, saves retry receipts and updates both
SQLite rows in one transaction. Startup discards an uncommitted stage or
finishes a durable intent before serving. HA commits the destination,
source removal and receipts in one Raft entry. External S3 mirrors apply
the two key changes separately.

On `main`, [website settings](OPERATIONS.md#bucket-website-configuration)
live alongside the bucket's other configuration files. HA replicates updates
and deletions through Raft. A backup includes the settings as they stood
at the backup point.

The optional [website hostname](/kooler/hosting/) shares the same listener.
Kooler selects the host before console or S3 dispatch. Each website request
checks quorum in HA, then checks public access rules under the bucket lock.
Raft and backups preserve the legacy `.request-payment` marker that blocks
anonymous requests on older buckets.
The worker opens the file before releasing the lock and
streams it through the same download path as S3. The hostname mapping comes
from the environment and stays outside backups.

On `main`, each [public-read ACL](OPERATIONS.md#public-object-reads) change
updates a record under `.acls/` in the bucket. Its name binds it to the
bucket, key and version. Unversioned writes get a fresh random ID so an
old grant cannot apply to a replacement, even with identical contents.
Kooler prepares a public grant before publishing the matching object.
ACL changes use atomic rename or removal under the key lock. Encrypted
stores authenticate the record with the same 16 KiB header format used
for objects. Older inline grants remain effective until overridden.

An anonymous GET checks the current object's
grant, bucket controls and applicable denies under the same locks as
signed reads. HA checks quorum first. Raft and backups preserve the grant.
External S3 mirrors omit it.

On `main`, [object annotations](OPERATIONS.md#object-annotations) use the
same generation identity as ACLs. Each version has a directory under
`.annotations/`, with one file per hashed annotation name. A worker checks
the staged UTF-8 payload and parent conditions before renaming the file
under the key lock. Reads pin the selected file before releasing the lock.
A listing scans the version's annotation headers but keeps
only the requested page of results plus one extra entry, ordered by name.
That extra entry tells Kooler when to return a continuation token.

Archiving or promoting a version preserves its annotations. Permanent
version removal, lifecycle expiry and unversioned replacement remove the
old directory. Raft records these deletions so replay and checkpoint
compaction also drop the old files. The offline `encrypt` and `verify`
commands process annotations alongside object data.

On `main`, a [per-object redirect](/kooler/hosting/#redirect-one-object)
lives in the same header as the object's other metadata. Raft and backups
preserve it with the version. The website can return a 301 after checking
access and reading the header, without streaming the payload.

On `main`, the [default storage class](OPERATIONS.md#bucket-default-storage-class)
lives in the bucket's `.storage-class` file. Raft commits changes to this
file and includes it in backups. Changing the default leaves existing
objects in place. New uploads start on the hot volume.

Since v0.15.0, [local tiers](OPERATIONS.md#local-storage-tiers) pair two Linux
mounts using a random identifier. The mover verifies the source, copies
the complete stored file in 256 KiB blocks and checks its SHA-256 after
sync. It syncs the destination directory before replacing the hot file
with a descriptor containing the digest. The namespace and quota stay
on the hot volume. Backups and Raft transfers carry complete files.

Since v0.22.0, `cluster-tier-live` locks out local campaigns and backups,
checks all three recovery positions, confirms the local follower role
and takes the working tree owner lock. Replication continues while replay
waits. Checkpoint creation resolves the link it pinned, so a concurrent
move can leave an older hot copy until the next compaction.

For both live and stopped placement, the mover switches the committed log link before
the working copy. A crash between the two leaves equivalent bytes at
both paths. Offline collection checks the catalog and marks current
objects, historical versions and the retained Raft log including its
checkpoint and uncommitted suffix before removing unused generations.

On `main`, the [transition size mode](OPERATIONS.md#storage-class-transitions)
and the lifecycle rules share one `.lifecycle` file. Plain XML keeps the
128 KiB default. For `varies_by_storage_class`, the file starts with the
mode name and a newline before the XML. A single rename publishes both
settings. Raft and backups preserve them together. Older builds cannot
read the prefixed format. Before downgrading, resubmit those rules with
`all_storage_classes_128K` and verify the saved mode.

On `main`, `.inventory` stores [inventory schedules](OPERATIONS.md#bucket-inventory),
the installing key ID, destination creation time and last completed period.
Worker zero scans up to 256 entries between requests. Current reports page
through SQLite. All-version reports enumerate object files and version
directories, so their filename lists grow with the bucket. The worker
compresses roughly 1 MiB of CSV at a time and stages the output on disk.

On `main`, [bucket analytics](OPERATIONS.md#bucket-analytics) shares this
worker and keeps its own schedules in `.analytics`. The worker filters
live catalog entries by prefix and object tags. It keeps one count and
13 byte totals per storage class, then stages a single CSV for the day.
It reads no source payloads. Inventory and analytics can use the same
configuration ID independently.

Before publishing, the worker takes the global write lock and rechecks the
rule, both buckets and permissions. On a single server, each report file
publishes separately. In HA, only the leader runs the scan. One Raft entry
commits the files and completed period together. A new leader restarts
unfinished scans. Large reports can delay other writes during publication.

On `main`, [metadata reports](OPERATIONS.md#bucket-metadata-reports) use
one `.metadata` configuration per bucket. Each S3 create or removal
notice adds a file under `.journal/`. Standalone writes the object first,
so a crash between those writes can leave an unrecorded change. HA commits
the journal rows and object change in the same Raft entry. Backups include
both. Expiry scans recheck retention before removing rows. The inventory
and annotation reports read existing generation headers under the store
lock and keep no extra index.

On `main`, the bucket's `.tiering` file holds [archive settings](OPERATIONS.md#intelligent-tiering-configurations).
For `INTELLIGENT_TIERING` versions of at least 128 KiB, a generation's
`.restores` record holds its last access time and optional archive status.
The [download path](src/objects/access_tier.blood) pins the file, acquires
the publication lock and checks the generation again, including history
if a concurrent write replaced it. HA commits the access record through
Raft before streaming. Maintenance preserves the timestamp when moving
deeper into archive. A restore clears the status and resets the timestamp.
These changes leave the payload, ETag and modification time intact.

A [storage class transition](OPERATIONS.md#storage-class-transitions)
rewrites the file under the write lock to update its header. Kooler stages
the complete object and preserves its version ID. In HA, the leader also
replicates the replacement. Changing a large photo's class costs a full
write per replica before any subsequent placement pass.

On `main`, [RestoreObject](OPERATIONS.md#restore-an-archived-object) writes
a small record under `.restores/` using the same generation identity as
object ACLs. The record binds the deadline to the storage class and ETag.
Encrypted stores authenticate it with the existing header format. The
payload, multipart index and catalog entry stay unchanged. HA commits the
record through Raft. Workers check the UTC deadline before opening a
download, so expiry needs no scheduled scan. An open download can finish.
Each generation keeps at most one record. A repeat restore replaces it
and permanent deletion removes it.

With `KOOLER_RESTORE_SECONDS` enabled on `main`, the same record holds the
pending job's earliest completion time, retrieval speed, requested days,
source key and version. A [speed upgrade](OPERATIONS.md#speed-up-a-pending-restore)
atomically replaces the record under the publication lock. HA commits
the new speed and deadline together through Raft. The worker reads the
record when processing the marker, so an upgrade needs no new queue entry.
Kooler syncs a marker under `.restore-jobs/` first. Its name is the generation
hash. The marker lets worker zero find jobs without scanning all grants.
An interrupted standalone write can leave an extra marker. Only a pending
record can open access, and the worker removes obsolete markers.

Since v0.19.0, worker zero checks retry deadlines after each standalone
keep-alive request, once it has released the request locks. This lets a
client poll for an event without delaying its delivery until disconnect.

The worker shares the notification retry loop, checking up to eight queued
items per pass under the publication lock. It checks the current version
and history for the original generation and rechecks the storage class.
In HA the leader commits the new grant, marker removal and completion
notification together. Standalone uses the notification intent journal
to recover an interrupted change. A new leader or a restarted server can
resume from disk without the previous process's queue.

On `main`, [bucket notifications](/kooler/notifications/) and access logs
add separate writes after the source operation. Internal delivery bypasses
the S3 request handler, so writing an event never triggers another event.
Kooler validates every destination and checks for overlapping event and
key filters before replacing `.notification`. It reads the original
single-rule record and stores multiple rules as an ordered JSON array.
Each matching rule has its own queue write and, in HA, its own Raft commit.
The rule index in multi-rule filenames keeps messages from the same
request distinct when they share a destination.

The [notification outbox](src/buckets/outbox.blood) stores the original
message and destination identity in the source bucket's `.events` directory.
HA commits these files with the source change. Each delivery commits the
queue object and removal of its pending file together. A new leader resumes
from the remaining files.

Standalone writes `.intents` before changing a source generation. Under
the publication lock, recovery compares the recorded generation with the
current one and builds messages for changes that took effect. Before serving
requests after a restart, Kooler checks the destination identity, key and
payload digest to recognize a delivery interrupted before acknowledgement.
Both directories use the object store's encryption settings.

On `main`, [lifecycle notifications](/kooler/notifications/#track-lifecycle-changes)
use the same outbox. The scanner checks the event and decoded key filters
before writing an intent. A transition preserves the version and ETag,
so recovery also compares the storage class. The scanner groups up to 16
matching changes and revisits a key if it has more history to process.
HA commits each batch with its pending notifications. The successor
can retry delivery even when the original version has already expired.

An immediate [restore](src/objects/restore.blood) queues initiation and completion
together. Background jobs queue each event separately. Each temporary grant records its source key
and version. Maintenance examines up to 16 grant names per batch, rechecks
the deadline and generation under the publication lock and removes elapsed
grants before delivery. A new restore can also replace an elapsed grant
and report its expiry. Replicating these changes before queue delivery
prevents another leader from reporting the same expiry. Restores leave
the object metadata journal alone.

On `main`, [bucket request metrics](OPERATIONS.md#bucket-request-metrics)
store rules in `.metrics` alongside other bucket settings. Raft and backups
preserve the rules. Each worker replaces its own counter file under
`.staging/metrics/` when a request matches. For downloads the worker
keeps the rule generations selected under lock and records bytes after
streaming ends. Replacing a rule during a download leaves the new
rule's counters untouched. A scrape sums the workers'
counts for the current rule generations. These files stay out of backups
and Raft, so a new leader starts with fresh counters.

On `main`, [storage gauges](OPERATIONS.md#storage-usage) use the local
SQLite catalog. Each voter updates counts and quota bytes in the same
transaction as the current object listing. The first upgrade counts
existing rows once. By default SQLite sums usage in one query and returns
one row to the worker. With bucket labels enabled, Kooler reads one row
per populated bucket and
lists bucket directories to report empty buckets. In HA the leader
checks quorum under the shared publication lock before reading usage.

### How much memory does that take?

The server works through a large PUT in chunks. The operating system
also caches file data. In one [standalone benchmark](benchmarks/README.md#first-baseline),
peak anonymous memory was 5.07 MiB while peak total memory reached 724 MiB.
Use total memory when sizing a container and repeat the benchmark with
your own object sizes and concurrency. Browser downloads buffer the file,
so use an SDK or the CLI for large transfers.

## What changes in a cluster

```text
           S3 service
                │
                ▼
         leader + volume
           /          \
     follower        follower
     + volume        + volume
```

`kooler cluster` runs three Raft voters. A client can reach any voter
through the Service. Followers forward requests to the elected leader,
which runs the same S3 handler as a standalone server.

Since v0.25.0, Kooler embeds the [Helix v0.14.0 external log driver](https://github.com/kool-dev/helix/blob/v0.14.0/docs/PROTOCOL.md#external-logs).
Helix handles elections, log matching, catch-up decisions and quorum
checks. The [Kooler adapter](src/cluster/helix.blood) fences the old
writer and connects Helix to the existing file journal and mutual TLS
transport. A follower must seal the entry and its payload before Helix
can acknowledge it. The leader still needs a current-term majority and
a caught-up catalog before starting the S3 backend.

When a returning voter installs an already committed entry, it saves the
new log position and the confirmed commit together. A conflicting suffix
still requires a durable truncation before replacement. Helix rejects a
replacement learner whose journal already contains entries.

The voter state, peer messages and checkpoint files retain their v0.24.0
formats. No Helix daemon or second database is required. Standalone
servers do not run the consensus driver.

Since v0.25.0, the gateway and standalone server wait up to 350 ms for
the first byte on a new connection. The gateway looks up the leader when the first request bytes
arrive. If the leader disconnects before replying or after a complete
`100 Continue`, the gateway returns `503 ServiceUnavailable`. A partial
interim header or any part of a final response leaves no safe place for
another status line. In those cases the gateway closes the connection.
It never replays a request on a new leader.

After sending its own 503, the gateway shuts down the write side of
the socket and discards up to 1 MiB of incoming data for at most 50 ms.
This lets the client or a forwarding proxy read the error before unread
upload bytes can trigger a TCP reset.

The [Blood gateway](src/server/sockets.blood) forwards signed bytes
unchanged over mutual TLS. It watches both sockets so the client can
wait for `100 Continue` before sending the body. Each worker reads up to
64 KiB at a time from the client and up to 16 KiB from the leader.
Each gateway and the leader's S3 server load their peer certificate
and key once before starting their workers. On `main`, standalone HTTPS
also loads its certificate and key before forking. Invalid credentials
stop startup before any worker accepts requests. Workers share the
initial OpenSSL configuration pages and create their own TLS sessions.
On `main`, the [Blood supervisor](src/server/server.blood) starts workers
and [checks for exits](src/server/process.blood) without consuming the
child's status. It sets a shared drain flag and shuts down the listener
before waiting for active requests. When the grace period ends, it kills
and collects any remaining workers. The supervisor and workers share
one anonymous memory mapping for the flag and HTTP counters.
Each voter asks Linux to disable transparent huge pages before
it starts its child processes. If the kernel refuses, they keep the existing
page policy. Standalone servers and host settings are unchanged.
See the [memory and throughput measurements](benchmarks/README.md#ha-worker-memory).

The leader records the changed files and replicates them to the other
voters over mutual TLS. A successful write requires a majority: the leader
and at least one follower. Reads also require quorum confirmation, so an
isolated former leader can't serve a stale copy of the photo.

In v0.24.0, if neither caught-up follower returns a term during a parallel
heartbeat or append round lasting at least 600 ms, the leader can send
one fresh pair of heartbeats. After an append timeout it probes the
last index and term without advancing the advertised commit. A follower
missing that entry cannot confirm the write. The leader probes only
when more than 600 ms remain before
its election deadline. The leader still needs a current-term majority.
Since v0.17.1, an expired election deadline forces a quorum check even when
client traffic keeps rescheduling the next heartbeat. If the check fails,
the leader steps down.
This retry never resends an append, snapshot or client write. A sustained
outage can take an extra peer timeout to surface as a `503`.

On `main`, an exact multipart completion retry can read the saved receipt
under that same quorum guarantee. The worker holds the exclusive publication
lock from the initial majority check through receipt validation. It skips
the second quorum call and replay-position write only for a successful
receipt lookup with no cleanup, notices or journal entries. New completions
and stale-part removal still go through publication. See the
[encrypted HA measurements](benchmarks/README.md#gateway-and-coordinator-time-on-slow-retries).

On `main`, [Blood](src/cluster/peer_stream.blood) reads and writes the Raft wire
format. A four-byte big-endian length precedes each JSON message, which
can contain up to 4,096 bytes. A file descriptor message gives the exact
number of file bytes that follow. Voters transfer those bytes in chunks
of up to 128 KiB, preserving encrypted headers and authentication tags.
The receiver reads until it has every byte declared in the frame or file
descriptor. An early close fails the transfer, even if TLS shut down
cleanly. The receiver syncs each file before accepting the entry.
For whole files of at least 1 MiB with a stored digest, the follower
reads back and hashes the file while a Blood task syncs the same open
descriptor. Both operations must succeed before the entry can be sealed.
In HA profiles, `follower.receive` includes this overlap and `payload_sync`
counts only time spent syncing separately.

By default, replication starts after the upload finishes. On `main`, HA workers
flush verified uploads of 4 MiB or more to their private staging files
before taking the publication lock. This lets other writes commit during
the flush. The worker still checks conditions under lock, writes the
final metadata and syncs the file before publication.

By default an interrupted transfer starts again at byte zero. On `main`,
[resumable transfers](OPERATIONS.md#resumable-ha-transfers) divide the
immutable file into 4 MiB chunks. For PUTs and uploaded parts, the worker
hashes up to 1,024 chunks after the first before taking the publication
lock. Once it writes the final header, it hashes the first chunk and any
remaining chunks. The SHA-256 manifest covers the internal path, stored
length and ordered chunk digests. This includes the version header and
any encryption metadata. The coordinator can send heartbeats during
this pass. The leader pins and syncs the file and records the manifest
in the same Raft entry.

On retry the follower hashes each complete saved chunk. The sender
checks each digest against its pinned file and sends only missing or
damaged chunks. The follower checks the final manifest, syncs the file
and seals the entry before acknowledging it. The same majority must
store every file in the entry. Checkpoints retain the manifests alongside
the complete files. A retry can reuse one interrupted file per voter.

On `main`, with `KOOLER_HA_CHUNKS=1`, a [temporary sender](src/cluster/upload_stream.blood)
can start after 8 MiB of a PUT or part upload. One sender per leader
reads complete 4 MiB chunks from the growing private file in batches of
up to 16 MiB. It skips the first chunk because publication changes the
header. For encrypted objects it copies the stored ciphertext and tags.
Each follower leaves a hole for the first chunk in `.raft/incoming`.
These bytes can arrive before the request checksum is known. They are
invisible to clients and cannot count toward a majority.

The S3 worker stops the sender before taking the publication lock.
If the sender fell behind, a peer disconnected or the slot was busy,
the regular transfer supplies the missing data. The leader compares
both followers' saved chunk digests with the final file, replacing the
header hole and any mismatches. Each follower verifies the complete
manifest and syncs its file before Raft can use it.

The S3 worker sends the current large file to two dedicated
[receiver processes](src/cluster/chunk_worker.blood) over mutual TLS on
port 9003. When both start at byte zero, the worker reads each 128 KiB
buffer once and writes it to both sockets. A slow peer can delay the
other. Each follower verifies and syncs a private file. Raft can send
heartbeats throughout staging. Only the matching Raft append moves the
file into the log. Staging alone gives the leader no votes.

A serving leader starts one temporary sender per returning voter for
checkpoints and committed entries with chunk manifests. The receiver
[stages the entire entry](src/cluster/transfer_batch.blood) in a private
directory. Raft checks the sender, membership, term, operation, log index,
entry term and file count before installing it. The commit index can
advance while the sender runs. Before the leader starts serving, during
mixed deployments and on a staging miss for a new write, the coordinator
can still stream files directly. This also applies to extra large files
in a new entry.

On `main`, the HA leader can [assemble a multipart object](src/objects/multipart.blood)
before taking the publication lock. This applies in both transfer modes
when the selected parts total at least 4 MiB and each has a SHA-256
digest. A separate lock allows one private assembly at a time. The worker
opens one part at a time, verifies its bytes against the selected digest,
appends the part index and syncs the staging file. With chunk transfers
enabled it also hashes the immutable tail. Other workers can still read,
write, replace parts or abort the upload.

Under the publication lock, the leader confirms quorum and checks
permissions, destination conditions and the current upload again. It
compares the ordered part numbers, sizes, ETags, checksums and SHA-256
digests with the prepared selection before publishing. A replaced part
cannot silently substitute different bytes. If preparation failed, the
normal locked path checks the current state and can rebuild the file.

Since v0.14.0, the leader can also send both followers the part list before
starting its own assembly. This applies to unencrypted chunk transfers
with at least 16 MiB of payload and at most 512 MiB including headers and
the index. A follower may have synced the last part before learning of
its commit. It can use those bytes in a private copy. No client can read
that copy. The follower writes the final header, checks the entire file
against the leader's manifest and syncs it before staging. A mismatch
discards the copy and retries from committed parts. Encrypted assembly
still waits for the authenticated header.

For [multipart completion with chunk transfers](src/cluster/part_reuse.blood), the leader sends
the stored header, upload directory, ordered part numbers and SHA-256
digests. Each follower opens its own immutable parts, regenerates the
part index, and verifies both the index and the full stored manifest.
For plaintext parts the manifest check covers the copied bytes. Encrypted
parts also undergo a plaintext digest check during re-encryption.
It can use recent committed log entries while local replay catches up.
The result is a complete independent file, so deleting upload parts
cannot invalidate a completed object. The publication lock still covers
the final header, follower assembly or transfer and Raft commit. See the
[128 MiB measurements](benchmarks/ha-writes.md#leader-assembly-before-publication).

On `main`, a candidate asks the voter that granted its pre-vote for the
first binding vote. This avoids a second wait on a paused leader while the
other voter is ready to answer. If the ballot times out, the candidate
tries the remaining voter. A higher term ends the campaign. The winner
must commit an entry in its own term before it starts serving S3 requests.

On `main`, each follower applies committed file changes to its own working
directory and SQLite listing index. A separate Blood process does this
work so the voter can still answer heartbeats. Raft replicates the files;
the SQLite database stays local. A write can succeed before the followers
finish indexing it. A new leader waits for its index to catch up before
serving requests.

Since v0.13.0, the offline [usage check](OPERATIONS.md#storage-usage) takes
the owner and publication locks. A stopped voter must have a valid local
replay position at its committed index. The check compares current object
headers, catalog rows and quota totals without changing the replay position.

On `main`, a follower with an existing catalog can group changes for
up to 500 ms from the start of its previous replay. At eight pending
commits it skips this delay. Initial reconstruction and leader promotion
also skip it. The replay process commits up to 256 object changes per
SQLite transaction and saves its position only after the whole replay
is durable. Raft still syncs each entry before acknowledging it.

On restart, each voter checks its saved position against its identity,
cluster generation and the term at that log entry. If the working files
and catalog are clean, it replays only the missing commits. Before changing
the files, a follower clears its saved position and a leader records a
pending write. This lets Kooler detect a crash between installing a file
and updating its SQLite row.

Since v0.17.1, a leader steps down if it can't create, sync or remove that
pending-write record. The request returns `503`, and the voters elect a
leader that rebuilds or replays its working files before serving. If only
the removal failed, the write may already have committed. If the abort
message fails, the coordinator can detect a leftover journal by acquiring
the publication lock without waiting. Three failed probes or three failed
rebuilds trigger a ten-second pause in campaigning on the affected voter.

An interrupted update, missing catalog, invalid position or gap in the log
forces a rebuild from the committed checkpoint and log. Allow minutes for
a full rebuild on a large store, even if a routine restart takes seconds.

Since v0.16.0, [cluster-recovery](OPERATIONS.md#check-ha-recovery-on-main)
asks each coordinator for its local commit and validated catalog position
over the private peer connection. The gateway can forward requests to the
leader while its own catalog rebuilds. A successful S3 read through that
gateway therefore tells you little about the local rebuild. The samples
are sequential and never advance the commit or change a vote.

In v0.12.0, each voter [reads the list of committed files](src/cluster/replay_entry.blood)
in 256 KiB pages. The reader splits the list between complete records and
keeps the original file numbers across pages. The checkpoint format is
unchanged. If a page fails validation, the voter leaves the replay position
unset. The next attempt rebuilds from the committed files. Creating a new
checkpoint still requires an in-memory map of paths.

A voter rebuilding from a Raft checkpoint inserts up to 32
objects per SQL statement. After every 8,192 objects it commits the rows
and checkpoints the SQLite write-ahead log. The voter saves its replay
position only after it has installed the whole checkpoint and applied the
remaining commits. If it crashes partway through, it starts the rebuild
again.

Every voter stores a full copy. For 100 GiB of live objects, plan for at
least 100 GiB **on each voter**, plus space for history, staged uploads,
the Raft log and recovery. Three 100 GiB volumes won't hold 300 GiB of
distinct photos.

On `main`, a follower that runs out of space while receiving an entry
cannot count toward that write's majority. A checkpoint can also fail
after the majority has stored the write. The previous checkpoint and
the committed log still cover the new data. Voters compact independently,
so their checkpoint indexes can differ even when their commit indexes agree.

### When a request fails

| Situation | What your application should do |
| --- | --- |
| One voter stops | Retry transient errors with backoff while the surviving pair elects a leader if needed. Keep the same endpoint. |
| Two voters are unreachable | Expect `503 ServiceUnavailable`. Restore quorum before resuming traffic. |
| The connection drops during PUT | Check the current object and checksum before retrying. The write may have committed before the response was lost. |
| A user deletes the wrong file | Check version history or restore a backup. The cluster replicates deletes too. |

Start with [fresh volumes and peer certificates](deploy/kooler/README.md#three-voter-ha).
For an existing standalone store, copy data through S3 into a new cluster.
A [standalone mirror](OPERATIONS.md#standalone-s3-mirrors) copies current
objects and has no leader election.

On `main`, [bucket replication rules](/kooler/replication/) use this
sender's SQLite queue in standalone mode. In HA, the leader commits a
pending record with each matching object change. It lists destination
fingerprints and a token for that change. Credentials stay in the environment.
The sender opens the committed object, checks quorum and releases the storage
lock before streaming. After delivery it checks quorum again and commits
the receipt only if the token still matches. A new leader resumes pending
copies from Raft. Each destination has its own receipt.

On `main`, the [external S3 client](src/replication/transport.blood) signs the escaped
request path and headers with SigV4. It reads the open file in chunks of
up to 64 KiB, decrypting each block locally when necessary. HTTPS uses a
separate OpenSSL session so a synchronous mirror write can run while the
original client stays connected. A truncated response leaves the write
queued for retry. Repair streams the response into a staging file and
verifies the expected size and digest before replacing local data.

## Where to read the code

The [server](src/server/server.blood) streams requests and takes locks.
[Storage](src/storage/engine.blood) publishes files, and [Helix](src/cluster/helix.blood) coordinates
replication. On `main`, the [catalog](src/storage/catalog.blood) uses Blood's `bsqlite`
package to read and write the existing SQLite tables. Each worker opens
its own connection. A listing reads up to 64 rows at a time from one
snapshot. The [native bindings](development.md#native-dependencies-on-main)
handle OpenSSL operations, socket options and other operating system calls.
See the [build guide](/kooler/development/) for dependencies and tests.
