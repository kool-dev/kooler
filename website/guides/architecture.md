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

On `main`, standalone servers with multiple workers use a file lock on
`.catalog-open` to queue writers for SQLite's single WAL writer slot.
Each worker takes the lock for the quota reservation and again for the
index update. It releases the lock after each commit or rollback, so
other workers can use the catalog during the file rename and directory
sync. An interrupted publication still leaves a durable intent for
restart recovery. HA already serializes publication under its global
lock and skips this extra step.

On `main`, [transformed responses](OPERATIONS.md#return-a-transformed-object)
use `.responses/<route>` inside a bucket. The initial record binds a
random route and the hash of a 256-bit token to the reader credential,
source generation and expiry. A signed callback must match the record
and have permission on the source key. The worker checks these conditions
before accepting a body and again under the publication lock.

The server streams the body into a private stage using the store's
encryption settings. It checks the supplied digests and reads the stage
back before publication. One atomic rename replaces the pending record
with the response and removes the token hash. The first successful
writer wins. HA commits that replacement through Raft. A GET pins the
file, releases the locks, verifies its SHA-256 and streams the body.
Clients receive no partial callback data while the writer is uploading.
The response never enters the listing index, external mirror queue or
backups. As with objects, encryption leaves header metadata readable.

On `main`, [GetObjectTorrent](OPERATIONS.md#download-a-torrent-file)
pins the current generation under the same locks as GET. The worker
releases the locks before reading up to 64 KiB at a time. It checks the
multipart index and computes the stored payload digest and BitTorrent
piece hashes in one pass over the plaintext. SHA-1 identifies 256 KiB
pieces in the torrent. Kooler checks storage integrity separately with
SHA-256 or a legacy MD5 ETag. A mismatch returns 500 before any metainfo
leaves the server. At the size limit, the piece hashes occupy 400 KiB.
Each request generates its own response without writing files or Raft
entries. Download counters measure the metainfo bytes.

On `main`, [S3 Select](OPERATIONS.md#query-an-object) pins the same file
as a GET. In HA, the leader checks quorum first. The worker releases the
locks before processing 64 KiB blocks. The [Blood query parser](src/objects/select_plan.blood)
builds a plan for one object. On `main`, it records which comparison to
run next for each true or false result in a `WHERE` clause. The worker
follows these branches in order, skipping unnecessary comparisons without
building an expression tree for each row. The parser pushes `NOT` down to
individual tests and reverses the branches for negated groups. Comparisons
with null stay unknown under negation, so only an explicit [null test](OPERATIONS.md#filter-null-values)
can match a null value directly. Queries never run against SQLite. The
[streaming reader](src/objects/select_stream.blood) carries partial records
between blocks, checks encrypted blocks before decoding and frames results
with CRC32 checksums. A slow client occupies a worker until the query ends.

On `main`, [aggregate queries](OPERATIONS.md#calculate-aggregates) keep
one accumulator per result column. Each matching row updates the counts,
sums or extrema before the worker discards it. Floating-point sums use
compensated summation to reduce rounding error. The worker emits a single
row after the scan completes, including for an empty input.

On `main`, the [Blood BZIP2 decoder](src/objects/select_bzip.blood) reads
compressed bytes through the same authenticated object reader. It stores one
transform block of up to 900,000 entries, with the byte and its inverse
Burrows-Wheeler index packed into one 32-bit word. Run-length expansion
feeds the parser at most 64 KiB at a time. The decoder verifies each block
CRC and the combined CRC at the end of each member. `LIMIT` can finish a
query before it reaches those checks. A successful limited query therefore
doesn't verify the whole file.

For [ScanRange](OPERATIONS.md#split-a-select-query-by-byte-range) on `main`,
the worker seeks one byte before the requested start. If that byte is a
newline, the next row starts inside the range. Otherwise the worker skips
the partial row before decoding UTF-8. It reads through the newline of the
last eligible row or EOF. CSV queries with `USE` or `IGNORE` also read the
original header. Encrypted reads authenticate each touched block.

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

On `main`, `.accelerate` holds the bucket's [acceleration setting](OPERATIONS.md#bucket-acceleration).
An absent file means the setting is unset. PUT atomically replaces the
file with `Enabled` or `Suspended`. Raft and backups preserve the value.
The gateway and transfer workers use the same routes in either state.

On `main`, [website settings](OPERATIONS.md#bucket-website-configuration)
live alongside the bucket's other configuration files. HA replicates updates
and deletions through Raft. A backup includes the settings as they stood
at the backup point.

The optional [website hostname](/kooler/hosting/) shares the same listener.
Kooler selects the host before console or S3 dispatch. Each website request
checks quorum in HA, then checks the [request payment setting](OPERATIONS.md#bucket-request-payment)
and public access rules under the bucket lock. Raft and backups preserve
the `.request-payment` marker that blocks anonymous requests.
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
Listings scan the version's annotation headers and sort by name.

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
objects in place. `INTELLIGENT_TIERING` uses the same volume as `STANDARD`.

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
write per replica and leaves the photo on the same volume.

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

The worker shares the notification retry loop, checking up to eight queued
items per pass under the publication lock. It checks the current version
and history for the original generation and rechecks the storage class.
In HA the leader commits the new grant, marker removal and completion
notification together. Standalone uses the notification intent journal
to recover an interrupted change. A new leader or a restarted server can
resume from disk without the previous process's queue.

On `main`, each [SELECT restore](OPERATIONS.md#query-an-archive) stores its
request, caller, source generation and destination bucket creation time in
`.restore-jobs/<id>.select`. The record uses the same encryption and checksum
format as the notification queue. Worker zero opens the source under the
publication lock, releases the lock and streams matching rows into a staging
file. Long queries can delay other jobs on that worker.

Before publication the worker checks the generation, permissions and
destination again. HA commits the result and job removal together. After
a standalone crash, the worker skips an existing result key. An interrupted
scan restarts from the beginning. No partial result is visible to readers.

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

On `main`, the gateway looks up the leader when the first request bytes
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

Replication starts after the upload finishes. On `main`, HA workers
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

On `main`, the S3 worker sends the current large file to two dedicated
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

For [multipart completion](src/cluster/part_reuse.blood), the leader sends
the stored header, upload directory, ordered part numbers and SHA-256
digests. Each follower opens its own immutable parts, regenerates the
part index, and verifies both the index and the full stored manifest.
For plaintext parts the manifest check covers the copied bytes. Encrypted
parts also undergo a plaintext digest check during re-encryption.
It can use recent committed log entries while local replay catches up.
The result is a complete independent file, so deleting upload parts
cannot invalidate a completed object. The publication lock still covers
assembly and transfer. The [roadmap](ROADMAP.md#large-object-replication-proposal)
tracks staging during upload.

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

An interrupted update, missing catalog, invalid position or gap in the log
forces a rebuild from the committed checkpoint and log. Allow minutes for
a full rebuild on a large store, even if a routine restart takes seconds.

On `main`, a voter rebuilding from a Raft checkpoint inserts up to 32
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
[Storage](src/storage/engine.blood) publishes files, and [Raft](src/cluster/raft.blood) coordinates
replication. On `main`, the [catalog](src/storage/catalog.blood) uses Blood's `bsqlite`
package to read and write the existing SQLite tables. Each worker opens
its own connection. A listing reads up to 64 rows at a time from one
snapshot. The [native bindings](development.md#native-dependencies-on-main)
handle OpenSSL operations, socket options and other operating system calls.
See the [build guide](/kooler/development/) for dependencies and tests.
