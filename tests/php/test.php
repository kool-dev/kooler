<?php
require __DIR__ . '/vendor/autoload.php';

use Aws\S3\S3Client;
use Illuminate\Filesystem\AwsS3V3Adapter;
use League\Flysystem\AwsS3V3\AwsS3V3Adapter as Adapter;
use League\Flysystem\Filesystem;

$client = new S3Client([
    'endpoint' => $argv[1],
    'credentials' => ['key' => 'local', 'secret' => 'test-secret'],
    'region' => 'us-east-1',
    'version' => 'latest',
    'use_path_style_endpoint' => true,
    'retries' => 0,
]);
$config = ['bucket' => 'client-test', 'options' => ['ACL' => 'bucket-owner-full-control']];
$adapter = new Adapter($client, $config['bucket'], options: $config['options']);
$disk = new AwsS3V3Adapter(new Filesystem($adapter), $adapter, $config, $client);
$key = 'some/hello + world.txt';
if (!$disk->put($key, 'test') || $disk->get($key) !== 'test' ||
    !$disk->exists($key) || $disk->size($key) !== 4 || $disk->allFiles('some') !== [$key]) {
    throw new RuntimeException('Laravel storage mismatch');
}
$url = $disk->temporaryUrl($key, new DateTimeImmutable('+2 minutes'));
if (file_get_contents($url) !== 'test' || !$disk->delete($key)) {
    throw new RuntimeException('temporary URL or delete failed');
}
echo "Laravel Flysystem passed\n";
