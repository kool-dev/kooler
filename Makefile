# 0.77.0
TRIVY := aquasec/trivy@sha256:6c905f47039ccead7e05e9c452b9a880e02d5a410d7eb6b70fa71fd9f7f54a36

.PHONY: build package-linux package-macos test blood-test s3-test native-test security-scan image console-test js-test chart-test kubernetes-test ha-test benchmark power-test perf-check

build:
	blood build --release -o kooler

perf-check: image
	uv run --with boto3==1.45.9 python tests/perf_check.py

package-linux package-macos: build
	bash tools/package-native.sh $(@:package-%=%)

test: blood-test s3-test

blood-test: build
	blood check
	blood test
	blood lint

s3-test: build
	uv run --with boto3==1.45.9 python tests/http_security_test.py
	uv run --with boto3==1.45.9 python tests/storage_tamper_test.py
	uv run --with botocore==1.45.9 python tests/compatibility_test.py
	uv run --with boto3 python tests/s3.py
	uv run --with boto3==1.45.9 python tests/annotations_test.py
	uv run --with boto3==1.45.9 python tests/inventory_test.py
	uv run --with boto3==1.45.9 python tests/analytics_test.py
	uv run --with boto3==1.45.9 python tests/restore_test.py
	uv run --with boto3==1.45.9 python tests/metadata_test.py
	uv run --with boto3==1.45.9 python tests/update_encryption_test.py
	uv run --with boto3==1.45.9 python tests/abac_test.py
	uv run --with boto3==1.45.9 python tests/directory_test.py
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

# Needs Clang 16+ and OpenSSL headers. The analyzer fails on any finding.
native-test:
	rm -rf .native-test && mkdir .native-test
	for file in src/native/*.c; do \
		clang --analyze --analyzer-output text -Xclang -analyzer-werror \
			-Xclang -analyzer-checker=core,unix,security.FloatLoopCounter,security.insecureAPI.strcpy,security.insecureAPI.gets \
			-Wall -Wextra -Werror -o /dev/null $$file || exit 1; \
	done
	clang -g -O1 -D_GNU_SOURCE -Wall -Wextra -Werror -fsanitize=address,undefined -fno-sanitize-recover=all \
		tests/native/storage_crypto_test.c src/native/storage_crypto.c -lcrypto -o .native-test/crypto
	cd .native-test && ./crypto

# Run after `make image ROOTFS_FLAGS=--dpkg`. Fails on fixable high or critical CVEs in the
# shared libraries that ship in the image.
security-scan:
	test -s .docker/rootfs/var/lib/dpkg/status.d/libc6
	test -s .docker/rootfs/var/lib/dpkg/status.d/libssl3*
	docker run --rm -v "$(CURDIR)/.docker/rootfs:/rootfs:ro" $(TRIVY) \
		rootfs --scanners vuln --ignore-unfixed --severity HIGH,CRITICAL --exit-code 1 /rootfs

console-test: build
	uv run --with boto3 --with playwright python tests/console_test.py

js-test: build
	npm ci --ignore-scripts --prefix tests/js
	uv run --with boto3 python tests/js_test.py

image: build
	python3 tools/rootfs.py $(ROOTFS_FLAGS)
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

.PHONY: soak
soak: image
	uv run --with boto3==1.45.9 python tests/soak.py $(SOAK_ARGS)

chart-test:
	uv run --with pyyaml python tests/chart_test.py

kubernetes-test: image
	uv run --with boto3 python tests/kubernetes_test.py
