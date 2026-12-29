<p align="center">
  <a href="https://kool.dev"><img src="launch/kool.png" alt="Kool.dev" width="200"></a>
</p>

# Kooler

Kooler is an S3-compatible object store written in Blood. Point your app's
S3 client at a Linux machine you control. Uploads stream to disk, and you
can browse the same files in the built-in console.

One server needs a persistent directory. If you need automatic failover,
the same image runs a [three-node cluster](https://kool-dev.github.io/kooler/architecture/).

[Documentation](https://kool-dev.github.io/kooler/) · [Docker Compose](https://kool-dev.github.io/kooler/docker/#docker-compose) · [Kubernetes & Helm](https://kool-dev.github.io/kooler/helm/) · [S3 compatibility](https://kool-dev.github.io/kooler/compatibility/)

https://github.com/user-attachments/assets/b53c1237-6ac5-4b78-8c8b-af50207199f8

**Pre-production:** keep independent backups in both modes.

## Run locally

On Linux amd64, start Kooler with a persistent Docker volume:

```sh
export KOOLER_IMAGE=ghcr.io/kool-dev/kooler:0.9.0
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
On `main`, use [Access keys](https://kool-dev.github.io/kooler/keys/) to give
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
