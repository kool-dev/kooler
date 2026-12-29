# Serve a static website

On `main`, Kooler can serve one bucket on a dedicated hostname. A visitor
can open `/docs/` and read `docs/index.html` without an S3 key. Hosting is
off by default. The published `0.9.0` image doesn't include it.

**Use a separate bucket for public content.** Anyone who can upload to a
published key can run JavaScript in your site's origin. Keep credentials,
private uploads and application cookies away from that origin.

## Try it locally

Start a build from `main` with `KOOLER_WEBSITE=pages.example.test/site-example`.
The format is `hostname/bucket`. Use a lowercase DNS hostname without a
port, outside `KOOLER_DOMAIN`. Keep your usual S3 endpoint for administration.
The example uses a fresh bucket and the [AWS CLI settings](/kooler/clients/).

```sh
aws s3 mb s3://site-example
printf '<h1>Welcome</h1>\n' | aws s3 cp - s3://site-example/index.html --content-type text/html
printf '<h1>Page missing</h1>\n' | aws s3 cp - s3://site-example/404.html --content-type text/html
aws s3api put-bucket-website --bucket site-example \
  --website-configuration '{"IndexDocument":{"Suffix":"index.html"},"ErrorDocument":{"Key":"404.html"}}'
```

The bucket is still private. These next commands replace the bucket's
Public Access Block settings and policy. They publish only the two keys
above. Keep both ACL protections enabled.

```sh
aws s3api put-public-access-block --bucket site-example \
  --public-access-block-configuration 'BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=false,RestrictPublicBuckets=false'
aws s3api put-bucket-policy --bucket site-example --policy '{
  "Version":"2012-10-17",
  "Statement":[{
    "Effect":"Allow","Principal":"*","Action":"s3:GetObject",
    "Resource":["arn:aws:s3:::site-example/index.html","arn:aws:s3:::site-example/404.html"]
  }]}'
curl -i -H 'Host: pages.example.test' "$AWS_ENDPOINT_URL_S3/"
```

You should see `200` and the welcome heading. A request for `/private`
returns `403` with the error page. To publish a directory, add a resource
such as `arn:aws:s3:::site-example/docs/*`. A missing file under that
allowed prefix returns `404`. A matching explicit deny always wins.

## Routing and access

- The bucket must use `BucketOwner`, the default [request payment setting](OPERATIONS.md#bucket-request-payment).
  `Requester` blocks anonymous reads and redirects, even with a public policy.
- The website accepts GET and HEAD for current objects. It ignores query
  parameters, including version IDs and signed response overrides. It
  supports byte ranges and conditional reads. It never lists a directory.
- A trailing slash appends the index suffix. `/docs` first looks for an
  exact key. If it's absent and both keys are public, Kooler redirects to
  `/docs/` when the index exists.
- `RedirectAllRequestsTo` replaces the index configuration. With an index
  you can set up to 50 ordered `RoutingRules`. Prefix redirects run before
  lookup for allowed keys. Error rules handle `403` and `404` before the
  custom error document. Kooler checks the error key separately and keeps
  the original status. Redirects support 301, 302, 303, 307 and 308. Omit
  `Protocol` to inherit the visitor's scheme.
- The website policy grants only `s3:GetObject` to `*`. This grant has no
  effect on the signed S3 API. `aws:SecureTransport` checks direct TLS;
  Kooler ignores forwarded scheme headers and internal HA encryption.

## Redirect one object

On `main`, you can keep an old link working after you move a page. Add
`arn:aws:s3:::site-example/old.html` to the policy's `Resource` list above
and reapply the policy. Then create an object that points to the new page:

```sh
aws s3api put-object --bucket site-example --key old.html \
  --website-redirect-location /index.html
aws s3api head-object --bucket site-example --key old.html \
  --query WebsiteRedirectLocation --output text
curl -I -H 'Host: pages.example.test' "$AWS_ENDPOINT_URL_S3/old.html"
```

The signed HEAD prints `/index.html`. The website returns `301` with
`Location: /index.html` and an empty body. Signed S3 GET still downloads
the stored bytes. Kooler checks public access before revealing the target,
and matching bucket redirects take precedence. A redirect on an index
object also applies when a visitor requests its directory. A custom error
page keeps its original error status.

Use a path starting with a single `/` or an absolute HTTP or HTTPS URL
with a hostname and optional port. Use visible ASCII, up to 2,048 bytes.
Percent-encode spaces and non-ASCII characters. Kooler preserves the
target's query and fragment. It never fetches the destination.

For multipart uploads, set `WebsiteRedirectLocation` at initiation.
For copies, specify it on the destination even with `MetadataDirective=COPY`.
Uploading or copying without the field clears the redirect on the new
version. Browsers may cache a permanent redirect after you change it.

## Expose the site safely

The website shares the S3 listener. Anyone who can connect can set `Host`,
even without a DNS record. Keep the listener private. Configure a TLS proxy
to accept only the website hostname on the public route, set the upstream
`Host` to that exact name, allow only GET and HEAD, and reject `/.kooler/`.
Keep the console and S3 endpoint on a separate private route. Remove the
public route before disabling the hostname or changing its mapping.

In [HA](/kooler/cluster/), set the same `KOOLER_WEBSITE` on all voters.
After a restore, check the saved policy before enabling the hostname.

## Stop serving the site

Either policy block below stops new reads immediately. Deleting the
website configuration also stops delivery, but leaves the policy in place.
For this example, remove the public grant as well:

```sh
aws s3api put-public-access-block --bucket site-example \
  --public-access-block-configuration 'BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true'
aws s3api delete-bucket-policy --bucket site-example
aws s3api delete-bucket-website --bucket site-example
```

Previously downloaded or cached pages may still be visible. Purge any
proxy or CDN caches separately.
