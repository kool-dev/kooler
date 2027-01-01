"""Check signed annotation requests, persistence and parent generation cleanup."""

import tempfile
from pathlib import Path
from urllib.request import urlopen

from keys_test import command, scoped
from public_access_test import configure, expect
from s3 import bucket, obj, server
from visibility_test import FLAGS, read

with tempfile.TemporaryDirectory() as data:
    note = dict(**obj, AnnotationName="review.α")
    payload = "✓".encode() * 349525 + b"!"
    with server(data) as (s3, url):
        s3.create_bucket(Bucket=bucket, ObjectOwnership="BucketOwnerPreferred")
        configure(s3, bucket, FLAGS)
        first = s3.put_object(**obj, Body=b"same")
        args = dict(**note, AnnotationPayload=payload, ObjectIfMatch=first["ETag"])
        writer = scoped(s3, command(s3, "user-add", "writer", bucket, "write"))
        expect(403, "AccessDenied", writer.put_object_annotation, **args)
        saved = s3.put_object_annotation(**args, ChecksumAlgorithm="SHA256")
        assert (
            saved["Key"] == obj["Key"]
            and saved["AnnotationName"] == note["AnnotationName"]
        )
        for call in (writer.get_object_annotation, writer.delete_object_annotation):
            expect(403, "AccessDenied", call, **note)
        expect(403, "AccessDenied", writer.list_object_annotations, **obj)
        expect(
            415,
            "UnsupportedMediaType",
            s3.put_object_annotation,
            **note,
            AnnotationPayload=b"\xff",
        )
        expect(
            413,
            "EntityTooLarge",
            s3.put_object_annotation,
            **note,
            AnnotationPayload=payload + b"x",
        )
        expect(
            412,
            "PreconditionFailed",
            s3.delete_object_annotation,
            **note,
            ObjectIfMatch="stale",
        )
        s3.put_bucket_versioning(
            Bucket=bucket, VersioningConfiguration={"Status": "Enabled"}
        )
        second = s3.put_object(**obj, Body=b"same")
        assert second["ETag"] == first["ETag"]
        expect(404, "NoSuchAnnotation", s3.get_object_annotation, **note)
        s3.put_object_annotation(**note, AnnotationPayload=b"current")
        s3.put_object_annotation(
            **obj, AnnotationName="review.a", AnnotationPayload=b"a"
        )
        for suffix in ("z", "y", "x", "w"):
            s3.put_object_annotation(
                **obj, AnnotationName=f"page.{suffix}", AnnotationPayload=b"x"
            )
        first_page = s3.list_object_annotations(
            **obj, AnnotationPrefix="page.", MaxAnnotationResults=2
        )
        assert [a["AnnotationName"] for a in first_page["Annotations"]] == [
            "page.w",
            "page.x",
        ]
        last_page = s3.list_object_annotations(
            **obj,
            AnnotationPrefix="page.",
            MaxAnnotationResults=2,
            ContinuationToken=first_page["NextContinuationToken"],
        )
        assert [a["AnnotationName"] for a in last_page["Annotations"]] == [
            "page.y",
            "page.z",
        ]
        assert "NextContinuationToken" not in last_page
        page = s3.list_object_annotations(
            **obj, AnnotationPrefix="review.", MaxAnnotationResults=1
        )
        assert page["Annotations"][0]["AnnotationName"] == "review.a"
        assert page["ObjectVersionId"] == second["VersionId"]
    with server(data) as (s3, url):
        tail = s3.list_object_annotations(
            **obj,
            AnnotationPrefix="review.",
            ContinuationToken=page["NextContinuationToken"],
        )
        assert tail["Annotations"][0]["AnnotationName"] == note["AnnotationName"]
        old = s3.get_object_annotation(**note, VersionId="null")
        assert old["AnnotationPayload"].read() == payload
        assert old["ChecksumSHA256"] == saved["ChecksumSHA256"]
        assert (
            s3.get_object_annotation(**note)["AnnotationPayload"].read() == b"current"
        )
        link = s3.generate_presigned_url("get_object_annotation", Params=note)
        with urlopen(link, timeout=5) as response:
            assert response.read() == b"current"
        s3.put_object_acl(**obj, ACL="public-read")
        assert read(s3, obj=obj) == b"same"
        read(s3, 403, obj=obj, query="?annotation")
        read(s3, 403, obj=obj, query="?annotation&annotationName=review.a")
        s3.delete_object(**obj, VersionId=second["VersionId"])
        assert s3.get_object_annotation(**note)["AnnotationPayload"].read() == payload
        s3.delete_object(**obj, VersionId="null")
        assert not list((Path(data) / bucket / ".annotations").glob("*/*"))
        s3.delete_bucket(Bucket=bucket)
        s3.create_bucket(Bucket=bucket)
        s3.put_object(**obj, Body=b"same")
        s3.put_object_annotation(**note, AnnotationPayload=b"private")
        s3.put_object(**obj, Body=b"same")
        expect(404, "NoSuchAnnotation", s3.get_object_annotation, **note)
        assert not list((Path(data) / bucket / ".annotations").glob("*/*"))
    print(
        "Signed annotations: 1 MiB, checksum, scoped denial, restart, pagination and version cleanup passed"
    )
