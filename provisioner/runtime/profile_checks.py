"""Inspect signed upstream template artifacts without probing the host GPU."""

import json
from pathlib import Path

UBUNTU_SNAPS = ("snapd", "core", "bare", "core26", "gnome-core26", "mesa-2604",
                "gtk-common-themes", "firefox")


def venus_files(root: Path, distribution: str) -> dict[str, str]:
    if distribution in {"fedora", "bazzite"}:
        manifest = "/usr/share/vulkan/icd.d/virtio_icd.x86_64.json"
        library = "/usr/lib64/libvulkan_virtio.so"
    elif distribution == "arch":
        manifest = "/usr/share/vulkan/icd.d/virtio_icd.json"
        library = "/usr/lib/libvulkan_virtio.so"
    else:
        manifest = "/usr/share/vulkan/icd.d/virtio_icd.json"
        library = "/usr/lib/x86_64-linux-gnu/libvulkan_virtio.so"
    icd = root / manifest.lstrip("/")
    so = root / library.lstrip("/")
    if not icd.is_file() or not so.is_file():
        raise ValueError(f"Missing Vulkan Venus ICD or library: {manifest}, {library}")
    driver = json.loads(icd.read_text())["ICD"]["library_path"]
    if driver not in (library, so.name):
        raise ValueError(f"The Venus ICD does not reference its installed library: {manifest}")
    return {"manifest": manifest, "library": library}


def ubuntu_snap_seed(root: Path) -> dict[str, str]:
    seed = root / "var/lib/snapd/seed"
    manifest = seed / "seed.yaml"
    if not manifest.is_file() or not any(path.is_file() and path.stat().st_size
                                         for path in (seed / "assertions").glob("*")):
        raise ValueError("Missing signed Ubuntu snap seed metadata")
    metadata = manifest.read_text()
    snaps = {}
    for name in UBUNTU_SNAPS:
        files = [path for path in (seed / "snaps").glob(f"{name}_[0-9]*.snap")
                 if path.is_file() and path.stat().st_size]
        if len(files) != 1 or files[0].name not in metadata:
            raise ValueError(f"Ubuntu snap seed is missing a signed revision of {name}")
        snaps[name] = files[0].name
    return snaps
