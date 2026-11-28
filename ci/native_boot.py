"""Select the current native OSTree boot entry after first-boot configuration.

libostree writes BLS ``version = deployment_count - deployment_index`` and
defines deployment index zero as the default. This is an ordering number, not
the distribution or kernel version. See ``install_deployment_kernel`` in:
https://github.com/ostreedev/ostree/blob/main/src/libostree/ostree-sysroot-deploy.c

This helper reads only the mounted guest. It neither changes its deployment nor
tries to emulate GRUB or firmware state that the external-kernel VM does not use.
"""

import fnmatch
from pathlib import Path, PurePosixPath
import re
import shlex


_DEPLOYMENT = re.compile(
    r"/ostree/deploy/([A-Za-z0-9_.-]+)/deploy/([0-9a-f]{64})\.([0-9]+)"
)
_BOOT_ARGUMENT = re.compile(
    r"/ostree/boot\.[01]/([A-Za-z0-9_.-]+)/[0-9a-f]{64}/[0-9]+"
)


def _absolute(value):
    if (not isinstance(value, str) or not value.startswith("/")
            or "\x00" in value or ".." in PurePosixPath(value).parts):
        raise ValueError(f"Invalid native boot path: {value!r}")
    return value


def _resolved(target, name, resolve_path):
    path = Path(resolve_path(target, _absolute(name)))
    # The caller resolves absolute guest symlinks inside the guest. Retain a
    # separate containment check so a mistaken resolver cannot expose host files.
    if not path.is_absolute() or not path.is_relative_to(target):
        raise ValueError(f"Native boot path escaped the target: {name}")
    return path


def _fields(path):
    fields = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        parts = stripped.split(None, 1)
        if len(parts) != 2:
            raise ValueError(f"Malformed boot configuration line in {path.name}")
        key, value = parts
        fields.setdefault(key.lower(), []).append(value)
    return fields


def _one(fields, name, source):
    values = fields.get(name, [])
    if len(values) != 1 or not values[0]:
        raise ValueError(f"Expected exactly one {name} in {source}")
    return values[0]


def _boot_file(target, value, resolve_path):
    value = _absolute(value)
    # libostree's bootprefix option emits /boot/ostree/...; without it, the
    # paths are relative to the boot filesystem and start with /ostree/....
    guest_path = value if value.startswith("/boot/") else "/boot" + value
    path = _resolved(target, guest_path, resolve_path)
    if not path.is_file():
        raise ValueError(f"Native boot file does not exist: {guest_path}")
    return "/" + path.relative_to(target).as_posix()


def select_native_boot(target: Path, resolve_path) -> dict:
    """Return the current default BLS entry and its resolved deployment paths.

    ``resolve_path(target, absolute_guest_path)`` must resolve guest symlinks
    without following absolute symlinks onto the host. The VM harness supplies
    its ``rooted`` helper. Unsupported firmware-selected defaults and ambiguous
    priorities fail instead of silently booting the old installation manifest.
    """
    target = Path(target).resolve()
    entries_directory = _resolved(target, "/boot/loader/entries", resolve_path)
    if not entries_directory.is_dir():
        raise ValueError("Current native BLS entries directory is missing")
    entries = []
    for candidate in sorted(entries_directory.glob("*.conf")):
        guest_path = "/" + candidate.relative_to(target).as_posix()
        path = _resolved(target, guest_path, resolve_path)
        if not path.is_file():
            raise ValueError(f"Native BLS entry is not a file: {candidate.name}")
        fields = _fields(path)
        version = _one(fields, "version", candidate.name)
        if not re.fullmatch(r"[1-9][0-9]*", version):
            raise ValueError(f"Non-numeric OSTree BLS priority in {candidate.name}")
        entries.append((int(version), candidate.name, path, fields))
    if not entries:
        raise ValueError("No current native BLS entries found")

    loader = _resolved(target, "/boot/loader/loader.conf", resolve_path)
    if loader.exists():
        defaults = _fields(loader).get("default", [])
        if len(defaults) > 1:
            raise ValueError("Multiple loader.conf default selectors are ambiguous")
        if defaults:
            pattern = defaults[0]
            if pattern.startswith("@") or "/" in pattern or any(c.isspace() for c in pattern):
                raise ValueError(f"Unsupported loader.conf default selector: {pattern}")
            entries = [entry for entry in entries if any(
                fnmatch.fnmatchcase(name.casefold(), pattern.casefold())
                for name in (entry[1], entry[1].removesuffix(".conf"))
            )]
            if not entries:
                raise ValueError("loader.conf default does not match a native BLS entry")

    highest = max(entry[0] for entry in entries)
    selected = [entry for entry in entries if entry[0] == highest]
    if len(selected) != 1:
        raise ValueError("Native BLS default priority is ambiguous")
    _, name, entry_path, fields = selected[0]
    options = _one(fields, "options", name)
    words = shlex.split(options)
    roots = [word.removeprefix("ostree=") for word in words if word.startswith("ostree=")]
    if len(roots) != 1:
        raise ValueError("Selected native BLS entry must contain exactly one ostree= argument")
    boot_argument = _BOOT_ARGUMENT.fullmatch(_absolute(roots[0]))
    if not boot_argument:
        raise ValueError("Selected native BLS entry has an unsupported ostree= path")
    deployment = _resolved(target, roots[0], resolve_path)
    root = "/" + deployment.relative_to(target).as_posix()
    identity = _DEPLOYMENT.fullmatch(root)
    if (not identity or identity[1] != boot_argument[1] or not deployment.is_dir()
            or not _resolved(target, root + "/usr/lib/systemd/systemd", resolve_path).is_file()):
        raise ValueError("Native BLS entry does not resolve to a valid OSTree deployment")
    var = "/ostree/deploy/" + identity[1] + "/var"
    if not _resolved(target, var, resolve_path).is_dir():
        raise ValueError("Native deployment shared var directory is missing")

    return {
        "method": "ostree",
        "root": root,
        "var": var,
        "kernel": _boot_file(target, _one(fields, "linux", name), resolve_path),
        "initrd": _boot_file(target, _one(fields, "initrd", name), resolve_path),
        "options": options,
        "bls_entry": "/" + entry_path.relative_to(target).as_posix(),
    }
