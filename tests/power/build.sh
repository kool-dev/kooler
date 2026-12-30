set -eu
kernel=$(ls /lib/modules)
cp "/boot/vmlinuz-$kernel" kernel
mkdir -p root/bin root/dev root/proc root/sys root/run root/tmp root/mnt root/app
cp /bin/busybox root/bin/
cp init root/init
chmod +x root/init
for tool in ip socat sqlite3 fallocate; do
    cp "$(command -v "$tool")" root/bin/
    ldd "$(command -v "$tool")" | awk '/=> \// {print $3} /^\s*\// {print $1}' |
        xargs -r cp -L --parents -t root
done
cp -L --parents /lib64/ld-linux-x86-64.so.2 root
mv root/bin/ip root/ip
for mod in virtio_pci virtio_blk virtio_net ext4 veth bridge; do
    modprobe --show-depends --set-version "$kernel" "$mod"
done | awk '$1=="insmod" && !seen[$2]++ {print $2}' > root/modules
xargs -a root/modules cp --parents -t root
