---
title: Start here
---

<div class="intro">
<small>KOOLER / OBJECT STORAGE</small>
<h1>Store your first object</h1>
<p>Run an S3-compatible server on Linux, then upload a file from your browser or an existing S3 client. The same image runs on Kubernetes.</p>
<a href="./docker/">Start with Docker →</a> <a href="./helm/">Install with Helm</a>
</div>

## Connect your app

For a local server, set the endpoint to `http://127.0.0.1:9000`, use `us-east-1`
and enable path-style addressing. The [S3 client guide](/kooler/clients/) walks
through uploading, downloading and sharing a file.
On `main`, issue a [separate key for each application](/kooler/keys/).

[![Kooler console with a list of objects](/kooler/assets/objects.png)](/kooler/docker/#upload-your-first-file)

## Choose where to run it

| Environment | Start here |
| --- | --- |
| One machine | [Docker or Compose](/kooler/docker/) with a persistent volume |
| Kubernetes | [Helm repository](/kooler/helm/) with one storage claim |
| Automatic failover | [Experimental HA](/kooler/cluster/#three-voter-ha-experimental) with three voters |

Kooler is pre-production. Keep [independent backups](/kooler/operations/).
Examples use release **0.9.0**. Check [API coverage](/kooler/compatibility/)
for features available only on `main`.
