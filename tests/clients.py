import configparser
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from s3 import server

with tempfile.TemporaryDirectory() as tmp, server(tmp) as (client, url):
    bucket = "client-test"
    env = dict(
        os.environ,
        AWS_ACCESS_KEY_ID="local",
        AWS_SECRET_ACCESS_KEY="test-secret",
        AWS_ENDPOINT_URL_S3=url,
        AWS_DEFAULT_REGION="us-east-1",
        AWS_EC2_METADATA_DISABLED="true",
    )
    # Ceph's ListBuckets pagination case starts with an empty account.
    clients = sys.argv[1:]
    prepared = False
    for name in sorted(clients, key=lambda item: item != "ceph"):
        if name != "ceph" and not prepared:
            client.create_bucket(Bucket=bucket)
            prepared = True
        if name == "php":
            subprocess.run(["php", "tests/php/test.php", url], check=True, env=env)
        elif name == "go":
            subprocess.run(["go", "run", ".", url], cwd="tests/go", check=True, env=env)
        elif name == "terraform":
            with tempfile.TemporaryDirectory() as work:
                shutil.copy("tests/terraform/main.tf", work)
                for command in (
                    ["init"],
                    ["apply", "-auto-approve"],
                    ["output", "-raw", "round_trip"],
                ):
                    result = subprocess.check_output(
                        ["terraform", *command], env=env, cwd=work, text=True
                    )
                assert result == "saved"
                assert (
                    client.head_object(Bucket=bucket, Key="state/terraform.tfstate")[
                        "ContentLength"
                    ]
                    > 0
                )
                print("Terraform state and locking passed")
        elif name == "rclone":
            remote = f":s3:{bucket}/rclone/file"
            opts = [
                "--config",
                os.devnull,
                "--s3-provider",
                "Other",
                "--s3-endpoint",
                url,
                "--s3-env-auth",
                "--s3-region",
                "us-east-1",
                "--retries",
                "1",
            ]
            subprocess.run(
                ["rclone", "rcat", remote, *opts], env=env, input=b"test", check=True
            )
            assert (
                subprocess.check_output(["rclone", "cat", remote, *opts], env=env)
                == b"test"
            )
            print("rclone passed")
        elif name == "ceph":
            repo = Path(os.environ["S3_TESTS"]).resolve()
            cfg = (repo / "s3tests.conf.SAMPLE").read_text()
            cfg = cfg.replace("host = localhost", "host = 127.0.0.1").replace(
                "port = 8000", f"port = {url.split(':')[-1]}"
            )
            cfg = cfg.replace("0555b35654ad1656d804", "local").replace(
                "h7GhxuBLTrlhVUyxSPUKUV8r/2EI4ngqJxD7iBdBYLhwluN30JaT3Q==",
                "test-secret",
            )
            path = Path(tmp, ".tests.conf")
            path.write_text(cfg)
            config = configparser.RawConfigParser()
            config.read(path)
            # The Ceph fixtures enumerate buckets under the alternate identities
            # before and after even single-user cases.
            users = [
                {
                    "access": config[section]["access_key"],
                    "secret": config[section]["secret_key"],
                    "Statement": [
                        {
                            "Effect": "Allow",
                            "Action": ["s3:ListAllMyBuckets"],
                            "Resource": ["*"],
                        }
                    ],
                }
                for section in (
                    "s3 alt",
                    "s3 tenant",
                    "iam",
                    "iam root",
                    "iam alt root",
                )
            ]
            Path(tmp, ".users.json").write_text(json.dumps(users))
            env["S3TEST_CONF"] = str(path)
            cases = Path("tests/ceph.txt").read_text().split()
            subprocess.run(
                [
                    "uv",
                    "run",
                    "--no-project",
                    "--with-requirements",
                    "requirements.txt",
                    "pytest",
                    "-q",
                    "--tb=short",
                    *[
                        f"s3tests/functional/test_{module or 's3'}.py::test_{test}"
                        for module, _, test in (case.rpartition(":") for case in cases)
                    ],
                ],
                env=env,
                cwd=repo,
                check=True,
            )
        else:
            raise ValueError(name)
