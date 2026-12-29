# Access keys

Give each application its own access key and secret. You can revoke one
application without changing credentials for the others.

**Version:** the console, multiple buckets and permission edits require
`main`. Release 0.9.0 supports single-bucket keys through the standalone CLI.

## Create a key in the console

1. Sign in at `/.kooler/` with the server's `KOOLER_ACCESS_KEY` and
   `KOOLER_SECRET_KEY`. Use HTTPS or loopback.
2. Select **Access keys**. Enter an identifier such as `reports-reader`.
3. Choose a permission and enter `photos,reports` for two specific buckets,
   or `*` for **every current and future bucket**.
4. Select **Create key**. Copy the secret into your secret manager before
   closing the dialog. It is displayed once.

| Permission | What the application can do |
| --- | --- |
| Read only | List accessible buckets, list objects and download current objects. |
| Read, write and delete | Read, upload, overwrite and delete objects, including bulk deletes and multipart uploads. |

Neither preset grants bucket administration, version management or access
to key management. [Bucket policies](OPERATIONS.md#bucket-policies) can grant
additional permissions. Explicit denies take priority. Review those policies
before reusing an access key name.

Select **Edit** to change a key's permissions without changing its secret or
expiry. **Revoke** stops future signed requests, including presigned links.
To rotate a secret, create a replacement key, switch your client, verify
access and then revoke the old key.

## Standalone CLI

Run the CLI with the server's data directory and environment. For example:

```sh
kooler user-add reports-reader photos,reports read
kooler user-add uploader '*' write
kooler user-list
kooler user-set uploader photos write
kooler user-remove uploader
```

`user-add` prints JSON containing `access` and `secret`. Keep that output
private. Add a lifetime in seconds (1–86400) for temporary SDK credentials:

```sh
kooler user-add export-job reports read 3600
```

Pass the returned `token` to the SDK as the session token. The console
accepts permanent credentials only. `user-list` returns JSON with identifiers,
expiry times and policy statements. `user-set` replaces the entire key policy,
including any custom statements. Use it to upgrade older single-bucket keys
to support filtered bucket discovery.

## Command line for HA

Send signed requests to the normal service endpoint. Never edit a voter
volume. With a current curl and a protected netrc file containing the
administrator credentials for the endpoint host:

```sh
export KOOLER_URL=https://storage.example.com
keys() {
  curl --fail-with-body --silent --show-error \
    --netrc-file "$HOME/.kooler-netrc" --aws-sigv4 aws:amz:us-east-1:s3 \
    "$KOOLER_URL/.kooler/keys" "$@"
}
keys
keys --data '["user-add","reports-reader","photos,reports","read"]'
keys --data '["user-set","reports-reader","reports","read"]'
keys --data '["user-remove","reports-reader"]'
```

Kooler replicates changes through Raft. Protect the data directory and all
voter volumes: the server stores signing secrets in plaintext even when
object encryption is enabled. Kooler backups exclude these keys. Issue new
keys after restoring a backup.
