"""Smoke-test the actual image as a non-root user on a read-only filesystem."""

import os
import subprocess
import tempfile
import uuid

name = "kooler-test-" + uuid.uuid4().hex
env = dict(
    os.environ, KOOLER_ACCESS_KEY="docker-test", KOOLER_SECRET_KEY="docker-secret"
)
cmd = [
    "docker",
    "run",
    "--rm",
    "--name",
    name,
    "--publish",
    "127.0.0.1::9000",
    "--read-only",
    "--cap-drop",
    "ALL",
    "--tmpfs",
    "/data:rw,nosuid,nodev,noexec,size=4m,uid=65532,gid=65532,mode=0700",
    "-e",
    "KOOLER_ACCESS_KEY",
    "-e",
    "KOOLER_SECRET_KEY",
    "kooler:local",
]
proc = subprocess.Popen(cmd, env=env, stderr=subprocess.PIPE, text=True)
try:
    line = proc.stderr.readline()
    if "catalog rebuilt" in line:
        line = proc.stderr.readline()
    assert "Kooler: http" in line, line
    subprocess.run(["docker", "exec", name, "/kooler", "health"], check=True)
    endpoint = subprocess.check_output(
        ["docker", "port", name, "9000/tcp"], text=True
    ).strip()
    env.update(
        AWS_ACCESS_KEY_ID=env["KOOLER_ACCESS_KEY"],
        AWS_SECRET_ACCESS_KEY=env["KOOLER_SECRET_KEY"],
        AWS_MAX_ATTEMPTS="1",
        AWS_PAGER="",
        AWS_DEFAULT_REGION="us-east-1",
    )

    def aws(*args, success=True):
        return subprocess.run(
            ["aws", "--endpoint-url", "http://" + endpoint, "s3api", *args],
            capture_output=True,
            env=env,
            timeout=30,
            check=success,
        )

    bucket = ["--bucket", "docker-test"]
    key = [*bucket, "--key", "protected"]
    aws("create-bucket", *bucket)
    with tempfile.NamedTemporaryFile() as body:
        body.write(b"committed")
        body.flush()
        aws("put-object", *key, "--body", body.name)
        body.truncate(6 * 1024 * 1024)
        body.flush()
        failed = aws("put-object", *key, "--body", body.name, success=False)
        assert failed.returncode != 0
    with tempfile.NamedTemporaryFile() as saved:
        aws("get-object", *key, saved.name)
        assert saved.read() == b"committed"
        saved.seek(0)
        saved.write(b"recovered")
        saved.truncate()
        saved.flush()
        aws("put-object", *key, "--body", saved.name)
        aws("get-object", *key, saved.name)
        saved.seek(0)
        assert saved.read() == b"recovered"
    subprocess.run(["docker", "exec", name, "/kooler", "health"], check=True)
    subprocess.run(["docker", "exec", name, "/kooler", "verify"], check=True)
finally:
    if proc.poll() is None:
        subprocess.run(["docker", "stop", "--timeout", "10", name], check=False)
    assert proc.wait(timeout=15) == 0, proc.stderr.read()
print("Docker disk full: committed bytes preserved, subsequent write and verify passed")
