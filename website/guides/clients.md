# Use an existing S3 client

| Setting | Value |
| --- | --- |
| Endpoint on the host | `http://127.0.0.1:9000` |
| Endpoint on the Compose network | `http://kooler:9000` |
| Region | `us-east-1` |
| Signing and addressing | Signature V4, path-style |
| Credentials | `KOOLER_ACCESS_KEY` and `KOOLER_SECRET_KEY` |

With AWS CLI v2, run this in the shell where you exported the credentials.
The final command prints `hello from Kooler`.

```sh
export AWS_ACCESS_KEY_ID="$KOOLER_ACCESS_KEY"
export AWS_SECRET_ACCESS_KEY="$KOOLER_SECRET_KEY"
export AWS_DEFAULT_REGION=us-east-1
export AWS_ENDPOINT_URL_S3=http://127.0.0.1:9000
aws s3 mb s3://example
printf 'hello from Kooler\n' | aws s3 cp - s3://example/hello.txt
aws s3 cp s3://example/hello.txt -
```

Generate presigned URLs with the hostname the recipient will use. For
example, a browser on your laptop usually can't resolve `kooler:9000`.
See [presigned uploads and downloads](#presigned-uploads-and-downloads).

## Conditional downloads

On `main`, GET and HEAD accept `If-None-Match` as a comma-separated list
or as repeated headers. If any ETag matches, Kooler returns `304` with no
body. Use `If-Match` to download only a known revision. A weak tag such
as `W/"abc"` can satisfy `If-None-Match` but cannot satisfy `If-Match`.
If no strong tag matches `If-Match`, Kooler returns `412`.

When signing repeated headers with SigV4, join their values in request
order with a comma and no added space. Keep commas inside quoted ETags.

On `main`, the same rules apply to `x-amz-copy-source-if-match` and
`x-amz-copy-source-if-none-match` for `CopyObject` and `UploadPartCopy`.
For example, pass the source ETag as `CopySourceIfMatch` on each part
copy. If the source ETag changes, the copy returns `412` and leaves the
existing destination object or part intact.

## Laravel

On `main`, use Laravel's S3 disk with `league/flysystem-aws-s3-v3` v3.
Create the bucket first. Set `AWS_ENDPOINT` to the Kooler URL reachable
from your app, `AWS_DEFAULT_REGION` to `us-east-1`, and `AWS_BUCKET` to
the bucket name. Supply `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY`
through your secret manager.

In `config/filesystems.php`, use these settings for `disks.s3`:

```php
's3' => [
    'driver' => 's3',
    'key' => env('AWS_ACCESS_KEY_ID'),
    'secret' => env('AWS_SECRET_ACCESS_KEY'),
    'region' => env('AWS_DEFAULT_REGION', 'us-east-1'),
    'bucket' => env('AWS_BUCKET'),
    'endpoint' => env('AWS_ENDPOINT'),
    'use_path_style_endpoint' => true,
    'options' => ['ACL' => 'bucket-owner-full-control'],
],
```

The ACL setting lets Flysystem write to new buckets with
`BucketOwnerEnforced`. The default `private` ACL can cause uploads to fail.
With these settings objects stay private. `setVisibility($path, 'public')` fails, and
`url()` alone grants no access. Use `temporaryUrl()` to share a private
file. For `temporaryUploadUrl()`, send the returned headers with the PUT.
The browser must be able to reach the signed hostname.

The [Laravel 12 test](tests/php/test.php) covers reads, writes, streams,
metadata, listings, copy, move, directory operations, deletion, temporary
URLs and a 17 MiB multipart upload. Flysystem's default `checksum()` returns
the ETag, which differs from a whole-file MD5 for multipart uploads.

### Public files in Laravel

On `main`, create a separate bucket for avatars or product photos. Run
these commands with administrator credentials on the Kooler endpoint:

```sh
aws s3api create-bucket --bucket laravel-assets --object-ownership BucketOwnerPreferred
aws s3api put-public-access-block --bucket laravel-assets \
  --public-access-block-configuration 'BlockPublicAcls=false,IgnorePublicAcls=false,BlockPublicPolicy=true,RestrictPublicBuckets=true'
```

Copy the private `s3` disk above to `disks.assets`, set its `bucket` to
`laravel-assets` and **remove the `options` line**. A fixed ACL overrides
Flysystem's visibility choice. Use an endpoint that browsers can reach.
Give your app a write key scoped to this bucket. Add this statement to
the bucket policy, replacing `app` with that key's access ID:

```json
{
  "Effect": "Allow",
  "Principal": {"AWS": "app"},
  "Action": ["s3:GetObjectAcl", "s3:PutObjectAcl"],
  "Resource": "arn:aws:s3:::laravel-assets/avatars/*"
}
```

```php
$assets = Storage::disk('assets');
$path = 'avatars/profile.txt';
$assets->put($path, 'Hello', 'public');
$url = $assets->url($path);
// Anyone can read this URL while the object is public.
$assets->setVisibility($path, 'private');
```

Use `getVisibility($path)` to check the ACL. After revocation, a new
anonymous request returns 403. See [public object reads](OPERATIONS.md#public-object-reads)
for bucket-wide controls. On `main`, `setVisibility()` leaves the file
contents in place, even for large multipart uploads.

## Presigned uploads and downloads

From a checkout, use the `example` bucket you created above to upload this
README and generate a five-minute download link:

```sh
aws s3 cp README.md s3://example/docs/readme.md
aws s3 ls s3://example/ --recursive
aws s3 presign s3://example/docs/readme.md --expires-in 300
```

For a presigned upload, generate the URL on a trusted backend using boto3:

```python
import boto3
from botocore.config import Config

s3 = boto3.client("s3", endpoint_url="http://127.0.0.1:9000",
                  region_name="us-east-1", config=Config(
                      signature_version="s3v4", s3={"addressing_style": "path"}))
url = s3.generate_presigned_url("put_object", ExpiresIn=300,
    Params={"Bucket": "example", "Key": "uploads/photo.jpg", "ContentType": "image/jpeg"})
```

Send a `PUT` to that URL with `Content-Type: image/jpeg` and the raw bytes.
The HTTP method, host, path, query and signed headers must match. Treat the
URL as a bearer credential. URLs can be valid for up to seven days.
