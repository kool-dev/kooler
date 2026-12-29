<?php
require __DIR__ . '/vendor/autoload.php';

use Illuminate\Filesystem\FilesystemManager;

$disk = (new FilesystemManager([]))->createS3Driver([
    'driver' => 's3',
    'bucket' => 'client-test',
    'options' => ['ACL' => 'bucket-owner-full-control'],
    'endpoint' => $argv[1],
    'key' => 'local',
    'secret' => 'test-secret',
    'region' => 'us-east-1',
    'version' => 'latest',
    'use_path_style_endpoint' => true,
    'retries' => 0,
]);
$key = 'some/hello + world.txt';
if (!$disk->put($key, 'test') || $disk->get($key) !== 'test' ||
    !$disk->exists($key) || $disk->size($key) !== 4 || $disk->allFiles('some') !== [$key]) {
    throw new RuntimeException('Laravel storage mismatch');
}
if ($disk->getVisibility($key) !== 'private' || $disk->mimeType($key) !== 'text/plain' ||
    $disk->lastModified($key) <= 0 || $disk->checksum($key) !== md5('test')) {
    throw new RuntimeException('Laravel metadata mismatch');
}
if (!$disk->copy($key, 'some/copy.txt') || !$disk->move('some/copy.txt', 'some/moved.txt') ||
    !$disk->missing('some/copy.txt') || $disk->get('some/moved.txt') !== 'test') {
    throw new RuntimeException('Laravel copy or move failed');
}
$stream = $disk->readStream($key);
if (!is_resource($stream) || !$disk->writeStream('some/stream.txt', $stream) ||
    $disk->get('some/stream.txt') !== 'test') {
    throw new RuntimeException('Laravel streams failed');
}
if (is_resource($stream)) {
    fclose($stream);
}
$upload = $disk->temporaryUploadUrl('some/direct.txt', new DateTimeImmutable('+2 minutes'));
$headers = ['Content-Type: text/plain'];
foreach ($upload['headers'] as $name => $values) {
    $headers[] = $name . ': ' . implode(', ', $values);
}
$context = stream_context_create(['http' => [
    'method' => 'PUT', 'header' => $headers, 'content' => 'direct',
]]);
if (file_get_contents($upload['url'], false, $context) === false || $disk->get('some/direct.txt') !== 'direct') {
    throw new RuntimeException('Laravel temporary upload failed');
}
$url = $disk->temporaryUrl($key, new DateTimeImmutable('+2 minutes'));
if (file_get_contents($url) !== 'test' || !$disk->delete($key)) {
    throw new RuntimeException('temporary URL or delete failed');
}
if ($disk->setVisibility('some/direct.txt', 'public') ||
    $disk->getVisibility('some/direct.txt') !== 'private') {
    throw new RuntimeException('public ACL unexpectedly accepted');
}
$large = str_repeat('m', 17 * 1024 * 1024);
if (!$disk->put('some/large.bin', $large) || !str_contains($disk->checksum('some/large.bin'), '-') ||
    $disk->get('some/large.bin') !== $large) {
    throw new RuntimeException('Laravel multipart upload failed');
}
if (!$disk->makeDirectory('some/nested') || !$disk->directoryExists('some/nested') ||
    !$disk->deleteDirectory('some') || $disk->directoryExists('some')) {
    throw new RuntimeException('Laravel directory operations failed');
}
echo "Laravel Flysystem passed: metadata, copy, move, streams, multipart, temporary PUT/GET, directories, delete and public ACL rejection\n";
