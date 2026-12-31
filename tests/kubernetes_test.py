"""Run a real StatefulSet replacement in an isolated, disposable kind cluster."""

import argparse
import json
import os
import secrets
import subprocess
import tempfile
from contextlib import closing, contextmanager
from pathlib import Path

import boto3
from botocore.config import Config


def run(*args):
    return subprocess.check_output(args, env=env, text=True, timeout=240).strip()


def kubectl(*args):
    return run("kubectl", *args)


@contextmanager
def endpoint():
    with subprocess.Popen(
        ["kubectl", "port-forward", "--address=127.0.0.1", "svc/storage", ":9000"],
        env=env,
        stdout=subprocess.PIPE,
        text=True,
    ) as proc:
        try:
            line = proc.stdout.readline()
            assert line.startswith("Forwarding from 127.0.0.1:"), line
            address = line.split()[2]
            with closing(
                boto3.client(
                    "s3",
                    endpoint_url=f"http://{address}",
                    aws_access_key_id="test",
                    aws_secret_access_key=secret,
                    region_name="us-east-1",
                    config=Config(
                        signature_version="s3v4", retries={"max_attempts": 1}
                    ),
                )
            ) as client:
                yield client
        finally:
            proc.terminate()


def claims():
    items = json.loads(kubectl("get", "pvc", "-o", "json"))["items"]
    assert all(item["status"]["phase"] == "Bound" for item in items)
    assert len({item["spec"]["volumeName"] for item in items}) == len(items)
    return {item["metadata"]["name"]: item["metadata"]["uid"] for item in items}


parser = argparse.ArgumentParser()
parser.add_argument(
    "--ha", action="store_true", help="use three kind workers and six PVCs"
)
ha = parser.parse_args().ha
with tempfile.TemporaryDirectory() as tmp:
    env = dict(os.environ, KUBECONFIG=str(Path(tmp, "config")))
    cluster = f"kooler-{secrets.token_hex(4)}"
    secret = secrets.token_hex(32)
    config = Path(tmp, "nodes.yaml")
    config.write_text(
        "kind: Cluster\napiVersion: kind.x-k8s.io/v1alpha4\nnodes:\n- role: control-plane\n"
        + ("- role: worker\n" * 3 if ha else "")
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
        kubectl(
            "create",
            "secret",
            "generic",
            "kooler-credentials",
            "--from-literal=KOOLER_ACCESS_KEY=test",
            f"--from-literal=KOOLER_SECRET_KEY={secret}",
        )
        if ha:
            key, cert = Path(tmp, "key"), Path(tmp, "cert")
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
                cert,
            )
            kubectl(
                "create",
                "secret",
                "tls",
                "kooler-peer",
                f"--key={key}",
                f"--cert={cert}",
            )
        run(
            "helm",
            "install",
            "storage",
            "deploy/kooler",
            "-f",
            "deploy/kooler/values-ha.yaml" if ha else "deploy/kooler/values-small.yaml",
            "--set",
            "coldStorage=2Gi,storage=2Gi,bootstrap=true" if ha else "coldStorage=2Gi",
            "--wait",
            "--timeout",
            "3m",
        )
        if ha:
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
                "3m",
            )
        uid = "jsonpath={.metadata.uid}"
        original_claims = claims()
        assert set(original_claims) == {
            f"{name}-storage-{i}"
            for i in range(3 if ha else 1)
            for name in ("data", "cold")
        }
        original = kubectl("get", "pod", "storage-0", "-o", uid)
        obj = {"Bucket": "kooler-test", "Key": "test"}
        with endpoint() as s3:
            s3.create_bucket(Bucket=obj["Bucket"])
            s3.put_bucket_versioning(
                Bucket=obj["Bucket"], VersioningConfiguration={"Status": "Enabled"}
            )
            version = s3.put_object(**obj, Body=b"older")["VersionId"]
            s3.put_object(**obj, Body=b"current")
        kubectl("delete", "pod", "storage-0", "--wait=true")
        kubectl("wait", "--for=create", "pod/storage-0", "--timeout=90s")
        kubectl("wait", "--for=condition=Ready", "pod/storage-0", "--timeout=120s")
        assert original != kubectl("get", "pod", "storage-0", "-o", uid)
        assert claims() == original_claims
        with endpoint() as s3:
            assert s3.get_object(**obj)["Body"].read() == b"current"
            assert s3.get_object(**obj, VersionId=version)["Body"].read() == b"older"
        run("helm", "uninstall", "storage", "--wait")
        assert claims() == original_claims
        print(
            f"Pod replacement preserved both versions; uninstall retained {len(original_claims)} PVCs"
        )
    finally:
        run("kind", "delete", "cluster", "--name", cluster)
