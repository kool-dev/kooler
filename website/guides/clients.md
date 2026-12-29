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
