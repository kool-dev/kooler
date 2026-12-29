"""SigV4 GetPart reads use upload IDs, including after completion."""

import tempfile
import urllib.request

from public_access_test import expect
from s3 import bucket, server


def check(client, upload, number, tag, data, status):
    request = dict(**upload, PartNumber=number)
    result = client.get_part(**request, ChecksumMode="ENABLED")
    assert result["MultipartUploadStatus"] == status
    assert result["ContentLength"] == len(data)
    assert result["ETag"] == tag
    assert result["Body"].read() == data
    if data:
        partial = client.get_part(**request, Range="bytes=-3")
        assert partial["ResponseMetadata"]["HTTPStatusCode"] == 206
        assert (
            partial["ContentRange"]
            == f"bytes {len(data) - 3}-{len(data) - 1}/{len(data)}"
        )
        assert partial["Body"].read() == data[-3:]
    return result


def standalone():
    obj = {"Bucket": bucket, "Key": "a + b/ü"}
    chunks = [b"first" * 1048576, b"second part"]
    with tempfile.TemporaryDirectory() as data:
        with server(data) as (client, _):
            client.create_bucket(Bucket=bucket)
            client.put_bucket_versioning(
                Bucket=bucket, VersioningConfiguration={"Status": "Enabled"}
            )
            upload = dict(
                **obj,
                UploadId=client.create_multipart_upload(
                    **obj, ChecksumAlgorithm="SHA256"
                )["UploadId"],
            )
            manifest = []
            for n, chunk in enumerate(chunks, 1):
                part = client.upload_part(
                    **upload, PartNumber=n, Body=chunk, ChecksumAlgorithm="SHA256"
                )
                manifest.append(
                    {
                        "PartNumber": n,
                        "ETag": part["ETag"],
                        "ChecksumSHA256": part["ChecksumSHA256"],
                    }
                )
                read = check(client, upload, n, part["ETag"], chunk, "IN_PROGRESS")
                assert read["ChecksumSHA256"] == part["ChecksumSHA256"]
            request = dict(**upload, PartNumber=2)
            url = client.generate_presigned_url("get_part", Params=request)
            with urllib.request.urlopen(url, timeout=10) as response:
                assert response.read() == chunks[1]
            expect(
                403,
                "AccessDenied",
                client.get_part,
                **request,
                ExpectedBucketOwner="wrong",
            )
            expect(416, "InvalidRange", client.get_part, **request, Range="bytes=12-")
            expect(404, "NoSuchUpload", client.get_part, **{**request, "Key": "wrong"})
            expect(400, "InvalidArgument", client.get_part, **upload, PartNumber=10001)
            expect(404, "InvalidPart", client.get_part, **upload, PartNumber=3)
            done = client.complete_multipart_upload(
                **upload, MultipartUpload={"Parts": manifest}
            )
            client.put_object(**obj, Body=b"newer")
        with server(data) as (client, _):
            for n, chunk in enumerate(chunks, 1):
                read = check(
                    client, upload, n, manifest[n - 1]["ETag"], chunk, "COMPLETED"
                )
                assert read["VersionId"] == done["VersionId"]
                assert read["ChecksumSHA256"] == manifest[n - 1]["ChecksumSHA256"]
            expect(404, "InvalidPart", client.get_part, **upload, PartNumber=3)
            client.delete_object(**obj, VersionId=done["VersionId"])
            expect(404, "NoSuchUpload", client.get_part, **request)
            other = dict(
                **obj, UploadId=client.create_multipart_upload(**obj)["UploadId"]
            )
            empty = client.upload_part(**other, PartNumber=1, Body=b"")
            check(client, other, 1, empty["ETag"], b"", "IN_PROGRESS")
            client.abort_multipart_upload(**other)
            expect(404, "NoSuchUpload", client.get_part, **other, PartNumber=1)
            sparse = dict(
                **obj, UploadId=client.create_multipart_upload(**obj)["UploadId"]
            )
            saved = client.upload_part(**sparse, PartNumber=7, Body=b"sparse")
            check(client, sparse, 7, saved["ETag"], b"sparse", "IN_PROGRESS")
            client.complete_multipart_upload(
                **sparse,
                MultipartUpload={"Parts": [{"PartNumber": 7, "ETag": saved["ETag"]}]},
            )
            for number in (1, 7):
                expect(
                    404, "NoSuchUpload", client.get_part, **sparse, PartNumber=number
                )
            assert client.get_object(**obj)["Body"].read() == b"sparse"
    print(
        "Signed GetPart: pending, completed, presigned, ranges, checksums, archived versions and abort passed"
    )


if __name__ == "__main__":
    standalone()
