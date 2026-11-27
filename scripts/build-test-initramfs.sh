#!/usr/bin/env bash
# Run inside the Fedora test-kernel container stage, never on the developer host.
set -euo pipefail

output=${1:?usage: build-test-initramfs.sh OUTPUT_DIRECTORY}
mkdir -p "$output"
kernel_version=$(find /usr/lib/modules -mindepth 1 -maxdepth 1 -type d -printf '%f\n' | sort -V | tail -n 1)
test -n "$kernel_version"
test -f "/usr/lib/modules/$kernel_version/vmlinuz"

# Loading the virtio NIC in the initramfs means freshly installed roots need no
# copy of the test kernel's modules. overlay is used only by the provisioner.
dracut --force --no-hostonly --no-hostonly-cmdline \
    --no-hostonly-default-device --no-hostonly-i18n \
    --modules 'bash rootfs-block kernel-modules base udev-rules shutdown' \
    --force-drivers 'virtio_pci virtio_blk virtio_net squashfs overlay ext4 erofs loop binfmt_misc' \
    --filesystems 'squashfs ext4 erofs' \
    "$output/initrd.img" "$kernel_version"
cp "/usr/lib/modules/$kernel_version/vmlinuz" "$output/vmlinuz"
printf '%s\n' "$kernel_version" > "$output/kernel-version"
# Dracut defaults to 0600. These generic CI boot files contain no credentials;
# the unprivileged Actions artifact uploader must be able to read them.
chmod 0644 "$output/vmlinuz" "$output/initrd.img" "$output/kernel-version"
