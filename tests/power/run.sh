#!/bin/sh
set -eu
cp -a /libs/. root/app/
cp /binary root/app/kooler
mkdir -p root/app/peer root/app/proc root/app/dev root/app/single
# Reuse the disposable key on each boot, outside all four storage volumes.
openssl rand -out root/app/storage.key 32
openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -days 200 \
    -subj /CN=kooler-peer -addext subjectAltName=DNS:kooler-peer \
    -keyout root/app/peer/tls.key -out root/app/peer/tls.crt
for i in 0 1 2 3; do
    if [ "$i" != 3 ]; then echo "10.1.0.$((i+1)) store-$i.store-headless" >> root/app/etc/hosts; fi
    truncate -s 256M "$i.raw"
    mkfs.ext4 -q -L "store$i" -E lazy_itable_init=0,lazy_journal_init=0 "$i.raw"
done
(cd root && find . | cpio -o -H newc) > initrd
exec python3 -u /driver.py
