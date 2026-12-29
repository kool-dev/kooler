"""Exercise real leader loss, follower routing and quorum loss in disposable kind workers."""

import json
import os
import secrets
import subprocess
import tempfile
import time
import urllib.request
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError


def run(*args):
    return subprocess.check_output(args, env=env, text=True, timeout=300).strip()


def kube(*args):
    return run("kubectl", *args)


def state(pod):
    return json.loads(kube("exec", pod, "--", "/kooler", "cluster-status"))


@contextmanager
def connect(pod):
    with subprocess.Popen(
        ["kubectl", "port-forward", "--address=127.0.0.1", f"pod/{pod}", ":9000"],
        env=env,
        stdout=subprocess.PIPE,
        text=True,
    ) as proc:
        try:
            line = proc.stdout.readline()
            assert line.startswith("Forwarding from 127.0.0.1:"), line
            with closing(
                boto3.client(
                    "s3",
                    endpoint_url=f"http://{line.split()[2]}",
                    aws_access_key_id="test",
                    aws_secret_access_key=secret,
                    region_name="us-east-1",
                    config=Config(
                        signature_version="s3v4",
                        retries={"max_attempts": 0},
                        read_timeout=15,
                    ),
                )
            ) as client:
                yield client
        finally:
            proc.terminate()


def ready(client, exclude=None):
    end = time.monotonic() + 45
    while time.monotonic() < end:
        try:
            with urllib.request.urlopen(
                client.meta.endpoint_url + "/.kooler/ready", timeout=3
            ) as resp:
                leader = resp.headers["X-Kooler-Leader"]
                if leader and leader != exclude:
                    return leader
        except OSError:
            pass
        time.sleep(0.25)
    raise AssertionError(f"no quorum-ready leader via {client.meta.endpoint_url}")


@contextmanager
def pause(*pods):
    with ExitStack() as stack:
        for pod in pods:
            node = workers[pod]
            assert node.startswith(cluster + "-worker")
            run("docker", "pause", node)
            stack.callback(run, "docker", "unpause", node)
        yield


with tempfile.TemporaryDirectory() as tmp:
    env = dict(os.environ, KUBECONFIG=str(Path(tmp, "config")))
    cluster = f"kooler-ha-{secrets.token_hex(4)}"
    secret = secrets.token_hex(32)
    config = Path(tmp, "nodes.yaml")
    config.write_text(
        "kind: Cluster\napiVersion: kind.x-k8s.io/v1alpha4\nnodes:\n- role: control-plane\n"
        + "- role: worker\n" * 3
    )
    key, crt = Path(tmp, "tls.key"), Path(tmp, "tls.crt")
    run(
        "openssl",
        "req",
        "-x509",
        "-newkey",
        "ec",
        "-pkeyopt",
        "ec_paramgen_curve:prime256v1",
        "-nodes",
        "-days",
        "1",
        "-subj",
        "/CN=kooler-peer",
        "-addext",
        "subjectAltName=DNS:kooler-peer",
        "-keyout",
        key,
        "-out",
        crt,
    )
    try:
        run(
            "kind",
            "create",
            "cluster",
            "--name",
            cluster,
            "--config",
            config,
            "--image",
            "kindest/node:v1.34.0",
        )
        run("kind", "load", "docker-image", "--name", cluster, "kooler:local")
        kube("create", "secret", "tls", "kooler-peer", f"--cert={crt}", f"--key={key}")
        encryption = Path(tmp, "key")
        encryption.write_bytes(os.urandom(32))
        kube("create", "secret", "generic", "test-sse", f"--from-file=key={encryption}")
        kube(
            "create",
            "secret",
            "generic",
            "kooler-credentials",
            "--from-literal=KOOLER_ACCESS_KEY=test",
            f"--from-literal=KOOLER_SECRET_KEY={secret}",
        )
        run(
            "helm",
            "install",
            "storage",
            "deploy/kooler",
            "-f",
            "deploy/kooler/values-ha.yaml",
            "--set",
            "storage=2Gi,bootstrap=true,encryptionSecret=test-sse",
            "--wait",
            "--timeout",
            "150s",
        )
        workers = {
            p["metadata"]["name"]: p["spec"]["nodeName"]
            for p in json.loads(kube("get", "pods", "-o", "json"))["items"]
        }
        assert len(set(workers.values())) == 3
        assert len(json.loads(kube("get", "pvc", "-o", "json"))["items"]) == 3
        with ExitStack() as stack:
            clients = {pod: stack.enter_context(connect(pod)) for pod in workers}
            leader = ready(next(iter(clients.values())))
            a, b = [pod for pod in clients if pod != leader]
            s3 = clients[a]
            bucket = "ha-test"
            obj = {"Bucket": bucket, "Key": "test/ü +%.txt"}
            s3.create_bucket(Bucket=bucket)
            # Take a follower offline immediately before the first checkpoint.
            # It must install the checkpoint to rejoin, because its next log
            # entry has already been compacted away on both live members.
            for i in range(121):
                s3.put_object(Bucket=bucket, Key="checkpoint", Body=str(i).encode())
            assert state(leader)["base"] == 0
            with pause(b):
                for i in range(121, 129):
                    s3.put_object(Bucket=bucket, Key="checkpoint", Body=str(i).encode())
                committed = state(leader)
                assert committed["base"] >= 128
            ready(clients[b])
            for _ in range(60):
                recovered = state(b)
                if recovered["base"] and recovered["commit"] >= committed["commit"]:
                    break
                time.sleep(0.25)
            else:
                raise AssertionError(
                    ("checkpoint recovery failed", recovered, committed)
                )
            print("Checkpoint installed on returning voter", b, flush=True)
            leader = ready(s3)
            a, b = [pod for pod in clients if pod != leader]
            s3 = clients[a]
            s3.put_bucket_versioning(
                Bucket=bucket, VersioningConfiguration={"Status": "Enabled"}
            )
            body = os.urandom(1100000)
            saved = s3.put_object(
                **obj, Body=body, Metadata={"first": "value"}, Tagging="color=red"
            )
            assert saved["ServerSideEncryption"] == "AES256"
            version = saved["VersionId"]
            url = s3.generate_presigned_url("get_object", Params=obj)
            upload = dict(
                **obj, UploadId=clients[b].create_multipart_upload(**obj)["UploadId"]
            )
            etag = s3.upload_part(**upload, PartNumber=1, Body=b"after")["ETag"]
            print("Pausing leader", leader, flush=True)
            with pause(leader):
                new = ready(s3, leader)
                print("New leader", new, flush=True)
                with urllib.request.urlopen(url, timeout=15) as response:
                    assert response.read() == body
                assert s3.get_object(**obj)["Body"].read() == body
                assert (
                    s3.get_object(Bucket=bucket, Key="checkpoint")["Body"].read()
                    == b"128"
                )
                clients[b].complete_multipart_upload(
                    **upload,
                    MultipartUpload={"Parts": [{"PartNumber": 1, "ETag": etag}]},
                )
                assert s3.get_object(**obj)["Body"].read() == b"after"
            # A TCP reset during demotion terminates kubectl port-forward.
            # Wait for the old backend to be fenced before opening a new
            # tunnel; still require the resumed voter to forward a real GET.
            term = state(new)["term"]
            for _ in range(60):
                if state(leader)["term"] >= term:
                    break
                time.sleep(0.25)
            else:
                raise AssertionError(f"{leader} did not observe term {term}")
            clients[leader] = stack.enter_context(connect(leader))
            assert ready(clients[leader], leader) == new
            assert (
                clients[leader].get_object(**obj, VersionId=version)["Body"].read()
                == body
            )
            with pause(*(p for p in clients if p != new)):
                try:
                    clients[new].put_object(**obj, Body=b"minority")
                    raise AssertionError("accepted minority write")
                except ClientError as exc:
                    assert exc.response["ResponseMetadata"]["HTTPStatusCode"] == 503
                try:
                    clients[new].get_object(**obj)
                    raise AssertionError("served a minority read")
                except ClientError as exc:
                    assert exc.response["ResponseMetadata"]["HTTPStatusCode"] == 503
            ready(s3)
            assert s3.get_object(**obj)["Body"].read() == b"after"
            s3.delete_object(**obj)
            assert len(s3.list_object_versions(Bucket=bucket)["DeleteMarkers"]) == 1
        run(
            "helm",
            "upgrade",
            "storage",
            "deploy/kooler",
            "--reuse-values",
            "--set",
            "bootstrap=false",
            "--wait",
            "--timeout",
            "220s",
        )
        kube("rollout", "status", "statefulset/storage", "--timeout=200s")
        with connect("storage-0") as s3:
            ready(s3)
            assert len(s3.list_object_versions(Bucket=bucket)["DeleteMarkers"]) == 1
            assert s3.get_object(**obj, VersionId=version)["Body"].read() == body
            assert s3.head_object(**obj, VersionId=version)["Metadata"] == {
                "first": "value"
            }
            assert s3.get_object_tagging(**obj, VersionId=version)["TagSet"] == [
                {"Key": "color", "Value": "red"}
            ]
            assert (
                s3.get_object(Bucket=bucket, Key="checkpoint")["Body"].read() == b"128"
            )
        print(
            "HA leader failover, multipart recovery, minority refusal and rolling restart passed"
        )
    except Exception:
        subprocess.run(
            ["kubectl", "get", "pods,pvc", "-o", "wide"],
            env=env,
            timeout=20,
            check=False,
        )
        subprocess.run(
            [
                "kubectl",
                "logs",
                "-l",
                "app.kubernetes.io/name=kooler",
                "--prefix",
                "--tail=15",
            ],
            env=env,
            timeout=25,
            check=False,
        )
        raise
    finally:
        run("kind", "delete", "cluster", "--name", cluster)
