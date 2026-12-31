"""Check that ambiguous HTTP framing is refused and private responses stay safe."""

import socket
import tempfile
from urllib.parse import urlsplit

from s3 import server

HOST = "Host: 127.0.0.1\r\n"
CLOSE = "Connection: close\r\n"
# A proxy and Kooler must never disagree about where a request ends.
REFUSED = {
    "length and chunked": f"POST /b HTTP/1.1\r\n{HOST}Content-Length: 4\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n",
    "two lengths": f"PUT /b/k HTTP/1.1\r\n{HOST}Content-Length: 4\r\nContent-Length: 5\r\n\r\nabcde",
    "signed length": f"PUT /b/k HTTP/1.1\r\n{HOST}Content-Length: +5\r\n\r\nabcde",
    "unknown encoding": f"POST /b HTTP/1.1\r\n{HOST}Transfer-Encoding: xchunked\r\n\r\n0\r\n\r\n",
    "space before colon": f"GET / HTTP/1.1\r\n{HOST}Content-Length : 5\r\n\r\nabcde",
    "folded header": f"GET / HTTP/1.1\r\n{HOST}X-Fold: a\r\n b\r\n\r\n",
    "no host": "GET / HTTP/1.1\r\n\r\n",
    "two hosts": "GET / HTTP/1.1\r\nHost: a\r\nHost: b\r\n\r\n",
    "HTTP/2 preface": "PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n",
}


def send(url, request):
    target = urlsplit(url)
    with socket.create_connection((target.hostname, target.port), timeout=5) as conn:
        conn.sendall(request.encode())
        reply = b""
        while data := conn.recv(65536):
            reply += data
    return reply


def get(url):
    target = urlsplit(url)
    request = f"GET {target.path}?{target.query} HTTP/1.1\r\nHost: {target.netloc}\r\n{CLOSE}\r\n"
    head, _, body = send(url, request).partition(b"\r\n\r\n")
    status, *lines = head.decode().split("\r\n")
    headers = dict(line.lower().split(": ", 1) for line in lines)
    return int(status.split()[1]), headers, body


with tempfile.TemporaryDirectory() as root, server(root) as (client, url):
    for name, request in REFUSED.items():
        reply = send(url, request)
        assert reply.startswith(b"HTTP/1.1 400 "), (name, reply[:80])
        assert reply.count(b"HTTP/1.1 ") == 1, f"{name}: answered twice"

    client.create_bucket(Bucket="private")
    page = {"Bucket": "private", "Key": "page.html"}
    client.put_object(**page, Body=b"<script>1</script>", ContentType="text/html")

    # Uploaded HTML must not run with the storage origin's privileges.
    status, headers, body = get(client.generate_presigned_url("get_object", Params=page))
    assert status == 200 and body == b"<script>1</script>"
    assert headers["x-content-type-options"] == "nosniff"
    assert headers["content-security-policy"].startswith("sandbox")

    # Signed response overrides cannot add a header line.
    split = client.generate_presigned_url(
        "get_object",
        Params={**page, "ResponseContentDisposition": "inline\r\nX-Injected: 1"},
    )
    assert "x-injected" not in get(split)[1]

    # An unsigned request for a private object never returns it.
    status, _, body = get(f"{url}/private/page.html")
    assert status == 403 and b"<script>" not in body

    # The console lives on the S3 origin and must not be cached or framed.
    status, headers, _ = get(f"{url}/.kooler/")
    assert status == 200 and headers["cache-control"] == "no-store"
    assert "frame-ancestors 'none'" in headers["content-security-policy"]
    assert get(f"{url}/.kooler/metrics")[0] == 403

print("HTTP security: ok")
