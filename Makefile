.PHONY: build test image image-ha console-test js-test chart-test kubernetes-test ha-test

build:
	blood build --release -o kooler

test: build
	blood check
	blood test
	blood lint
	uv run --with boto3 python tests/s3.py
	uv run --with boto3 python tests/system_test.py
	uv run --with boto3 python tests/shutdown_test.py
	uv run --with boto3 python tests/engine_test.py
	uv run --with boto3 python tests/replica_test.py
	uv run --with boto3 python tests/repair_test.py
	uv run --with boto3 python tests/shard_test.py
	uv run --with boto3 python tests/version_test.py
	uv run --with boto3 --with requests python tests/post_test.py
	uv run --with boto3 python tests/lifecycle_test.py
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

image-ha: image
	CGO_ENABLED=0 go -C ha build -trimpath -ldflags="-s -w" -o ../.docker/rootfs/kooler-ha .
	docker build -t kooler:ha .

ha-test: image-ha
	go -C ha test ./...
	uv run --with boto3 python tests/ha_test.py

chart-test:
	uv run --with pyyaml python tests/chart_test.py

kubernetes-test: image
	uv run --with boto3 python tests/kubernetes_test.py
