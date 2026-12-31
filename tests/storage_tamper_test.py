"""Check that encrypted files refuse reordered, transplanted and missing blocks."""

import hashlib
import os
import tempfile
from pathlib import Path

from botocore.exceptions import ClientError, ResponseStreamingError
from s3 import server

HEADER, RECORD = 16384, 65536 + 16
BUCKET = "tamper"


def refused(client, position):
    try:
        client.get_object(
            Bucket=BUCKET, Key="one", Range=f"bytes={position}-{position}"
        )["Body"].read()
    except ClientError as error:
        assert error.response["Error"]["Code"] == "InternalError", error
        return
    except ResponseStreamingError:
        return
    raise AssertionError(f"served byte {position} of a damaged file")


with tempfile.TemporaryDirectory() as tmp:
    root, key = Path(tmp, "store"), Path(tmp, "key")
    key.write_bytes(os.urandom(32))
    data = os.urandom(3 * 65536 + 7)
    with server(str(root), KOOLER_SSE_KEY_FILE=str(key)) as (client, _):
        client.create_bucket(Bucket=BUCKET)
        paths = []
        for name in ("one", "two"):
            client.put_object(Bucket=BUCKET, Key=name, Body=data)
            digest = hashlib.sha256(name.encode()).hexdigest()
            paths.append(root / BUCKET / f"{digest}.obj")
        first, second = (path.read_bytes() for path in paths)
        for position in (0, 65536):
            response = client.get_object(
                Bucket=BUCKET, Key="one", Range=f"bytes={position}-{position}"
            )
            assert response["Body"].read() == data[position : position + 1]

        # Identical objects share neither a salt nor ciphertext.
        assert first[HEADER - 48 : HEADER - 16] != second[HEADER - 48 : HEADER - 16]
        assert first[HEADER : HEADER + 64] != second[HEADER : HEADER + 64]
        assert data[:32] not in first

        block = first[HEADER : HEADER + RECORD]
        following = first[HEADER + RECORD : HEADER + 2 * RECORD]
        rest = first[HEADER + 2 * RECORD :]
        paths[0].write_bytes(first[:HEADER] + following + block + rest)
        refused(client, 0)
        refused(client, 65536)

        other = second[HEADER : HEADER + RECORD]
        paths[0].write_bytes(first[:HEADER] + other + following + rest)
        refused(client, 0)

        for damaged in (first[:-1], first[: HEADER + RECORD]):
            paths[0].write_bytes(damaged)
            refused(client, 0)

        paths[0].write_bytes(first)
        assert client.get_object(Bucket=BUCKET, Key="one")["Body"].read() == data

print("Storage tampering: ok")
