"""Exercise HA scrub and offline repair against disposable sealed log fixtures."""

import fcntl
import hashlib
import json
import os
import subprocess
import tempfile
from pathlib import Path

IMAGE = os.environ.get("KOOLER_IMAGE", "kooler:local")


def digest(data):
    return hashlib.sha256(data).hexdigest()


def chunks(name, data):
    block = 4194304
    prefix = f"kooler-chunks-v1:{len(data)}:{len(name)}:{name}"
    hashes = "".join(digest(data[i : i + block]) for i in range(0, len(data), block))
    return digest((prefix + hashes).encode())


def write(path, value):
    path.write_text(json.dumps(value, separators=(",", ":")))


def entry(root, name, files):
    folder = root / ".raft" / name
    folder.mkdir(parents=True)
    write(folder / "entry", {"epoch": 3, "files": files})
    (folder / "term").write_text("3")
    return folder


def run(root):
    data, donor, cold = (root / name for name in ("data", "donor", "cold"))
    work = data / ".work"
    work.mkdir(parents=True)
    cursor = work / ".resume"
    cursor.write_bytes(b"existing cursor")
    state = {
        "member": "ha-0",
        "peer": "a" * 64,
        "generation": "initial",
        "term": 4,
        "vote": 2,
        "base": 128,
        "commit": 129,
        "last": 130,
    }
    peer = dict(state, member="ha-1", base=129)
    name = "photos/" + digest(b"example") + ".obj"
    payload = b"x" * (4194304 + 17)
    small = b"controls"
    control = {"name": "photos/.created", "size": len(small), "digest": digest(small)}
    large = {"name": name, "size": len(payload), "chunks": chunks(name, payload)}
    # Force the first retained file onto the second page, after deletions.
    removed = [{"name": f"photos/{i:064x}.obj", "removed": True} for i in range(2700)]
    checkpoint = entry(data, "s128", [*removed, control])
    target = checkpoint / str(len(removed))
    target.write_bytes(small)
    (work / "old").hardlink_to(target)
    delta = entry(data, "e129", [large]) / "0"
    delta.write_bytes(payload)
    entry(data, "e130", [control])  # absent uncommitted file is out of scope
    snapshot = entry(donor, "s129", [large, control])
    (snapshot / "1").write_bytes(small)
    (cold / "generations").mkdir(parents=True)
    for volume in (cold, donor):
        (volume / ".kooler-tier").write_text("c" * 64)
    (cold / "generations" / digest(payload)).write_bytes(payload)
    (snapshot / "0").write_text("KOOLER-COLD1:" + digest(payload))
    state_path = data / ".raft/state"
    peer_path = donor / ".raft/state"
    write(state_path, state)
    write(peer_path, peer)
    original = state_path.read_bytes()

    def check(repair=False, ok=True, mode="ro"):
        args = [
            "docker",
            "run",
            "--rm",
            "--network=none",
            "--user",
            f"{os.getuid()}:{os.getgid()}",
            "-v",
            f"{data}:/data",
        ]
        if repair:
            args += ["-v", f"{donor}:/donor:{mode}", "-v", f"{cold}:/donor-cold:ro"]
        args += [IMAGE, "cluster-repair" if repair else "cluster-scrub"]
        result = subprocess.run(
            args, check=False, capture_output=True, text=True, timeout=60
        )
        assert (result.returncode == 0) == ok, result
        assert state_path.read_bytes() == original
        return result.stdout

    assert "checked=2" in check()
    target.write_bytes(b"CONTROLS")
    assert "damaged=1" in check(ok=False)
    delta.unlink()
    assert "damaged=2" in check(ok=False)
    check(True, False, "rw")
    write(peer_path, {k: v for k, v in peer.items() if k != "generation"})
    check(True, False)
    for change in [
        {"member": "ha-0"},
        {"member": "other-1"},
        {"peer": ""},
        {"generation": "0-" + "0" * 32},
        {"learner": True},
    ]:
        write(peer_path, dict(peer, **change))
        check(True, False)
    write(peer_path, peer)
    for owner in (data, work):
        with (owner / ".owner").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            check(True, False)
    (snapshot / "1").write_bytes(b"mismatch")
    check(True, False)
    assert cursor.exists() and target.read_bytes() == b"CONTROLS" and not delta.exists()
    (snapshot / "1").write_bytes(small)
    assert "repaired=2" in check(True)
    assert not cursor.exists() and (work / "old").read_bytes() == b"CONTROLS"
    assert target.read_bytes() == small and delta.read_bytes() == payload
    check()
    with delta.open("r+b") as stream:
        stream.seek(-1, 2)
        stream.write(b"!")
    assert "damaged=1" in check(ok=False)
    assert "repaired=1" in check(True)
    # A readable legacy object still needs a valid embedded payload checksum.
    meta = {
        "key": "example",
        "size": 3,
        "etag": "",
        "media": "",
        "modified": "",
        "headers": {},
        "sha256": digest(b"abc"),
    }
    legacy = json.dumps(meta).encode() + b"\nabc"
    delta.write_bytes(legacy)
    write(
        delta.parent / "entry",
        {"epoch": 3, "files": [{"name": name, "size": len(legacy)}]},
    )
    assert "legacy=1" in check()
    delta.write_bytes(legacy[:-1] + b"!")
    check(ok=False)
    check(True, False)
    assert delta.read_bytes().endswith(b"!")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        run(Path(tmp))
    print("HA scrub and stopped-voter repair passed")
