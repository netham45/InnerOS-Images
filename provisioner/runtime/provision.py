#!/usr/bin/env python3
"""Install upstream userspace onto one explicitly selected, empty block device."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import shlex
import shutil
import stat
import subprocess
import sys
import time

from config import ConfigError, config_digest, device_path, load_config

PROFILE_ROOT = Path("/usr/share/inneros/profiles")
CONFIG_ROOT = Path("/mnt/config")
TARGET_ROOT = Path("/mnt/target")
RUNTIME_ROOT = Path("/run/inneros")
MANIFEST = ".inneros-install.json"
WORK_NAME = ".inneros-work"


class ProvisionError(RuntimeError):
    pass


def log(message: str) -> None:
    print(f"inneros: {message}", flush=True)


def run(args: list[str | Path], *, capture: bool = False, input: str | None = None,
        check: bool = True, env: dict | None = None) -> subprocess.CompletedProcess:
    argv = [str(arg) for arg in args]
    log("+ " + shlex.join(argv))
    return subprocess.run(argv, check=check, text=True, input=input,
                          stdout=subprocess.PIPE if capture else None,
                          env=env)


def command_line() -> dict[str, str]:
    result = {}
    for arg in Path("/proc/cmdline").read_text().split():
        key, _, value = arg.partition("=")
        result[key] = value
    return result


def atomic_json(path: Path, data: dict) -> None:
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("w") as stream:
        json.dump(data, stream, indent=2, sort_keys=True)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(tmp, path)
    fd = os.open(path.parent, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@contextmanager
def mounted(source: str | Path, destination: Path, *, options: str = "", fstype: str | None = None):
    destination.mkdir(parents=True, exist_ok=True)
    args: list[str | Path] = ["mount"]
    if fstype:
        args += ["-t", fstype]
    if options:
        args += ["-o", options]
    args += [source, destination]
    run(args)
    try:
        yield destination
    finally:
        run(["umount", destination])


def block_identity(device: Path) -> str:
    info = device.stat()
    if not stat.S_ISBLK(info.st_mode):
        raise ProvisionError(f"Not a block device: {device}")
    return f"{os.major(info.st_rdev)}:{os.minor(info.st_rdev)}"


def wait_for_device(path: str, timeout: int = 60) -> Path:
    deadline = time.monotonic() + timeout
    while True:
        candidate = Path(path)
        if candidate.exists():
            resolved = candidate.resolve(strict=True)
            block_identity(resolved)
            return resolved
        if time.monotonic() >= deadline:
            raise ProvisionError(f"Block device did not appear: {path}")
        time.sleep(1)


def find_config_device() -> Path:
    override = command_line().get("inneros.config")
    if override:
        return wait_for_device(device_path(override, "inneros.config"))
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        result = run(["blkid", "-t", "LABEL=INNEROS_CONFIG", "-o", "device"], capture=True, check=False)
        devices = result.stdout.splitlines()
        if len(devices) > 1:
            raise ProvisionError("Multiple INNEROS_CONFIG devices; select one with inneros.config=/dev/...")
        if len(devices) == 1:
            return wait_for_device(devices[0])
        time.sleep(1)
    raise ProvisionError("No config drive labeled INNEROS_CONFIG (expected provision.json at its root)")


def inspect_target(device: Path, config_device: Path, target_config: dict, minimum_gib: int) -> list[dict]:
    """All checks precede mkfs; no fallback to a first/last enumerated disk."""
    identity = block_identity(device)
    if identity == block_identity(config_device):
        raise ProvisionError("The config device cannot be the target")
    tree = json.loads(run([
        "lsblk", "--json", "--bytes", "--paths", "--output", "NAME,TYPE,MAJ:MIN,RO,SIZE,SERIAL,MOUNTPOINTS", device,
    ], capture=True).stdout)["blockdevices"]
    if len(tree) != 1:
        raise ProvisionError("Target did not resolve to exactly one block device")
    disk = tree[0]
    if disk.get("type") not in {"disk", "loop"} or disk.get("children"):
        raise ProvisionError("Target must be a whole blank device, without partitions or device-mapper users")
    if disk.get("ro"):
        raise ProvisionError("Target is read-only")
    if disk.get("mountpoints") and any(disk["mountpoints"]):
        raise ProvisionError("Target is already mounted")
    # Check every mount, including the squashfs under the provisioner's overlay.
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        if line.split()[2] == identity:
            raise ProvisionError("Target backs a mounted filesystem")
    sysblock = Path("/sys/dev/block") / identity
    holders = sysblock / "holders"
    if holders.exists() and any(holders.iterdir()):
        raise ProvisionError("Target is in use by another block device")
    for line in Path("/proc/swaps").read_text().splitlines()[1:]:
        swap_path = Path(line.split()[0])
        if swap_path.exists() and stat.S_ISBLK(swap_path.stat().st_mode) and block_identity(swap_path) == identity:
            raise ProvisionError("Target is active swap")
    serial = target_config.get("serial")
    if serial and str(disk.get("serial", "")).strip() != serial:
        raise ProvisionError("Target serial does not match configuration")
    if int(disk["size"]) < minimum_gib * 1024**3:
        raise ProvisionError(f"Target needs at least {minimum_gib} GiB for this profile")
    signatures = json.loads(run(["wipefs", "--json", device], capture=True).stdout).get("signatures", [])
    return signatures


def completed_install(device: Path, signatures: list[dict], digest: str, profile: str) -> bool:
    if {item.get("type") for item in signatures} != {"ext4"}:
        return False
    # noload prevents journal replay; checking a previous installation never writes to it.
    with mounted(device, TARGET_ROOT, options="ro,noload", fstype="ext4"):
        marker = TARGET_ROOT / MANIFEST
        if not marker.is_file() or marker.is_symlink() or marker.stat().st_size > 1024 * 1024:
            return False
        try:
            saved = json.loads(marker.read_text())
        except (ValueError, OSError):
            return False
        return saved.get("state") == "complete" and saved.get("schema_version") == 1 and saved.get("profile") == profile and saved.get("config_sha256") == digest


def install_mkosi(config: dict, target: Path, work: Path) -> dict:
    project = RUNTIME_ROOT / "project"
    if project.exists():
        shutil.rmtree(project)
    shutil.copytree(PROFILE_ROOT / config["profile"], project)
    output = work / "output"
    workspace = work / "workspace"
    package_cache = work / "packages"
    for directory in (output, workspace, package_cache, work / "tmp", work / "cache"):
        directory.mkdir(parents=True, exist_ok=True)
    env = os.environ | {"TMPDIR": str(work / "tmp"), "XDG_CACHE_HOME": str(work / "cache"),
                        "MKOSI_FORCE_USERNS_FALLBACK": "1"}
    args: list[str | Path] = [
        "mkosi", "--directory", project, "--format=directory", "--output=rootfs",
        "--output-directory", output, "--workspace-directory", workspace,
        "--package-cache-dir", package_cache, "--bootable=no",
        "--hostname", config["hostname"], "--timezone", config["timezone"],
    ]
    if "release" in config:
        args += ["--release", config["release"]]
    for package in config["packages"]:
        args += ["--package", package]
    run(args + ["build"], env=env)
    rootfs = output / "rootfs"
    if not rootfs.is_dir() or rootfs.is_symlink():
        raise ProvisionError("mkosi did not produce a rootfs directory")
    # Renames within the target filesystem preserve ownership, ACLs, capabilities
    # and hardlinks, without a second full desktop-sized copy.
    entries = list(rootfs.iterdir())
    if any((target / entry.name).exists() for entry in entries):
        raise ProvisionError("Unexpected collision between generated root and installer work files")
    for entry in entries:
        entry.rename(target / entry.name)
    # The directory inode itself is not moved. In particular, preserve its
    # SELinux root_t label on the physical filesystem root, as well as any ACLs.
    root_stat = rootfs.stat()
    os.chown(target, root_stat.st_uid, root_stat.st_gid)
    os.chmod(target, stat.S_IMODE(root_stat.st_mode))
    for attribute in os.listxattr(rootfs, follow_symlinks=False):
        os.setxattr(target, attribute, os.getxattr(rootfs, attribute, follow_symlinks=False),
                    follow_symlinks=False)
    return {"method": "direct", "root": "/", "init": "/sbin/init"}


def install_bazzite(config: dict, profile: dict, target: Path, work: Path) -> dict:
    source = config.get("bazzite_image", profile["source_image"])
    run(["/usr/lib/inneros/backends/bazzite.sh", target, work, source])
    boot = json.loads((work / "boot.json").read_text())
    if boot.get("method") != "ostree":
        raise ProvisionError("Bazzite backend did not supply native OSTree boot metadata")
    return boot


def relative_inside(root: Path, absolute: str) -> Path:
    if not absolute.startswith("/") or ".." in Path(absolute).parts:
        raise ProvisionError("Invalid installation-relative path")
    path = root / absolute.lstrip("/")
    # Deployment paths originate in the bootc backend, but still enforce confinement.
    if not path.resolve().is_relative_to(root.resolve()):
        raise ProvisionError("Installation path escapes target filesystem")
    return path


@contextmanager
def chroot_mounts(root: Path, target: Path, boot: dict):
    mounts: list[Path] = []
    try:
        if boot["method"] == "ostree":
            shared_var = relative_inside(target, boot["var"])
            (root / "var").mkdir(exist_ok=True)
            run(["mount", "--bind", shared_var, root / "var"])
            mounts.append(root / "var")
        (root / "dev").mkdir(exist_ok=True)
        run(["mount", "--rbind", "/dev", root / "dev"])
        mounts.append(root / "dev")
        run(["mount", "--make-rslave", root / "dev"])
        (root / "proc").mkdir(exist_ok=True)
        run(["mount", "-t", "proc", "proc", root / "proc"])
        mounts.append(root / "proc")
        yield
    finally:
        for path in reversed(mounts):
            run(["umount", "--recursive", path])


def chroot(root: Path, *args: str, input: str | None = None, capture: bool = False,
           check: bool = True) -> subprocess.CompletedProcess:
    return run(["chroot", root, *args], input=input, capture=capture, check=check)


def write_in_chroot(root: Path, path: str, content: str, mode: str = "0644") -> None:
    # The shell program is constant; path is an argv element, contents use stdin.
    chroot(root, "/bin/sh", "-c", 'umask 077; cat > "$1"; chmod "$2" "$1"',
           "inneros-write", path, mode, input=content)


def read_os_release(root: Path) -> dict[str, str]:
    source = root / "usr/lib/os-release"
    if not source.is_file():
        source = root / "etc/os-release"
    release = {}
    for line in source.read_text().splitlines():
        if not line.strip() or line.lstrip().startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        parsed = shlex.split(value)
        release[key] = parsed[0] if parsed else ""
    return release


def configure_root(config: dict, profile: dict, target: Path, boot: dict, uuid: str) -> dict:
    root = relative_inside(target, boot["root"])
    with chroot_mounts(root, target, boot):
        chroot(root, "/usr/bin/test", "-x", "/sbin/init")
        release = read_os_release(root)
        if release.get("ID") != profile["expected_os_id"]:
            raise ProvisionError(f"Unexpected installed OS ID: {release.get('ID')}")
        write_in_chroot(root, "/etc/hostname", config["hostname"] + "\n")
        hosts = (root / "etc/hosts").read_text() if (root / "etc/hosts").exists() else ""
        if "127.0.0.1" not in hosts:
            hosts += "\n127.0.0.1 localhost\n::1 localhost\n"
        hosts += f"\n127.0.1.1 {config['hostname']}\n"
        write_in_chroot(root, "/etc/hosts", hosts)
        chroot(root, "/usr/bin/test", "-f", "/usr/share/zoneinfo/" + config["timezone"])
        chroot(root, "/usr/bin/ln", "-snf", "/usr/share/zoneinfo/" + config["timezone"], "/etc/localtime")
        if boot["method"] == "direct":
            write_in_chroot(root, "/etc/fstab", f"# Root is mounted by the external InnerOS kernel.\nUUID={uuid} / ext4 defaults 0 1\n")
        write_in_chroot(root, "/etc/machine-id", "")
        chroot(root, "/usr/bin/rm", "-f", "/var/lib/systemd/random-seed")
        chroot(root, "/usr/sbin/usermod", "--lock", "root")
        user = config["user"]
        name = user["name"]
        if chroot(root, "/usr/bin/getent", "passwd", name, capture=True, check=False).returncode == 0:
            raise ProvisionError(f"Requested user already exists in the upstream image: {name}")
        args = ["/usr/sbin/useradd", "--create-home", "--user-group", "--shell", "/bin/bash"]
        if user["admin"]:
            args += ["--groups", profile["admin_group"]]
        chroot(root, *args, name)
        if user["password_hash"] not in {"!", "*"}:
            chroot(root, "/usr/sbin/chpasswd", "--encrypted", input=f"{name}:{user['password_hash']}\n")
        if user["admin"]:
            chroot(root, "/usr/bin/install", "-d", "-m", "0750", "/etc/sudoers.d")
            sudoers = f"/etc/sudoers.d/90-inneros-{name}"
            write_in_chroot(root, sudoers, f"{name} ALL=(ALL:ALL) ALL\n", "0440")
            chroot(root, "/usr/sbin/visudo", "--check", "--file", sudoers)
        if user["ssh_authorized_keys"]:
            account = chroot(root, "/usr/bin/getent", "passwd", name, capture=True).stdout.strip().split(":")
            home = account[5]
            ssh = f"{home}/.ssh"
            chroot(root, "/usr/bin/install", "-d", "-m", "0700", "-o", name, "-g", name, ssh)
            write_in_chroot(root, ssh + "/authorized_keys", "\n".join(user["ssh_authorized_keys"]) + "\n", "0600")
            chroot(root, "/usr/bin/chown", "-R", f"{name}:{name}", ssh)
            run(["systemctl", "--root", root, "enable", profile["ssh_service"]])
        if boot["method"] == "direct":
            # All four desktop profiles use NetworkManager. A bootstrap preset
            # can also enable networkd, whose wait-online unit then times out
            # because NetworkManager owns the interfaces (observed in VM CI).
            networkd_units = [unit for unit in (
                "systemd-networkd.service", "systemd-networkd.socket",
                "systemd-networkd-wait-online.service",
            ) if (root / "usr/lib/systemd/system" / unit).is_file()]
            if networkd_units:
                run(["systemctl", "--root", root, "disable", *networkd_units])
        run(["systemctl", "--root", root, "enable", "NetworkManager.service"])
        if boot["method"] == "ostree":
            # Native Bazzite already selects its login manager. Its desktop
            # image uses Plasma Login while other variants can use SDDM; keep
            # the installed alias and verify that it resolves to an enabled unit.
            run(["systemctl", "--root", root, "is-enabled", profile["display_manager"]])
        else:
            run(["systemctl", "--root", root, "enable", profile["display_manager"]])
        run(["systemctl", "--root", root, "set-default", "graphical.target"])
        # setfiles works with an explicit policy even when the installer's kernel
        # has SELinux disabled. restorecon would silently do nothing in that case.
        contexts = "/etc/selinux/targeted/contexts/files/file_contexts"
        if chroot(root, "/usr/bin/test", "-f", contexts, check=False).returncode == 0:
            policy_directory = root / "etc/selinux/targeted/policy"
            policies = [path.name for path in policy_directory.glob("policy.*")
                        if path.name.removeprefix("policy.").isdigit()]
            if not policies:
                raise ProvisionError("SELinux contexts exist but the target's binary policy is missing")
            policy_name = max(policies, key=lambda name: int(name.removeprefix("policy.")))
            binary_policy = "/etc/selinux/targeted/policy/" + policy_name
            paths = ["/etc", "/home"]
            if chroot(root, "/usr/bin/test", "-d", "/var/home", check=False).returncode == 0:
                paths.append("/var/home")
            chroot(root, "/usr/sbin/setfiles", "-F", "-m", "-c", binary_policy, contexts, *paths)
        return release


def finish(config: dict) -> None:
    log(f"INNEROS_PROVISION_SUCCESS {config['profile']}")
    if config["on_success"] == "poweroff":
        run(["systemctl", "--no-block", "poweroff"])
    else:
        log("Installation complete; on_success=stay leaves the provisioner running")


def provision() -> None:
    if os.geteuid() != 0:
        raise ProvisionError("Provisioning requires root")
    profiles = json.loads((PROFILE_ROOT / "profiles.json").read_text())["profiles"]
    config_device = find_config_device()
    with mounted(config_device, CONFIG_ROOT, options="ro,nosuid,nodev,noexec"):
        source = CONFIG_ROOT / "provision.json"
        if source.is_symlink() or not source.is_file():
            raise ConfigError("Config drive must contain a regular provision.json")
        with source.open("rb") as stream:
            config = load_config(stream.read(1024 * 1024 + 1))
        profile = profiles[config["profile"]]
        digest = config_digest(config)
        log(f"Profile {config['profile']}; config digest {digest}; no credentials are logged")
        device = wait_for_device(config["target"]["device"])
        signatures = inspect_target(device, config_device, config["target"], profile["minimum_disk_gib"])
        if signatures:
            if completed_install(device, signatures, digest, config["profile"]):
                log("Matching completed installation found; leaving it untouched")
                finish(config)
                return
            raise ProvisionError("Target has existing signatures/data or an incomplete install. Supply a fresh blank image; automatic wiping is intentionally unavailable")
        log(f"Formatting explicitly selected blank device {device}")
        mkfs: list[str | Path] = ["mkfs.ext4", "-F", "-L", "INNEROS_ROOT", "-m", "0"]
        if profile["backend"] == "bootc":
            mkfs += ["-O", "verity"]
        run(mkfs + [device])
        uuid = run(["blkid", "-s", "UUID", "-o", "value", device], capture=True).stdout.strip()
        with mounted(device, TARGET_ROOT, fstype="ext4", options="noatime"):
            work = TARGET_ROOT / WORK_NAME
            work.mkdir(mode=0o700)
            atomic_json(TARGET_ROOT / ".inneros-installing.json", {
                "schema_version": 1, "profile": config["profile"], "state": "installing",
                "config_sha256": digest, "started_at": datetime.now(timezone.utc).isoformat(),
            })
            if profile["backend"] == "mkosi":
                boot = install_mkosi(config, TARGET_ROOT, work)
            elif profile["backend"] == "bootc":
                boot = install_bazzite(config, profile, TARGET_ROOT, work)
            else:
                raise ProvisionError("Unknown profile backend")
            release = configure_root(config, profile, TARGET_ROOT, boot, uuid)
            shutil.rmtree(work)
            os.sync()
            atomic_json(TARGET_ROOT / MANIFEST, {
                "schema_version": 1, "state": "complete", "profile": config["profile"],
                "config_sha256": digest, "root_uuid": uuid, "boot": boot,
                "os_release": release, "hostname": config["hostname"],
                "completed_at": datetime.now(timezone.utc).isoformat(),
            })
            (TARGET_ROOT / ".inneros-installing.json").unlink()
            os.sync()
    finish(config)


def main() -> int:
    RUNTIME_ROOT.mkdir(parents=True, exist_ok=True)
    with (RUNTIME_ROOT / "provision.lock").open("w") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            provision()
            return 0
        except (ConfigError, ProvisionError, OSError, ValueError, KeyError, subprocess.CalledProcessError) as exc:
            log(f"INNEROS_PROVISION_FAILED: {exc}")
            # Do not pretend a partial image is bootable. The failure service
            # powers off under CI only; interactive use stays up for diagnosis.
            return 1


if __name__ == "__main__":
    raise SystemExit(main())
