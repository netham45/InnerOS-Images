#!/bin/sh
set -eu

# Run the distribution's own snap binary with mkosi's network-enabled chroot.
# Assemble separately so incomplete downloads never look like a finished seed.
stage=$(mkosi-chroot mktemp -d /var/lib/snapd/.inneros-seed.XXXXXX)
trap 'rm -rf -- "$BUILDROOT$stage"' EXIT
mkosi-chroot /usr/bin/snap prepare-image --classic --arch=amd64 \
    --snap=snapd --snap=core --snap=bare --snap=core26 \
    --snap=gnome-core26 --snap=mesa-2604 --snap=gtk-common-themes \
    --snap=firefox '' "$stage"
seed="$BUILDROOT$stage/var/lib/snapd/seed"
test -s "$seed/seed.yaml"
destination="$BUILDROOT/var/lib/snapd/seed"
if test -d "$destination"; then
    rmdir "$destination"
fi
mv -- "$seed" "$destination"
