FROM debian:bookworm-slim
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
    qemu-system-x86 linux-image-cloud-amd64 busybox-static iproute2 socat sqlite3 \
    cpio kmod e2fsprogs openssl python3-boto3 python3-pexpect && rm -rf /var/lib/apt/lists/*
WORKDIR /run-test
COPY build.sh init ./
RUN sh build.sh
CMD ["sh", "/run.sh"]
