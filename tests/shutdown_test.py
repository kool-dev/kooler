import socket
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit

from s3 import bucket, obj, server

with (
    tempfile.TemporaryDirectory() as data,
    server(data, KOOLER_WORKERS="1") as (_, url),
):
    endpoint = urlsplit(url)
    address = (endpoint.hostname, endpoint.port)
    with socket.create_connection(address, timeout=3) as idle:
        with socket.create_connection(address, timeout=3) as active:
            active.sendall(
                b"GET /.kooler/ready HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n"
            )
            assert b"200 OK" in active.recv(512)
        assert idle.recv(1) == b""
print("An unused TCP connection released the only worker")

with tempfile.TemporaryDirectory() as data:
    for stalled in (False, True):
        processes = []
        with server(data, processes=processes, KOOLER_SHUTDOWN_SECONDS="1") as (s3, _):
            if not stalled:
                s3.create_bucket(Bucket=bucket)
            proc = processes[0]
            link = urlsplit(s3.generate_presigned_url("put_object", Params=obj))
            addr = (link.hostname, link.port)
            with socket.create_connection(addr, timeout=4) as conn:
                conn.sendall(
                    f"PUT {link.path}?{link.query} HTTP/1.1\r\nHost: {link.netloc}\r\n"
                    "Content-Length: 6\r\nExpect: 100-continue\r\n\r\nabc".encode()
                )
                assert b"100 Continue" in conn.recv(512)
                start = time.monotonic()
                proc.terminate()
                while True:
                    try:
                        socket.create_connection(addr, timeout=0.2).close()
                    except (ConnectionRefusedError, ConnectionResetError):
                        break
                    except TimeoutError:
                        # A stalled handshake doesn't prove the listener closed.
                        pass
                    assert time.monotonic() - start < 0.8
                    time.sleep(0.01)
                if stalled:
                    assert proc.wait(timeout=4) != 0
                    assert time.monotonic() - start >= 1
                else:
                    conn.sendall(b"def")
                    assert b"200 OK" in conn.recv(512)
                    assert proc.wait(timeout=4) == 0
        with server(data) as (s3, _):
            assert s3.get_object(**obj)["Body"].read() == b"abcdef"
            assert not list(Path(data, ".staging").glob("*.partial"))
print("Graceful drain, stalled upload deadline and restart passed")

with tempfile.TemporaryDirectory() as data:
    processes = []
    with server(data, processes=processes, KOOLER_WORKERS="3") as (s3, _):
        s3.create_bucket(Bucket=bucket)
        s3.put_object(**obj, Body=b"committed")
        link = urlsplit(s3.generate_presigned_url("put_object", Params=obj))
        with socket.create_connection((link.hostname, link.port), timeout=4) as conn:
            conn.sendall(
                f"PUT {link.path}?{link.query} HTTP/1.1\r\nHost: {link.netloc}\r\n"
                "Content-Length: 1000000\r\nExpect: 100-continue\r\n\r\nabc".encode()
            )
            assert b"100 Continue" in conn.recv(512)
            processes[0].kill()
            processes[0].wait(timeout=4)
            try:
                assert not conn.recv(512), "orphan worker answered after parent death"
            except ConnectionResetError:
                pass
    # Wait for all workers to release the ownership lock, including idle ones.
    import fcntl

    deadline = time.monotonic() + 4
    with Path(data, ".owner").open("r+b") as owner:
        while True:
            try:
                fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                assert time.monotonic() < deadline, "orphan retained the volume"
                time.sleep(0.01)
    with server(data) as (s3, _):
        assert s3.get_object(**obj)["Body"].read() == b"committed"
        assert not list(Path(data, ".staging").glob("*.partial"))
print("Supervisor SIGKILL during PUT, worker exit and committed object recovery passed")
