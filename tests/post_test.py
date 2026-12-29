import tempfile

import requests
from s3 import bucket, server

with tempfile.TemporaryDirectory() as data, server(data) as (client, _):
    client.create_bucket(Bucket=bucket)
    post = client.generate_presigned_post(
        bucket, "uploads/${filename}", Conditions=[["content-length-range", 2, 5]]
    )

    def send(body, **extra):
        return requests.post(
            post["url"],
            data={**post["fields"], **extra},
            files={"file": ("photo", body)},
            timeout=5,
        ).status_code

    assert send(b"12345") == 204
    for acl, expected in [("private", 400), ("bucket-owner-full-control", 204)]:
        signed = client.generate_presigned_post(
            bucket, "uploads/photo", Fields={"acl": acl}, Conditions=[{"acl": acl}]
        )
        assert (
            requests.post(
                signed["url"],
                data=signed["fields"],
                files={"file": ("photo", b"12345")},
                timeout=5,
            ).status_code
            == expected
        )
    public = client.generate_presigned_post(
        bucket,
        "uploads/photo",
        Fields={"acl": "public-read"},
        Conditions=[{"acl": "public-read"}],
    )
    assert (
        requests.post(
            public["url"],
            data=public["fields"],
            files={"file": ("photo", b"blocked")},
            timeout=5,
        ).status_code
        == 403
    )
    assert send(b"12", key="private/photo") == 403
    assert send(b"123456") == 403
    assert send(b"1") == 403
    assert send(b"123", policy="bad") == 403
    assert send(b"123", **{"x-amz-meta-new": "extra"}) == 403
    assert (
        client.get_object(Bucket=bucket, Key="uploads/photo")["Body"].read() == b"12345"
    )
    assert client.list_objects_v2(Bucket=bucket)["KeyCount"] == 1
print("Presigned POST passed")
