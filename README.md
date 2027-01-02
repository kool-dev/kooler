<div align="center">

<a href="https://kool.dev">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="brand/kooler-dark.svg">
    <img src="brand/kooler.svg" alt="Kooler" width="320">
  </picture>
</a>

**S3-compatible object storage on your own servers**

[Get started](#run-locally) · [Docs](https://kool-dev.github.io/kooler/) · [Docker Compose](https://kool-dev.github.io/kooler/docker/#docker-compose) · [Kubernetes & Helm](https://kool-dev.github.io/kooler/helm/) · [S3 compatibility](https://kool-dev.github.io/kooler/compatibility/)

</div>

https://github.com/user-attachments/assets/dfd4d287-df2d-4883-8b3a-b43fa1a362b2

> [!WARNING]
> Kooler is in pre-production. Keep independent backups in both single-node and cluster mode.

Kooler is written in [Blood](https://github.com/anomalyco/blood). Point your
app’s S3 client at a Linux server you control. Kooler streams uploads to disk
and lets you browse them in the built-in console.

Start with one server and a persistent directory. For automatic failover,
run the same image on a [three-node cluster](https://kool-dev.github.io/kooler/architecture/).

## Run locally

See the [v0.24.0 release notes, binaries and checksums](https://github.com/kool-dev/kooler/releases/tag/v0.24.0).
Before upgrading, review the [retired S3 operations](OPERATIONS.md#retired-s3-operations)
and [S3 Select migration](OPERATIONS.md#upgrading-from-a-build-with-s3-select).
Choose [Linux amd64 or arm64](website/guides/development.md#linux-release-archives)
or [standalone on Apple Silicon](website/guides/development.md#macos-on-apple-silicon)
with Homebrew OpenSSL.

To run the Linux amd64 or arm64 image with a persistent Docker volume:

```sh
export KOOLER_IMAGE=ghcr.io/kool-dev/kooler:0.24.0
export KOOLER_ACCESS_KEY=local
export KOOLER_SECRET_KEY="$(openssl rand -hex 32)"

docker run -d --name kooler \
  -p 127.0.0.1:9000:9000 \
  -e KOOLER_ACCESS_KEY -e KOOLER_SECRET_KEY \
  -v kooler-data:/data \
  "$KOOLER_IMAGE"

curl --retry 6 --retry-all-errors --retry-delay 1 -fs http://127.0.0.1:9000/.kooler/ready
```

Save the generated secret in a password manager. These credentials have full access.
Use [Access keys](https://kool-dev.github.io/kooler/keys/) to give
each app read-only or read/write access to selected buckets.

## Upload a file

Open the [console](http://127.0.0.1:9000/.kooler/), sign in with `KOOLER_ACCESS_KEY`
and `KOOLER_SECRET_KEY`, create a bucket and choose **Upload file**.

![Kooler object browser](launch/objects.png)

## Use an S3 client

Point your client at `http://127.0.0.1:9000` with region `us-east-1`, path-style
addressing and Signature V4. Try AWS CLI v2 in the same shell:

```sh
export AWS_ACCESS_KEY_ID="$KOOLER_ACCESS_KEY"
export AWS_SECRET_ACCESS_KEY="$KOOLER_SECRET_KEY"
export AWS_DEFAULT_REGION=us-east-1
export AWS_ENDPOINT_URL_S3=http://127.0.0.1:9000
aws s3 mb s3://example
printf 'hello from Kooler\n' | aws s3 cp - s3://example/hello.txt
aws s3 cp s3://example/hello.txt -
```

See the [client guide](https://kool-dev.github.io/kooler/clients/) for presigned URLs,
[configuration](https://kool-dev.github.io/kooler/configuration/) for server settings,
and [operations](https://kool-dev.github.io/kooler/operations/) for backups and recovery.
[Monitor storage in Prometheus and Grafana](OPERATIONS.md#storage-usage)
with optional per-bucket usage and quota panels.

## License

Kooler is available under the [MIT License](LICENSE).
