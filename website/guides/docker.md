# Docker

The public image runs on Linux amd64 and arm64. You can pull it without a GitHub
account or a checkout of this repository.

For a quick trial, run `docker pull ghcr.io/kool-dev/kooler`. Docker uses
the `latest` tag. Pin a version as shown below to keep deployments repeatable.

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

The readiness check prints `ready` once the server starts. If it stays
silent, check `docker logs kooler`. Save the generated secret in a password
manager. This account has full access
to every bucket. Reuse the same credentials when you recreate the container.
`docker stop kooler` stops the server. `docker start kooler` starts it again
with the same `kooler-data` volume.

## Upload your first file

Open the [console](http://127.0.0.1:9000/.kooler/) and sign in with
`KOOLER_ACCESS_KEY` and `KOOLER_SECRET_KEY`. Create a bucket, open it and
choose **Upload file**. You can filter, download and delete objects there.

![Kooler console showing files in the launch-assets bucket](/kooler/assets/objects.png)

The console keeps credentials in page memory and signs requests with Web
Crypto. Use `localhost`, `127.0.0.1` or HTTPS. Browser downloads buffer the
file in memory, so use the [AWS CLI or an SDK](/kooler/clients/)
for large transfers.

## Docker Compose

Run one example at a time. Both bind port 9000 and use separate volumes.
Export the credentials from the Docker example first.
From the repository root, run:

```sh
export KOOLER_IMAGE=ghcr.io/kool-dev/kooler:0.24.0
docker compose pull
docker compose up -d --wait
curl -fsS http://127.0.0.1:9000/.kooler/ready
```

To add Kooler to an existing project, paste this service and volume into
your Compose file. The repository's [compose.yaml](https://github.com/kool-dev/kooler/blob/main/compose.yaml) also lets
you override the image and set a metrics token.

```yaml
services:
  kooler:
    image: ghcr.io/kool-dev/kooler:0.24.0
    environment:
      KOOLER_ACCESS_KEY: ${KOOLER_ACCESS_KEY:?set KOOLER_ACCESS_KEY}
      KOOLER_SECRET_KEY: ${KOOLER_SECRET_KEY:?set KOOLER_SECRET_KEY}
    ports:
      - "127.0.0.1:9000:9000"
    volumes:
      - objects:/data
    read_only: true
    cap_drop: [ALL]
    security_opt: [no-new-privileges:true]
    restart: unless-stopped
    stop_grace_period: 35s
volumes:
  objects:
```

`docker compose down` keeps the `objects` volume. **`docker compose down -v`
deletes the volume and its data.**
