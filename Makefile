.PHONY: build package-linux package-macos test blood-test s3-test image console-test js-test chart-test kubernetes-test ha-test benchmark power-test

build:
	blood build --release -o kooler

package-linux package-macos: build
	bash tools/package-native.sh $(@:package-%=%)

test: blood-test s3-test

blood-test: build
	blood check
	blood test
	blood lint

s3-test: build
	uv run --with botocore==1.45.9 python tests/compatibility_test.py
	uv run --with boto3 python tests/s3.py
	uv run --with boto3==1.45.9 python tests/annotations_test.py
	uv run --with boto3==1.45.9 python tests/inventory_test.py
	uv run --with boto3==1.45.9 python tests/analytics_test.py
	uv run --with boto3==1.45.9 python tests/restore_test.py
	uv run --with boto3==1.45.9 python tests/metadata_test.py
	uv run --with boto3==1.45.9 python tests/update_encryption_test.py
	uv run --with boto3==1.45.9 python tests/select_test.py
	uv run --with boto3==1.45.9 python tests/abac_test.py
	uv run --with boto3==1.45.9 python tests/acceleration_test.py
	uv run --with boto3==1.45.9 python tests/directory_test.py
	uv run --with boto3==1.45.9 python tests/torrent_test.py
	uv run --with boto3==1.45.9 python tests/object_response_test.py
	uv run --with boto3 python tests/buckets_test.py
	uv run --with boto3 python tests/get_part_test.py
	uv run --with boto3 --with awscrt python tests/checksum_test.py
	uv run --with boto3 python tests/system_test.py
	uv run --with boto3 python tests/shutdown_test.py
	uv run --with boto3 python tests/engine_test.py
	uv run --with boto3 python tests/keys_test.py
	uv run --with boto3 python tests/replica_test.py
	uv run --with boto3 python tests/bucket_replication_test.py
	uv run --with boto3 python tests/repair_test.py
	uv run --with boto3 python tests/shard_test.py
	uv run --with boto3 python tests/version_test.py
	uv run --with boto3==1.45.9 python tests/delete_marker_test.py
	uv run --with boto3==1.45.9 python tests/completion_retry_test.py
	uv run --with boto3 --with requests python tests/post_test.py
	uv run --with boto3 python tests/lifecycle_test.py
	uv run --with boto3 python tests/transitions_test.py
	uv run --with boto3 python tests/default_class_test.py
	uv run --with boto3 python tests/request_payment_test.py
	uv run --with boto3 python tests/bucket_metrics_test.py
	uv run --with boto3 python tests/headers_test.py
	uv run --with boto3 python tests/cors_test.py
	uv run --with boto3 python tests/website_test.py
	uv run --with boto3 --with requests python tests/site_test.py
	uv run --with boto3 python tests/public_access_test.py
	uv run --with boto3 python tests/visibility_test.py
	uv run --with boto3 python tests/ownership_test.py
	uv run --with boto3 python tests/logging_test.py
	uv run --with boto3 --with requests python tests/notifications_test.py
	uv run --with boto3 python tests/encryption_test.py
	uv run --with boto3 --with requests python tests/policy_test.py

console-test: build
	uv run --with boto3 --with playwright python tests/console_test.py

js-test: build
	npm ci --ignore-scripts --prefix tests/js
	uv run --with boto3 python tests/js_test.py

image: build
	python3 tools/rootfs.py
	docker build -t kooler:local .

ha-test: image
	uv run --with boto3 python tests/ha_test.py

power-test: image
	docker build -t kooler:power tests/power
	docker run --rm --network none -e KOOLER_POWER_STALL -v "$(CURDIR)/.docker/rootfs:/libs:ro" \
		-v "$(CURDIR)/kooler:/binary:ro" -v "$(CURDIR)/tests/power/run.sh:/run.sh:ro" \
		-v "$(CURDIR)/tests/power/power.py:/driver.py:ro" kooler:power

benchmark: image
	uv run --with boto3==1.45.9 python tests/benchmark.py $(BENCH_ARGS)

chart-test:
	uv run --with pyyaml python tests/chart_test.py

kubernetes-test: image
	uv run --with boto3 python tests/kubernetes_test.py
