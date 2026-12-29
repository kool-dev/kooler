"""Verify S3 checksum responses independently of the server's implementation."""

import base64
import hashlib
import os
import tempfile
from pathlib import Path

from awscrt import checksums
from botocore.exceptions import ClientError
from s3 import bucket, server


def digest(algorithm, data):
    if algorithm.startswith("SHA"):
        return hashlib.new(algorithm.lower(), data).digest()
    crc = getattr(checksums, algorithm.lower())(data)
    return crc.to_bytes(8 if algorithm == "CRC64NVME" else 4, "big")


def encoded(data):
    return base64.b64encode(data).decode()


def rejected(code, operation, **args):
    try:
        operation(**args)
    except ClientError as exc:
        assert exc.response["Error"]["Code"] == code, exc
    else:
        raise AssertionError(f"{operation.__name__} accepted invalid checksum")


blocks = [b"abcd" * (5 * 1024 * 256), b"\x00tail\xff"]
payload = b"".join(blocks)
cases = {
    "FULL_OBJECT": ["CRC32", "CRC32C", "CRC64NVME"],
    "COMPOSITE": ["CRC32", "CRC32C", "SHA1", "SHA256"],
}
pending = []
with tempfile.TemporaryDirectory() as tmp:
    key = Path(tmp, "key")
    key.write_bytes(os.urandom(32))
    settings = {"KOOLER_SSE_KEY_FILE": str(key)}
    store = str(Path(tmp, "data"))
    with server(store, **settings) as (s3, _):
        s3.create_bucket(Bucket=bucket)
        s3.put_object(Bucket=bucket, Key="tail", Body=b"prefix" + blocks[1])
        # An SDK configured to omit optional checksums still gets a server
        # checksum. Use an empty final part to exercise CRC initialization.
        default = {"Bucket": bucket, "Key": "default"}
        init = s3.create_multipart_upload(**default)
        upload = dict(**default, UploadId=init["UploadId"])
        empty = s3.upload_part(**upload, PartNumber=1, Body=b"")
        result = s3.complete_multipart_upload(
            **upload,
            MultipartUpload={"Parts": [{"PartNumber": 1, "ETag": empty["ETag"]}]},
        )
        assert result["ChecksumType"] == "FULL_OBJECT"
        assert result["ChecksumCRC64NVME"] == encoded(digest("CRC64NVME", b""))
        for kind, algorithms in cases.items():
            for algorithm in algorithms:
                obj = {"Bucket": bucket, "Key": f"{kind}/{algorithm}"}
                field = "Checksum" + algorithm
                sums = [digest(algorithm, part) for part in blocks]
                expected = (
                    encoded(digest(algorithm, b"".join(sums))) + "-2"
                    if kind == "COMPOSITE"
                    else encoded(digest(algorithm, payload))
                )
                init = s3.create_multipart_upload(
                    **obj, ChecksumAlgorithm=algorithm, ChecksumType=kind
                )
                assert init["ChecksumAlgorithm"] == algorithm
                assert init["ChecksumType"] == kind
                upload = dict(**obj, UploadId=init["UploadId"])
                rejected(
                    "BadDigest",
                    s3.upload_part,
                    **upload,
                    PartNumber=1,
                    Body=blocks[0],
                    **{field: encoded(sums[1])},
                )
                first = s3.upload_part(
                    **upload, PartNumber=1, Body=blocks[0], ChecksumAlgorithm=algorithm
                )
                last = s3.upload_part_copy(
                    **upload,
                    PartNumber=2,
                    CopySource=f"{bucket}/tail",
                    CopySourceRange=f"bytes=6-{5 + len(blocks[1])}",
                )["CopyPartResult"]
                parts = []
                for i, response in enumerate([first, last]):
                    assert response[field] == encoded(sums[i])
                    parts.append(
                        {
                            "PartNumber": i + 1,
                            "ETag": response["ETag"],
                            field: response[field],
                        }
                    )
                pending.append((obj, upload, parts, field, kind, expected))
        for algorithm, kind in [("SHA1", "FULL_OBJECT"), ("CRC64NVME", "COMPOSITE")]:
            rejected(
                "InvalidArgument",
                s3.create_multipart_upload,
                Bucket=bucket,
                Key="invalid",
                ChecksumAlgorithm=algorithm,
                ChecksumType=kind,
            )

    with server(store, **settings) as (s3, _):
        for obj, upload, parts, field, kind, expected in pending:
            listing = s3.list_parts(**upload)
            assert listing["ChecksumType"] == kind
            assert [p[field] for p in listing["Parts"]] == [p[field] for p in parts]
            wrong = [{**parts[0], field: parts[1][field]}, parts[1]]
            rejected(
                "BadDigest",
                s3.complete_multipart_upload,
                **upload,
                MultipartUpload={"Parts": wrong},
            )
            args = dict(**upload, MultipartUpload={"Parts": parts}, ChecksumType=kind)
            rejected(
                "BadDigest",
                s3.complete_multipart_upload,
                **args,
                MpuObjectSize=len(payload) + 1,
            )
            rejected(
                "BadDigest",
                s3.complete_multipart_upload,
                **args,
                **{field: parts[0][field]},
            )
            rejected("404", s3.head_object, **obj)
            result = s3.complete_multipart_upload(**args, **{field: expected})
            assert (result[field], result["ChecksumType"]) == (expected, kind)

    with server(store, **settings) as (s3, _):
        for obj, upload, parts, field, kind, expected in pending:
            args = dict(**upload, MultipartUpload={"Parts": parts}, ChecksumType=kind)
            rejected(
                "BadDigest", s3.complete_multipart_upload, **args, **{field: "wrong"}
            )
            retry = s3.complete_multipart_upload(**args, **{field: expected})
            assert retry[field] == expected and retry["ChecksumType"] == kind
            assert field not in s3.head_object(**obj)
            page = s3.get_object_attributes(
                **obj, ObjectAttributes=["ObjectParts", "Checksum"], MaxParts=1
            )
            assert "ETag" not in page and "ObjectSize" not in page
            assert page["Checksum"][field] == expected
            assert page["ObjectParts"]["NextPartNumberMarker"] == 1
            assert page["ObjectParts"]["Parts"][0][field] == parts[0][field]
            page = s3.get_object_attributes(
                **obj, ObjectAttributes=["ObjectParts"], PartNumberMarker=1
            )
            assert page["ObjectParts"]["Parts"][0][field] == parts[1][field]
            assert not page["ObjectParts"]["IsTruncated"]
            for n, chunk in enumerate(blocks, 1):
                for operation in [s3.head_object, s3.get_object]:
                    response = operation(**obj, PartNumber=n, ChecksumMode="ENABLED")
                    assert response["PartsCount"] == 2
                    assert response["ContentLength"] == len(chunk)
                    assert response[field] == parts[n - 1][field]
                    if "Body" in response:
                        assert response["Body"].read() == chunk
            rejected("InvalidPart", s3.get_object, **obj, PartNumber=3)
            rejected(
                "InvalidRequest", s3.get_object, **obj, PartNumber=1, Range="bytes=0-2"
            )
            for operation in [s3.get_object, s3.head_object]:
                response = operation(**obj, ChecksumMode="ENABLED")
                assert (response[field], response["ChecksumType"]) == (expected, kind)
                if "Body" in response:
                    assert response["Body"].read() == payload
            partial = s3.get_object(**obj, Range="bytes=1-3", ChecksumMode="ENABLED")
            assert field not in partial and partial["Body"].read() == payload[1:4]
            print(
                kind,
                field,
                "completion, retry, HEAD, GET, range, attributes and parts passed",
            )
