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
libraries = []
for line in subprocess.check_output(["ldd", "./kooler"], text=True).splitlines():
    if "not found" in line:
        raise RuntimeError(line)
    for word in line.split():
        if word.startswith("/"):
            dest = root / word.lstrip("/")
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(word, dest)
            libraries.append(word)

# A scratch image has no package database, so scanners would report nothing.
# Record the Debian package behind each library, as distroless images do.
status = root / "var/lib/dpkg/status.d"
status.mkdir(parents=True)
shutil.copyfile("/etc/os-release", root / "etc/os-release")
packages = {"ca-certificates"}
for library in libraries:
    # dpkg lists merged-/usr libraries under either /lib or /usr/lib.
    for path in (library, "/usr" + library, library.removeprefix("/usr")):
        found = subprocess.run(["dpkg", "-S", path], capture_output=True, text=True)
        if found.returncode == 0:
            packages.add(found.stdout.split(": ")[0])
            break
    else:
        raise RuntimeError(f"no package owns {library}")
for package in packages:
    record = subprocess.check_output(["dpkg", "-s", package], text=True)
    (status / package.split(":")[0]).write_text(record)
