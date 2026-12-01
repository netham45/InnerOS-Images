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
from threading import Event, Lock, Thread
import time

from config import MAX_CONFIG_BYTES, ConfigError, config_digest, device_path, load_config
from profile_checks import ubuntu_snap_seed, venus_files
from raw_devices import DEVICE_BYTES, read_raw_config, write_raw_result

PROFILE_ROOT = Path("/usr/share/inneros/profiles")
CONFIG_ROOT = Path("/mnt/config")
TARGET_ROOT = Path("/mnt/target")
RUNTIME_ROOT = Path("/run/inneros")
MANIFEST = ".inneros-install.json"
WORK_NAME = ".inneros-work"
HEARTBEAT_SECONDS = 15
OUTPUT_LOCK = Lock()


class ProvisionError(RuntimeError):
    pass


def write_line(message: str) -> None:
    # Serialize Python's tool relays and timer messages on the journal stream.
    with OUTPUT_LOCK:
        print(message, flush=True)


def log(message: str) -> None:
    write_line(f"inneros: {message}")


@contextmanager
def stage(number: int, message: str, *, target: Path | None = None):
    prefix = f"[InnerOS] {number}/6 {message}"
    write_line(prefix)
    done = Event()
    started = time.monotonic()

    def heartbeat() -> None:
        while not done.wait(HEARTBEAT_SECONDS):
            minutes, seconds = divmod(int(time.monotonic() - started), 60)
            usage = ""
            if target is not None:
                try:
                    info = os.statvfs(target)
                except OSError:
                    pass  # Elapsed time is still useful if disk usage is unavailable.
                else:
                    used = (info.f_blocks - info.f_bfree) * info.f_frsize
                    usage = f", {used / 1024**3:.2f} GiB used on target"
            write_line(f"{prefix}: {minutes}m{seconds:02d}s elapsed{usage}")

    timer = Thread(target=heartbeat, name="provision-progress")
    timer.start()
    try:
        yield
    finally:
        done.set()
        timer.join()


def run(args: list[str | Path], *, capture: bool = False, input: str | None = None,
        check: bool = True, env: dict | None = None) -> subprocess.CompletedProcess:
    argv = [str(arg) for arg in args]
    log("+ " + shlex.join(argv))
    return subprocess.run(argv, check=check, text=True, input=input,
                          stdout=subprocess.PIPE if capture else None,
                          env=env)


def run_progress(args: list[str | Path], *, env: dict | None = None) -> None:
    argv = [str(arg) for arg in args]
    log("+ " + shlex.join(argv))
    # mkosi uses stderr for package output. Send both streams through one pipe
    # so journal+console gets each line as it is emitted, including CR updates.
    # Keep probes and commands with sensitive output on run(), not this path.
    with subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          encoding="utf-8", errors="replace", env=env) as process:
        for line in process.stdout:
            write_line(line.rstrip("\n"))
        status = process.wait()
    if status:
        raise subprocess.CalledProcessError(status, argv)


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


def find_config_device(args: dict[str, str]) -> Path:
    if "inneros.config_raw" in args:
        return wait_for_device(device_path(args["inneros.config_raw"], "inneros.config_raw"))
    override = args.get("inneros.config")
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


def read_configuration(device: Path, *, raw: bool) -> dict:
    if raw:
        with device.open("rb") as stream:
            return read_raw_config(stream)
    with mounted(device, CONFIG_ROOT, options="ro,nosuid,nodev,noexec"):
        source = CONFIG_ROOT / "provision.json"
        if source.is_symlink() or not source.is_file():
            raise ConfigError("Config drive must contain a regular provision.json")
        with source.open("rb") as stream:
            return load_config(stream.read(MAX_CONFIG_BYTES + 1))


def inspect_writable_disk(device: Path, role: str) -> dict:
    identity = block_identity(device)
    tree = json.loads(run([
        "lsblk", "--json", "--bytes", "--paths", "--output", "NAME,TYPE,MAJ:MIN,RO,SIZE,SERIAL,MOUNTPOINTS", device,
    ], capture=True).stdout)["blockdevices"]
    if len(tree) != 1:
        raise ProvisionError(f"{role} did not resolve to exactly one block device")
    disk = tree[0]
    if disk.get("type") not in {"disk", "loop"} or disk.get("children"):
        raise ProvisionError(f"{role} must be a whole blank device, without partitions or device-mapper users")
    if disk.get("ro"):
        raise ProvisionError(f"{role} is read-only")
    if disk.get("mountpoints") and any(disk["mountpoints"]):
        raise ProvisionError(f"{role} is already mounted")
    # Check every mount, including the squashfs under the provisioner's overlay.
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        if line.split()[2] == identity:
            raise ProvisionError(f"{role} backs a mounted filesystem")
    sysblock = Path("/sys/dev/block") / identity
    holders = sysblock / "holders"
    if holders.exists() and any(holders.iterdir()):
        raise ProvisionError(f"{role} is in use by another block device")
    for line in Path("/proc/swaps").read_text().splitlines()[1:]:
        swap_path = Path(line.split()[0])
        if swap_path.exists() and stat.S_ISBLK(swap_path.stat().st_mode) and block_identity(swap_path) == identity:
            raise ProvisionError(f"{role} is active swap")
    return disk


def disk_signatures(device: Path) -> list[dict]:
    return json.loads(run(["wipefs", "--json", device], capture=True).stdout).get("signatures", [])


def inspect_target(device: Path, config_device: Path, target_config: dict, minimum_gib: int) -> list[dict]:
    """All checks precede mkfs; no fallback to a first/last enumerated disk."""
    if block_identity(device) == block_identity(config_device):
        raise ProvisionError("The config device cannot be the target")
    disk = inspect_writable_disk(device, "Target")
    serial = target_config.get("serial")
    if serial and str(disk.get("serial", "")).strip() != serial:
        raise ProvisionError("Target serial does not match configuration")
    if int(disk["size"]) < minimum_gib * 1024**3:
        raise ProvisionError(f"Target needs at least {minimum_gib} GiB for this profile")
    return disk_signatures(device)


def completed_install(device: Path, signatures: list[dict], digest: str, profile: str) -> dict | None:
    if {item.get("type") for item in signatures} != {"ext4"}:
        return None
    # noload prevents journal replay; checking a previous installation never writes to it.
    with mounted(device, TARGET_ROOT, options="ro,noload", fstype="ext4"):
        marker = TARGET_ROOT / MANIFEST
        if not marker.is_file() or marker.is_symlink() or marker.stat().st_size > 1024 * 1024:
            return None
        try:
            saved = json.loads(marker.read_text())
        except (ValueError, OSError):
            return None
        if (isinstance(saved, dict) and saved.get("state") == "complete"
                and saved.get("schema_version") == 1 and saved.get("profile") == profile
                and saved.get("config_sha256") == digest):
            return saved
        return None


def install_mkosi(config: dict, target: Path, work: Path) -> dict:
    # mkosi executes post-install hooks; an initramfs can mount /run noexec.
    # copytree's default copy2 preserves the hook's executable mode.
    project = work / "project"
    shutil.copytree(PROFILE_ROOT, project)
    output = work / "output"
    workspace = work / "workspace"
    package_cache = work / "packages"
    for directory in (output, workspace, package_cache, work / "tmp", work / "cache"):
        directory.mkdir(parents=True, exist_ok=True)
    env = os.environ | {"TMPDIR": str(work / "tmp"), "XDG_CACHE_HOME": str(work / "cache"),
                        "MKOSI_FORCE_USERNS_FALLBACK": "1"}
    args: list[str | Path] = [
        "mkosi", "--directory", project / config["profile"], "--format=directory", "--output=rootfs",
        "--output-directory", output, "--workspace-directory", workspace,
        "--package-cache-dir", package_cache, "--bootable=no",
        "--hostname", config["hostname"], "--timezone", config["timezone"],
    ]
    if "release" in config:
        args += ["--release", config["release"]]
    for package in config["packages"]:
        args += ["--package", package]
    run_progress(args + ["build"], env=env)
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
    run_progress(["/usr/lib/inneros/backends/bazzite.sh", target, work, source])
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


def configure_root(config: dict, profile: dict, target: Path, boot: dict) -> dict:
    root = relative_inside(target, boot["root"])
    with chroot_mounts(root, target, boot):
        chroot(root, "/usr/bin/test", "-x", "/sbin/init")
        release = read_os_release(root)
        if release.get("ID") != profile["expected_os_id"]:
            raise ProvisionError(f"Unexpected installed OS ID: {release.get('ID')}")
        if boot["method"] == "direct":
            venus_files(root, profile["distribution"])
            if profile["distribution"] == "ubuntu":
                ubuntu_snap_seed(root)
                chroot(root, "/usr/bin/install", "-d", "-m", "0755", "/etc/netplan")
                write_in_chroot(root, "/etc/netplan/01-network-manager-all.yaml",
                                "network:\n  version: 2\n  renderer: NetworkManager\n", "0600")
        write_in_chroot(root, "/etc/hostname", config["hostname"] + "\n")
        hosts = (root / "etc/hosts").read_text() if (root / "etc/hosts").exists() else ""
        if "127.0.0.1" not in hosts:
            hosts += "\n127.0.0.1 localhost\n::1 localhost\n"
        hosts += f"\n127.0.1.1 {config['hostname']}\n"
        write_in_chroot(root, "/etc/hosts", hosts)
        chroot(root, "/usr/bin/test", "-f", "/usr/share/zoneinfo/" + config["timezone"])
        chroot(root, "/usr/bin/ln", "-snf", "/usr/share/zoneinfo/" + config["timezone"], "/etc/localtime")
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
            # Direct-root desktop profiles use NetworkManager. A bootstrap preset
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


def stock_fstab(target: Path) -> bytes | None:
    path = target / "etc/fstab"
    return path.read_bytes() if path.exists() else None


def provision(config: dict, device: Path, config_device: Path, report: dict, *, verify_fstab: bool) -> dict:
    profiles = json.loads((PROFILE_ROOT / "profiles.json").read_text())["profiles"]
    profile = profiles[config["profile"]]
    digest = report["config_sha256"]
    log(f"Profile {config['profile']}; config digest {digest}; no credentials are logged")
    with stage(2, f"Checking target disk {device} for {config['profile']}"):
        signatures = inspect_target(device, config_device, config["target"], profile["minimum_disk_gib"])
        if signatures:
            manifest = completed_install(device, signatures, digest, config["profile"])
            if manifest is not None:
                log("Matching completed installation found; leaving it untouched")
                return manifest
            raise ProvisionError("Target has existing signatures/data or an incomplete install. Supply a fresh blank image; automatic wiping is intentionally unavailable")
    with stage(3, f"Formatting blank target disk {device}"):
        mkfs: list[str | Path] = ["mkfs.ext4", "-F", "-L", "INNEROS_ROOT", "-m", "0"]
        if profile["backend"] == "bootc":
            mkfs += ["-O", "verity"]
        # mkfs uses libc stdio, which otherwise buffers stdout when it is a pipe.
        run_progress(["stdbuf", "-oL", "-eL", *mkfs, device])
        uuid = run(["blkid", "-s", "UUID", "-o", "value", device], capture=True).stdout.strip()
    with mounted(device, TARGET_ROOT, fstype="ext4", options="noatime"):
        work = TARGET_ROOT / WORK_NAME
        work.mkdir(mode=0o700)
        atomic_json(TARGET_ROOT / ".inneros-installing.json", {
            "schema_version": 1, "profile": config["profile"], "state": "installing",
            "config_sha256": digest, "started_at": datetime.now(timezone.utc).isoformat(),
        })
        if profile["backend"] == "mkosi":
            with stage(4, "Downloading and installing packages with mkosi", target=TARGET_ROOT):
                boot = install_mkosi(config, TARGET_ROOT, work)
        elif profile["backend"] == "bootc":
            with stage(4, "Installing Bazzite from its upstream image", target=TARGET_ROOT):
                boot = install_bazzite(config, profile, TARGET_ROOT, work)
        else:
            raise ProvisionError("Unknown profile backend")
        report["boot"] = boot
        check_fstab = verify_fstab and boot["method"] == "direct"
        if check_fstab:
            fstab = stock_fstab(TARGET_ROOT)
        with stage(5, "Configuring the installed system and user account", target=TARGET_ROOT):
            release = configure_root(config, profile, TARGET_ROOT, boot)
            report["os_release"] = release
            if check_fstab and stock_fstab(TARGET_ROOT) != fstab:
                raise ProvisionError("/etc/fstab differs from the stock mkosi output")
        with stage(6, "Saving installation metadata and syncing the target disk", target=TARGET_ROOT):
            shutil.rmtree(work)
            os.sync()
            manifest = {
                "schema_version": 1, "state": "complete", "profile": config["profile"],
                "config_sha256": digest, "root_uuid": uuid, "boot": boot,
                "os_release": release, "hostname": config["hostname"],
                "completed_at": datetime.now(timezone.utc).isoformat(),
            }
            atomic_json(TARGET_ROOT / MANIFEST, manifest)
            (TARGET_ROOT / ".inneros-installing.json").unlink()
            os.sync()
    return manifest


def main() -> int:
    RUNTIME_ROOT.mkdir(parents=True, exist_ok=True)
    with (RUNTIME_ROOT / "provision.lock").open("w") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        args = command_line()
        raw_result = "inneros.result_raw" in args
        result_device = None
        report = {"schema_version": 1, "state": "failed", "profile": None,
                  "config_sha256": None, "os_release": None, "boot": None}
        try:
            if os.geteuid() != 0:
                raise ProvisionError("Provisioning requires root")
            with stage(1, "Reading installation configuration"):
                raw_config = "inneros.config_raw" in args
                if raw_config and "inneros.config" in args:
                    raise ConfigError("Use either inneros.config_raw or inneros.config, not both")
                if raw_result:
                    candidate = wait_for_device(device_path(args["inneros.result_raw"], "inneros.result_raw"))
                    disk = inspect_writable_disk(candidate, "Result device")
                    if int(disk["size"]) < DEVICE_BYTES or disk_signatures(candidate):
                        raise ProvisionError(f"Result device must be blank and at least {DEVICE_BYTES} bytes")
                    result_device = candidate
                config_device = find_config_device(args)
                if result_device is not None and block_identity(result_device) == block_identity(config_device):
                    result_device = None
                    raise ProvisionError("The config device cannot be the result device")
                config = read_configuration(config_device, raw=raw_config)
                report.update(profile=config["profile"], config_sha256=config_digest(config))
                device = wait_for_device(config["target"]["device"])
                if result_device is not None and block_identity(result_device) == block_identity(device):
                    result_device = None
                    raise ProvisionError("The result device cannot be the target")
            report = provision(config, device, config_device, report, verify_fstab=args.get("inneros.test") == "1")
        except (ProvisionError, OSError, ValueError, KeyError, subprocess.CalledProcessError) as exc:
            report["error"] = str(exc)[:4096]

        complete = report["state"] == "complete"
        if result_device is not None:
            try:
                write_raw_result(result_device, report)
            except (OSError, ValueError) as exc:
                log(f"INNEROS_PROVISION_FAILED: cannot publish raw result: {exc}")
                complete = False
        if complete:
            log(f"INNEROS_PROVISION_SUCCESS {report['profile']}")
            write_line(f"[InnerOS] Done: {report['profile']} installation complete")
        elif "error" in report:
            log(f"INNEROS_PROVISION_FAILED: {report['error']}")
        if raw_result or (complete and config["on_success"] == "poweroff"):
            run(["systemctl", "--no-block", "poweroff"])
        elif complete:
            log("Installation complete; on_success=stay leaves the provisioner running")
        return 0 if complete else 1


if __name__ == "__main__":
    raise SystemExit(main())
