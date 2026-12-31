---
title: Start here
---

<div class="intro" id="overview">
<small>KOOLER / OBJECT STORAGE</small>
<h1>S3 storage on your own servers</h1>
<p>Keep the S3 client your app already uses. Run Kooler on one Linux machine or use the same image on Kubernetes.</p>
<a href="./docker/">Start with Docker →</a> <a href="./helm/">Install with Helm</a>
</div>

## Why run Kooler?

Say your app lets people upload photos. You want to test the upload in
Docker, see exactly what landed in the bucket, then send a teammate a link
that expires in five minutes. Kooler handles that whole flow on one machine.

The server streams uploads to your disk. It keeps an index in SQLite, so
there's no database service to provision. Open the console to check the
object key and size, or use your SDK to generate a [presigned download
link](/kooler/clients/#presigned-uploads-and-downloads).

[![Kooler console with a list of objects](/kooler/assets/objects.png)](/kooler/docker/#upload-your-first-file)

## Try it with your app

For a local server, set the endpoint to `http://127.0.0.1:9000`, use `us-east-1`
and enable path-style addressing. The [S3 client guide](/kooler/clients/) walks
through uploading, downloading and sharing a file.
Issue a [separate key for each application](/kooler/keys/).

If you're moving an existing workload, check the [S3 operations it uses](/kooler/compatibility/)
first. For example, Kooler can encrypt new objects with a local key, but
an application that requires AWS KMS will need changes.

## Choose where to run it

| Environment | Start here |
| --- | --- |
| One machine | [Docker or Compose](/kooler/docker/) with a persistent volume |
| Kubernetes | [Helm repository](/kooler/helm/) with one storage claim |
| Automatic failover | [Three-voter HA](/kooler/cluster/#three-voter-ha) |

Start with one server if you can tolerate downtime while a host restarts.
If clients need to keep writing after a node fails, read [how the cluster
commits a write](/kooler/architecture/#what-changes-in-a-cluster) before
allocating storage.

Kooler is pre-production. Keep [independent backups](/kooler/operations/).
Examples use **0.17.0**. See [release notes and downloads](https://github.com/kool-dev/kooler/releases/tag/v0.17.0)
and [API coverage](/kooler/compatibility/).

[Source code](https://github.com/kool-dev/kooler) · [Releases](https://github.com/kool-dev/kooler/releases) · [Development checklist](ROADMAP.md)
