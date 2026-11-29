#!/usr/bin/env bash
# Install upstream Bazzite as a native OSTree deployment. No flattened rootfs.
set -euo pipefail

if [[ $# != 3 ]]; then
    echo "usage: bazzite.sh TARGET_ROOT WORKDIR OCI_REFERENCE" >&2
    exit 2
fi

target=$(realpath -e -- "$1")
work=$(realpath -e -- "$2")
source_image=$3
[[ $EUID == 0 ]] || { echo "Bazzite installation requires root" >&2; exit 1; }
mountpoint -q "$target" || { echo "Target must already be mounted" >&2; exit 1; }
[[ $target != / && $work == "$target"/.inneros-work* ]] || {
    echo "Build workspace must be on the installation target" >&2
    exit 1
}
[[ $source_image =~ ^ghcr\.io/ublue-os/bazzite(:[A-Za-z0-9_][A-Za-z0-9_.-]*|@sha256:[0-9a-f]{64})$ ]] || {
    echo "Only the upstream Bazzite KDE repository is supported" >&2
    exit 1
}

for program in podman skopeo python3 mount umount; do
    command -v "$program" >/dev/null || { echo "Missing $program" >&2; exit 1; }
done

# The provisioner is ephemeral. Keep both container storage and bootc's large
# temporary objects on the target disk instead of the RAM-backed root overlay.
mkdir -p "$work/containers" "$work/tmp" /var/lib/containers /run/udev
if mountpoint -q /var/lib/containers; then
    echo "Refusing to replace existing container-storage mount" >&2
    exit 1
fi
mount --bind "$work/containers" /var/lib/containers
cleanup() {
    local status=$?
    trap - EXIT
    if podman container exists inneros-bazzite-install; then
        podman rm --force inneros-bazzite-install >/dev/null || status=1
    fi
    umount /var/lib/containers || status=1
    exit "$status"
}
trap cleanup EXIT

export TMPDIR="$work/tmp"
printf '%s\n' '[InnerOS] Resolving the upstream Bazzite image'
source_digest=$(skopeo inspect --override-arch amd64 --override-os linux \
    --format '{{.Digest}}' "docker://$source_image")
[[ $source_digest =~ ^sha256:[0-9a-f]{64}$ ]] || {
    echo "Registry did not return an OCI digest" >&2
    exit 1
}
resolved_image="ghcr.io/ublue-os/bazzite@$source_digest"
printf '%s\n' '[InnerOS] Downloading the Bazzite image with Podman'
podman pull --quiet=false --arch amd64 "$resolved_image"

# Alongside installation first clears an existing boot directory. This is a
# freshly formatted disk, so provide that directory before invoking bootc.
mkdir -p "$target/boot"

# Use the installer bundled in the actual upstream image so its OSTree,
# SELinux, and bootc configuration stay matched. Alongside mode preserves the
# explicitly reserved build cache on this otherwise freshly formatted target.
printf '%s\n' '[InnerOS] Writing the native OSTree deployment with bootc'
podman run --rm --name inneros-bazzite-install --pull=never \
    --privileged --pid=host --ipc=host --network=host \
    --security-opt label=disable \
    --volume /dev:/dev \
    --volume /run/udev:/run/udev \
    --volume /var/lib/containers:/var/lib/containers \
    --volume "$work/tmp:/var/tmp" \
    --volume "$target:/target:rslave" \
    "$resolved_image" \
    bootc install to-filesystem \
        --bootloader=none \
        --replace=alongside \
        --skip-finalize \
        --stateroot=inneros \
        --enforce-container-sigpolicy \
        --target-imgref="$source_image" \
        /target

# Return real deployment/boot paths, never guess a deployment checksum. Keep
# metadata outside the immutable deployment; the caller embeds it in its final
# installation marker before removing the build workspace.
python3 - "$target" "$work/boot.json" "$source_image" "$source_digest" <<'PY'
import json
from pathlib import Path
import shlex
import sys

target, destination = Path(sys.argv[1]), Path(sys.argv[2])


def relative_existing(path):
    resolved = path.resolve(strict=True)
    return "/" + str(resolved.relative_to(target))


deployments = [
    p for p in (target / "ostree/deploy/inneros/deploy").glob("*.0")
    if p.is_dir() and (p / "usr/lib/systemd/systemd").is_file()
]
if len(deployments) != 1:
    raise SystemExit("Expected exactly one newly installed Bazzite deployment")
deployment = deployments[0]

entries = sorted((target / "boot/loader/entries").glob("*.conf"))
if len(entries) != 1:
    raise SystemExit("Expected exactly one Bazzite boot-loader specification entry")
entry = {}
for line in entries[0].read_text().splitlines():
    if not line.strip() or line.lstrip().startswith("#"):
        continue
    parts = line.split(None, 1)
    if len(parts) == 2:
        entry.setdefault(parts[0], []).append(parts[1].strip())
for field in ("linux", "initrd", "options"):
    if len(entry.get(field, [])) != 1:
        raise SystemExit(f"Expected one {field} in Bazzite boot entry")


def boot_file(value):
    if ".." in Path(value).parts:
        raise SystemExit("Unexpected traversal in upstream boot entry")
    # BLS paths are normally relative to /boot. OSTree can also emit /boot/...
    # for installations without a separate boot filesystem.
    candidates = [target / value.lstrip("/"), target / "boot" / value.lstrip("/")]
    candidates = [p for p in candidates if p.is_file()]
    if not candidates:
        raise SystemExit(f"Missing upstream boot artifact: {value}")
    return relative_existing(candidates[0])


options = entry["options"][0]
if not any(p.startswith("ostree=") for p in shlex.split(options)):
    raise SystemExit("Bazzite entry does not describe a native OSTree deployment")
metadata = {
    "method": "ostree",
    "root": relative_existing(deployment),
    "var": relative_existing(target / "ostree/deploy/inneros/var"),
    "kernel": boot_file(entry["linux"][0]),
    "initrd": boot_file(entry["initrd"][0]),
    "options": options,
    "source_image": sys.argv[3],
    "source_digest": sys.argv[4],
}
destination.write_text(json.dumps(metadata, indent=2) + "\n")
PY
