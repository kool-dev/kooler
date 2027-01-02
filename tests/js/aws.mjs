import assert from "node:assert/strict";
import { S3, GetObjectCommand, PutObjectCommand } from "@aws-sdk/client-s3";
import { getSignedUrl } from "@aws-sdk/s3-request-presigner";

const s3 = new S3({
  endpoint: process.argv[2], region: "us-east-1", forcePathStyle: true, maxAttempts: 1,
  credentials: { accessKeyId: "local", secretAccessKey: "test-secret" },
});
const Bucket = "node-test";
const obj = { Bucket, Key: "one/two + café.txt" };
const body = Buffer.from("Hello from the JS SDK");
await s3.createBucket({ Bucket });
await s3.putObject({ ...obj, Body: body, Metadata: { client: "node" } });
const result = await s3.getObject(obj);
assert.equal(result.Metadata.client, "node");
assert.equal(await result.Body.transformToString(), body.toString());
const url = await getSignedUrl(s3, new GetObjectCommand(obj), { expiresIn: 60 });
const get = await fetch(url);
assert.equal(await get.text(), body.toString());
// Browsers usually supply the body after signing. The SDK hoists the
// checksum of an empty body into the signed URL.
const browser = await getSignedUrl(s3, new PutObjectCommand(obj), { expiresIn: 60 });
assert.equal(new URL(browser).searchParams.get("x-amz-checksum-crc32"), "AAAAAA==");
const uploaded = await fetch(browser, { method: "PUT", body });
assert.equal(uploaded.status, 200, await uploaded.text());
assert.equal(uploaded.headers.get("x-amz-checksum-crc32"), null);
const altered = new URL(browser);
altered.searchParams.set("x-amz-checksum-crc32", "AAAAAQ==");
assert.equal((await fetch(altered, { method: "PUT", body })).status, 403);
const meta = await getSignedUrl(s3, new PutObjectCommand({
  ...obj, Metadata: { owner: "alice", note: "a + b" },
}), { expiresIn: 60 });
assert.equal((await fetch(meta, { method: "PUT", body })).status, 200);
assert.deepEqual((await s3.headObject(obj)).Metadata, { owner: "alice", note: "a + b" });
const read = await s3.getObject(obj);
assert.equal(read.Metadata.owner, "alice");
assert.equal(await read.Body.transformToString(), body.toString());
// A real checksum header remains binding, including on a presigned PUT.
const signed = await getSignedUrl(s3, new PutObjectCommand({ ...obj, Body: body }), { expiresIn: 60 });
const crc = new URL(signed).searchParams.get("x-amz-checksum-crc32");
assert.ok(crc);
const upload = await getSignedUrl(s3, new PutObjectCommand({ ...obj, ChecksumCRC32: crc }), {
  expiresIn: 60, unhoistableHeaders: new Set(["x-amz-checksum-crc32"]),
});
const headers = { "x-amz-checksum-crc32": crc };
assert.equal((await fetch(upload, { method: "PUT", headers, body: Buffer.alloc(body.length) })).status, 400);
const put = await fetch(upload, { method: "PUT", headers, body });
assert.equal(put.status, 200, await put.text());
assert.equal((await s3.listObjectsV2({ Bucket })).Contents[0].Key, obj.Key);
await s3.deleteObject(obj);
await s3.deleteBucket({ Bucket });
s3.destroy();
console.log("AWS SDK for JavaScript passed");
