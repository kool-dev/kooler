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
const upload = await getSignedUrl(s3, new PutObjectCommand({ ...obj, Body: body }), { expiresIn: 60 });
assert.equal((await fetch(upload, { method: "PUT", body: Buffer.alloc(body.length) })).status, 400);
const put = await fetch(upload, { method: "PUT", body });
assert.equal(put.status, 200, await put.text());
assert.equal((await s3.listObjectsV2({ Bucket })).Contents[0].Key, obj.Key);
await s3.deleteObject(obj);
await s3.deleteBucket({ Bucket });
s3.destroy();
console.log("AWS SDK for JavaScript passed");
