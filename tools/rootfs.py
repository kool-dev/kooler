"""Stage only the locally built binary's shared libraries for the scratch image."""

import pathlib
import shutil
import subprocess

root = pathlib.Path(".docker/rootfs")
if root.exists():
    shutil.rmtree(root)
(root / "data").mkdir(parents=True)
certs = root / "etc/ssl/certs"
certs.mkdir(parents=True)
shutil.copyfile("/etc/ssl/certs/ca-certificates.crt", certs / "ca-certificates.crt")
for line in subprocess.check_output(["ldd", "./kooler"], text=True).splitlines():
    if "not found" in line:
        raise RuntimeError(line)
    for word in line.split():
        if word.startswith("/"):
            dest = root / word.lstrip("/")
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(word, dest)
