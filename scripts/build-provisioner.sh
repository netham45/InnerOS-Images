#!/usr/bin/env bash
# Build the reusable installer; include the stock-kernel CI harness unless --release-only is passed.
set -euo pipefail

repo_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
# shellcheck source=build/versions.env
source "$repo_dir/build/versions.env"
output=${1:-"$repo_dir/dist"}
target=provisioner-test
case ${2:-} in
    '') ;;
    --release-only) target=provisioner ;;
    *) printf 'Usage: %s [OUTPUT] [--release-only]\n' "$0" >&2; exit 2 ;;
esac
mkdir -p "$output"
output=$(cd -- "$output" && pwd)
if [[ -e "$output/provisioner.squashfs" ]]; then
    printf 'Refusing to replace existing %s/provisioner.squashfs\n' "$output" >&2
    exit 1
fi
for tool in docker mksquashfs tar git python3; do
    command -v "$tool" >/dev/null || { printf 'Missing build dependency: %s\n' "$tool" >&2; exit 1; }
done
sources="$repo_dir/build-work/sources"
python3 "$repo_dir/scripts/cache-mkosi.py" "$sources/mkosi-$MKOSI_COMMIT.tar.gz" \
    "https://codeload.github.com/systemd/mkosi/tar.gz/$MKOSI_COMMIT" "$MKOSI_SHA256"

privileged=()
if [[ $EUID -ne 0 ]]; then
    privileged=(sudo)
fi
source_revision=$(git -C "$repo_dir" rev-parse HEAD)
source_epoch=$(git -C "$repo_dir" show -s --format=%ct HEAD)
work_dir=$(mktemp -d "$output/.inneros-build.XXXXXXXX")
mkdir -p "$work_dir/tmp"
export TMPDIR="$work_dir/tmp" TMP="$work_dir/tmp" TEMP="$work_dir/tmp"
image_name="inneros-provisioner-build:${source_revision:0:12}"
container_id=
cleanup() {
    if [[ -n "$container_id" ]]; then docker rm -f "$container_id" >/dev/null 2>&1 || true; fi
    "${privileged[@]}" rm -rf -- "$work_dir"
}
trap cleanup EXIT

docker build --pull --platform linux/amd64 --target "$target" \
    --build-context "deps=$sources" \
    --file "$repo_dir/build/Containerfile" \
    --build-arg "FEDORA_RELEASE=$FEDORA_RELEASE" \
    --build-arg "MKOSI_COMMIT=$MKOSI_COMMIT" \
    --build-arg "SOURCE_REVISION=$source_revision" \
    --tag "$image_name" "$repo_dir"
container_id=$(docker create "$image_name")
docker cp "$container_id:/opt/inneros-ci/." "$output/"
mkdir "$work_dir/rootfs"
docker export "$container_id" | \
    "${privileged[@]}" tar --numeric-owner --xattrs --acls -xpf - -C "$work_dir/rootfs"

# Docker's transport markers and the CI-only kernel are not part of the booted
# installer. Everything else comes from Fedora packages or this repository.
"${privileged[@]}" rm -f "$work_dir/rootfs/.dockerenv" "$work_dir/rootfs/run/.containerenv"
"${privileged[@]}" rm -rf "$work_dir/rootfs/opt/inneros-ci"
# Docker bind-mounts resolv.conf while building/running containers. Replace the
# exported file here, where it is a normal filesystem entry, not a busy mount.
"${privileged[@]}" rm -f "$work_dir/rootfs/etc/resolv.conf"
"${privileged[@]}" ln -s /run/systemd/resolve/stub-resolv.conf "$work_dir/rootfs/etc/resolv.conf"
"${privileged[@]}" mksquashfs "$work_dir/rootfs" "$output/provisioner.squashfs" \
    -noappend -comp xz -b 1M -processors 2 -no-progress \
    -mkfs-time "$source_epoch" -all-time "$source_epoch"
"${privileged[@]}" chown "$(id -u):$(id -g)" "$output/provisioner.squashfs"
(
    cd "$output"
    files=(provisioner.squashfs build-info.json)
    if [[ $target == provisioner-test ]]; then
        files+=(vmlinuz initrd.img kernel-version provisioner-packages.txt)
    fi
    sha256sum "${files[@]}" > SHA256SUMS
)
printf 'Built %s/provisioner.squashfs\n' "$output"
