"""Signed lifecycle transitions with real maintenance and catalog reads."""

import json
import os
import subprocess
import tempfile
from datetime import UTC, datetime
from pathlib import Path

from public_access_test import expect
from s3 import server

BUCKET = "transition-test"
OBJ = {"Bucket": BUCKET, "Key": "photos/cover"}
DATA = b"cover image data" * 8192
PAST = datetime(2000, 1, 1, tzinfo=UTC)
RULE = {
    "ID": "photos",
    "Filter": {"Prefix": "photos/"},
    "Status": "Enabled",
    "Transitions": [{"Date": PAST, "StorageClass": "STANDARD_IA"}],
}

MODE_BUCKET = "transition-minimum"
INTELLIGENT = "INTELLIGENT_TIERING"
AUTO_RULE = {**RULE, "Transitions": [{"Date": PAST, "StorageClass": INTELLIGENT}]}
VARIES = "varies_by_storage_class"
DEFAULT = "all_storage_classes_128K"
TARGETS = {
    "cold/": "GLACIER",
    "deep/": "DEEP_ARCHIVE",
    "instant/": "GLACIER_IR",
    "auto/": INTELLIGENT,
}
MODE_RULES = [
    {
        **RULE,
        "ID": tier,
        "Filter": {"Prefix": prefix},
        "Transitions": [{"Date": PAST, "StorageClass": tier}],
    }
    for prefix, tier in TARGETS.items()
]
SMALL = {
    "cold/small": "GLACIER",
    "deep/empty": "DEEP_ARCHIVE",
    "instant/small": "STANDARD",
    "instant/exact": "GLACIER_IR",
    "auto/small": "STANDARD",
    "auto/exact": INTELLIGENT,
}


def check_mode(s3, mode=VARIES):
    config = s3.get_bucket_lifecycle_configuration(Bucket=MODE_BUCKET)
    assert config["TransitionDefaultMinimumObjectSize"] == mode
    assert config["Rules"] == MODE_RULES


def set_mode(s3, mode=None):
    args = {"TransitionDefaultMinimumObjectSize": mode} if mode else {}
    result = s3.put_bucket_lifecycle_configuration(
        Bucket=MODE_BUCKET, LifecycleConfiguration={"Rules": MODE_RULES}, **args
    )
    assert result["TransitionDefaultMinimumObjectSize"] == (mode or DEFAULT)
    check_mode(s3, mode or DEFAULT)


def prepare_mode(s3):
    s3.create_bucket(Bucket=MODE_BUCKET)
    for name in SMALL:
        body = (
            b""
            if name.endswith("empty")
            else DATA
            if name.endswith("exact")
            else DATA[:-1]
        )
        s3.put_object(Bucket=MODE_BUCKET, Key=name, Body=body)
    set_mode(s3, VARIES)
    expect(
        400,
        "InvalidArgument",
        s3.put_bucket_lifecycle_configuration,
        Bucket=MODE_BUCKET,
        LifecycleConfiguration={"Rules": [RULE]},
        TransitionDefaultMinimumObjectSize="unknown",
    )
    check_mode(s3)


def verify_mode(s3):
    check_mode(s3)
    for name, expected in SMALL.items():
        head = s3.head_object(Bucket=MODE_BUCKET, Key=name)
        assert head["ServerSideEncryption"] == "AES256"
        assert head.get("StorageClass", "STANDARD") == expected, (name, head)
    expect(
        403, "InvalidObjectState", s3.get_object, Bucket=MODE_BUCKET, Key="cold/small"
    )


def configure(s3, rules):
    result = s3.put_bucket_lifecycle_configuration(
        Bucket=BUCKET, LifecycleConfiguration={"Rules": rules}
    )
    assert result["TransitionDefaultMinimumObjectSize"] == "all_storage_classes_128K"
    check(s3, rules)


def check(s3, rules):
    config = s3.get_bucket_lifecycle_configuration(Bucket=BUCKET)
    assert config["Rules"] == rules
    assert config["TransitionDefaultMinimumObjectSize"] == "all_storage_classes_128K"


def prepare(s3):
    s3.create_bucket(Bucket=BUCKET, ObjectLockEnabledForBucket=True)
    s3.put_object(
        **OBJ,
        Body=DATA,
        Metadata={"note": "keep"},
        Tagging="kind=photo",
        ObjectLockLegalHoldStatus="ON",
        ChecksumAlgorithm="SHA256",
    )
    s3.put_object(Bucket=BUCKET, Key="photos/small", Body=DATA[:-1])
    s3.put_object(Bucket=BUCKET, Key="outside", Body=DATA)
    before = s3.head_object(**OBJ, ChecksumMode="ENABLED")
    combined = {
        "Status": "Enabled",
        "Filter": {
            "And": {
                "Prefix": "photos/",
                "Tags": [{"Key": "kind", "Value": "photo"}],
                "ObjectSizeGreaterThan": len(DATA) - 1,
                "ObjectSizeLessThan": len(DATA) + 1,
            }
        },
        "Transitions": RULE["Transitions"],
        "Expiration": {"Date": datetime(2100, 1, 1, tzinfo=UTC)},
    }
    s3.put_bucket_lifecycle_configuration(
        Bucket=BUCKET, LifecycleConfiguration={"Rules": [combined]}
    )
    saved = s3.get_bucket_lifecycle_configuration(Bucket=BUCKET)["Rules"][0]
    assert saved["ID"] and saved == {**combined, "ID": saved["ID"]}
    assert s3.head_object(**OBJ)["Expiration"].endswith(f'rule-id="{saved["ID"]}"')
    expect(
        400,
        "InvalidRequest",
        s3.put_bucket_lifecycle_configuration,
        Bucket=BUCKET,
        LifecycleConfiguration={
            "Rules": [
                {
                    **combined,
                    "Filter": {
                        "And": {"ObjectSizeGreaterThan": 10, "ObjectSizeLessThan": 10}
                    },
                }
            ]
        },
    )
    check(s3, [saved])
    return before, saved


def verify(s3, before, tier="STANDARD_IA"):
    result = s3.get_object(**OBJ, ChecksumMode="ENABLED")
    assert result["StorageClass"] == tier
    for field in (
        "VersionId",
        "ETag",
        "LastModified",
        "ChecksumSHA256",
        "Metadata",
        "ObjectLockLegalHoldStatus",
        "ServerSideEncryption",
    ):
        assert result[field] == before[field], field
    assert result["Body"].read() == DATA
    assert s3.get_object_tagging(**OBJ)["TagSet"] == [{"Key": "kind", "Value": "photo"}]
    assert (
        s3.get_object_attributes(**OBJ, ObjectAttributes=["StorageClass"])[
            "StorageClass"
        ]
        == tier
    )
    for rows in (
        s3.list_objects(Bucket=BUCKET)["Contents"],
        s3.list_objects_v2(Bucket=BUCKET)["Contents"],
        s3.list_object_versions(Bucket=BUCKET)["Versions"],
    ):
        assert len(rows) == 3
        assert {row["Key"]: row["StorageClass"] for row in rows} == {
            OBJ["Key"]: tier,
            "photos/small": "STANDARD",
            "outside": "STANDARD",
        }


def maintain(root, settings, expected):
    result = subprocess.check_output(
        ["./kooler", "maintain", "--once"],
        env=dict(os.environ, KOOLER_DATA=str(root), **settings),
        text=True,
    )
    assert f"lifecycle_transitioned={expected}\n" in result, result


def multipart(s3, root, settings):
    obj = {"Bucket": BUCKET, "Key": "multipart"}
    expect(
        400,
        "InvalidStorageClass",
        s3.put_object,
        **obj,
        Body=b"x",
        StorageClass="UNKNOWN",
    )
    upload = s3.create_multipart_upload(**obj, StorageClass="STANDARD_IA")
    params = dict(**obj, UploadId=upload["UploadId"])
    assert (
        s3.list_multipart_uploads(Bucket=BUCKET)["Uploads"][0]["StorageClass"]
        == "STANDARD_IA"
    )
    etag = s3.upload_part(**params, PartNumber=1, Body=DATA)["ETag"]
    s3.complete_multipart_upload(
        **params, MultipartUpload={"Parts": [{"PartNumber": 1, "ETag": etag}]}
    )
    assert s3.head_object(**obj)["StorageClass"] == "STANDARD_IA"
    configure(
        s3,
        [
            {
                **RULE,
                "Filter": {"Prefix": "multipart"},
                "Transitions": [{"Date": PAST, "StorageClass": "GLACIER_IR"}],
            }
        ],
    )
    maintain(root, settings, 1)
    part = s3.get_object(**obj, PartNumber=1)
    assert part["StorageClass"] == "GLACIER_IR" and part["Body"].read() == DATA
    s3.copy_object(**obj, CopySource=obj, StorageClass="STANDARD")
    assert "StorageClass" not in s3.head_object(**obj)


def standalone():
    with tempfile.TemporaryDirectory() as tmp:
        key = Path(tmp, "key")
        key.write_bytes(os.urandom(32))
        settings = {"KOOLER_SSE_KEY_FILE": str(key)}
        root = Path(tmp, "store")
        with server(str(root), **settings) as (s3, _):
            before, saved = prepare(s3)
            maintain(root, settings, 1)
            check(s3, [saved])
            verify(s3, before)
            configure(s3, [AUTO_RULE])
            maintain(root, settings, 1)
            verify(s3, before, INTELLIGENT)
            maintain(root, settings, 0)
            s3.delete_bucket_lifecycle(Bucket=BUCKET)
            prepare_mode(s3)
            set_mode(s3, DEFAULT)
            maintain(root, settings, 2)
            for name in ("cold/small", "deep/empty", "instant/small", "auto/small"):
                assert "StorageClass" not in s3.head_object(
                    Bucket=MODE_BUCKET, Key=name
                )
            set_mode(s3, VARIES)
        with server(str(root), **settings) as (s3, _):
            check_mode(s3)
            maintain(root, settings, 2)
            verify_mode(s3)
            maintain(root, settings, 0)
            set_mode(s3)
            s3.delete_bucket_lifecycle(Bucket=MODE_BUCKET)
            expect(
                404,
                "NoSuchLifecycleConfiguration",
                s3.get_bucket_lifecycle_configuration,
                Bucket=MODE_BUCKET,
            )
            print(
                "Encrypted transition modes: restart, 0/131071/131072 bytes, reset and deletion passed"
            )
            verify(s3, before, INTELLIGENT)
            s3.copy_object(Bucket=BUCKET, Key="new", CopySource=OBJ)
            assert "StorageClass" not in s3.head_object(Bucket=BUCKET, Key="new")
            configure(
                s3,
                [
                    {
                        **RULE,
                        "Filter": {"ObjectSizeLessThan": len(DATA)},
                        "Transitions": [{"Date": PAST, "StorageClass": "GLACIER_IR"}],
                    }
                ],
            )
            maintain(root, settings, 1)
            assert (
                s3.head_object(Bucket=BUCKET, Key="photos/small")["StorageClass"]
                == "GLACIER_IR"
            )

            multipart(s3, root, settings)
            configure(s3, [{**RULE, "Status": "Disabled", "Filter": {}}])
            maintain(root, settings, 0)
            assert "StorageClass" not in s3.head_object(Bucket=BUCKET, Key="outside")
            configure(
                s3,
                [
                    {
                        **RULE,
                        "Filter": {"Prefix": "outside"},
                        "Expiration": {"Date": PAST},
                    }
                ],
            )
            maintain(root, settings, 0)
            history = s3.list_object_versions(Bucket=BUCKET, Prefix="outside")
            assert history["DeleteMarkers"][0]["IsLatest"]
            assert history["Versions"][0]["StorageClass"] == "STANDARD"

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with server(tmp) as (s3, _):
            s3.create_bucket(Bucket=BUCKET)
            s3.put_bucket_versioning(
                Bucket=BUCKET, VersioningConfiguration={"Status": "Enabled"}
            )
            versions = [s3.put_object(**OBJ, Body=DATA)["VersionId"] for _ in range(4)]
            configure(
                s3,
                [
                    {
                        **RULE,
                        "Transitions": [
                            {"Days": 30, "StorageClass": "STANDARD_IA"},
                            {"Days": 90, "StorageClass": "GLACIER_IR"},
                        ],
                        "NoncurrentVersionTransitions": [
                            {
                                "NoncurrentDays": 30,
                                "NewerNoncurrentVersions": 1,
                                "StorageClass": "ONEZONE_IA",
                            }
                        ],
                    }
                ],
            )
        # Age generations offline so each archive has a known supersession date.
        for path in [
            *Path(tmp, BUCKET).glob("history-*/*.ver"),
            *Path(tmp, BUCKET).glob("*.obj"),
        ]:
            with path.open("r+b") as file:
                meta = json.loads(file.readline())
                meta["modified"] = (
                    f"200{versions.index(meta['version'])}-01-01T00:00:00Z"
                )
                file.seek(0)
                file.write(json.dumps(meta).encode() + b"\n")
        maintain(root, {}, 3)
        maintain(root, {}, 0)
        with server(tmp) as (s3, _):
            classes = ["ONEZONE_IA", "ONEZONE_IA", "STANDARD", "GLACIER_IR"]
            rows = s3.list_object_versions(Bucket=BUCKET)["Versions"]
            assert {row["VersionId"]: row["StorageClass"] for row in rows} == dict(
                zip(versions, classes, strict=True)
            )
            for version, tier in zip(versions, classes, strict=True):
                obj = s3.get_object(**OBJ, VersionId=version, Range="bytes=0-4")
                assert (
                    obj.get("StorageClass", "STANDARD") == tier
                    and obj["Body"].read() == DATA[:5]
                )
            configure(
                s3,
                [
                    {
                        "ID": "noncurrent",
                        "Filter": RULE["Filter"],
                        "Status": "Enabled",
                        "NoncurrentVersionTransitions": [
                            {"NoncurrentDays": 1, "StorageClass": INTELLIGENT}
                        ],
                    }
                ],
            )
            maintain(root, {}, 1)
            maintain(root, {}, 0)
            classes[2] = INTELLIGENT
            rows = s3.list_object_versions(Bucket=BUCKET)["Versions"]
            assert {row["VersionId"]: row["StorageClass"] for row in rows} == dict(
                zip(versions, classes, strict=True)
            )
            assert s3.get_object(**OBJ, VersionId=versions[2])["Body"].read() == DATA
    print(
        "INTELLIGENT_TIERING: encrypted metadata, restart, noncurrent version and repeated scans passed"
    )
    print(
        "Signed current and noncurrent transitions, size threshold, encryption, legal hold and restart passed"
    )


if __name__ == "__main__":
    standalone()
