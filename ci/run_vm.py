#!/usr/bin/env python3
"""End-to-end image test, run by GitHub Actions on a disposable Linux runner.

No image builder runs on the host during the test. QEMU boots the real
provisioner with two read-only input disks and a newly-created target disk.
The host then verifies the result and performs a separate installed-OS boot.
"""

import argparse
from configparser import ConfigParser
import contextlib
import fcntl
from fnmatch import fnmatchcase
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import time
import traceback
import xml.etree.ElementTree as ET

from native_boot import select_native_boot


REPOSITORY = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPOSITORY / "provisioner/runtime"))
from config import config_digest, validate_config  # noqa: E402
from profile_checks import ubuntu_snap_seed, venus_files  # noqa: E402
from raw_devices import CONFIG_MAGIC, DEVICE_BYTES, encode_frame, read_raw_result  # noqa: E402

EXPECTED_IDS = {
    "debian": {"debian"},
    "ubuntu": {"ubuntu"},
    "kubuntu": {"ubuntu"},
    "kodi": {"ubuntu"},
    "retroarch": {"ubuntu"},
    "fedora": {"fedora"},
    "arch": {"arch"},
    "bazzite": {"bazzite"},
}
DESKTOP_EXECUTABLES = {
    "debian": "/usr/bin/gnome-shell",
    "ubuntu": "/usr/bin/gnome-shell",
    "kubuntu": "/usr/bin/plasmashell",
    "kodi": "/usr/bin/plasmashell",
    "retroarch": "/usr/bin/plasmashell",
    "fedora": "/usr/bin/gnome-shell",
    "arch": "/usr/bin/gnome-shell",
    "bazzite": "/usr/bin/plasmashell",
}
KUBUNTU_PROFILES = {"kubuntu", "kodi", "retroarch"}
PROBE_FILES = (
    "/etc/inneros-ci/persistence-probe",
    "/etc/inneros-ci/verify-boot",
    "/etc/systemd/system/inneros-ci.service",
    "/etc/systemd/system/inneros-ci.target",
    "/etc/systemd/journald.conf.d/90-inneros-ci.conf",
)


def run(command, **kwargs):
    print("+", shlex.join(str(value) for value in command), flush=True)
    return subprocess.run([str(value) for value in command], check=True, **kwargs)


def rooted(root, name):
    """Resolve a guest path without following absolute symlinks onto the host."""
    root = Path(root).resolve()
    if "\x00" in str(name):
        raise ValueError("NUL in guest path")
    pending = list(PurePosixPath(str(name)).parts)
    components = []
    links = 0
    while pending:
        component = pending.pop(0)
        if component in ("/", ".", ""):
            continue
        if component == "..":
            if not components:
                raise ValueError(f"Path leaves the guest root: {name}")
            components.pop()
            continue
        candidate = root.joinpath(*components, component)
        if candidate.is_symlink():
            links += 1
            if links > 40:
                raise ValueError(f"Too many guest symlinks: {name}")
            destination = PurePosixPath(os.readlink(candidate))
            if destination.is_absolute():
                components.clear()
            pending = list(destination.parts) + pending
        else:
            components.append(component)
    return root.joinpath(*components)


def absolute_guest_path(value, field):
    if not isinstance(value, str) or not value.startswith("/"):
        raise ValueError(f"{field} must be an absolute guest path")
    if ".." in PurePosixPath(value).parts or "\x00" in value:
        raise ValueError(f"Unsafe {field} path")
    return value


def parse_os_release(path):
    values = {}
    for line in path.read_text().splitlines():
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        words = shlex.split(value, comments=False)
        values[key] = " ".join(words)
    return values


def normalized_boot_options(options):
    if not isinstance(options, str) or "\x00" in options or "\n" in options:
        raise ValueError("Boot options must be a single text line")
    # The VM exposes the completed target as its first and only disk. Preserve
    # ostree= and distro-specific options; replace only VM transport settings.
    ignored = ("root=", "console=", "systemd.unit=", "rd.break", "init=",
               "rd.shell=", "rd.emergency=", "rd.retry=", "rd.timeout=")
    words = [word for word in shlex.split(options)
             if word not in ("ro", "rw", "quiet", "splash", "rhgb")
             and not word.startswith(ignored)]
    words.extend(["root=/dev/vda", "rw", "console=ttyS0,115200n8",
                  "systemd.unit=inneros-ci.target", "inneros.ci=1",
                  "systemd.log_target=console", "panic=30", "rd.shell=0",
                  "rd.emergency=poweroff", "rd.retry=60", "rd.timeout=90"])
    return " ".join(words)


class Evidence:
    def __init__(self, output, profile, memory):
        self.output = output
        self.report = {"schema_version": 1, "profile": profile,
                       "status": "running", "memory_mib": memory, "stages": []}
        self.write()

    @contextlib.contextmanager
    def stage(self, name):
        start = time.monotonic()
        item = {"name": name, "status": "running", "seconds": 0}
        self.report["stages"].append(item)
        self.write()
        try:
            yield
        except BaseException as exc:
            item["status"] = "failed"
            item["error"] = str(exc)
            raise
        else:
            item["status"] = "passed"
        finally:
            item["seconds"] = round(time.monotonic() - start, 3)
            self.write()

    def write(self):
        (self.output / "report.json").write_text(json.dumps(self.report, indent=2) + "\n")
        suite = ET.Element("testsuite", name="inneros-" + self.report["profile"],
                           tests=str(len(self.report["stages"])),
                           failures=str(sum(stage["status"] == "failed"
                                            for stage in self.report["stages"])))
        for stage in self.report["stages"]:
            case = ET.SubElement(suite, "testcase", name=stage["name"],
                                 classname="inneros.vm", time=str(stage["seconds"]))
            if stage["status"] == "failed":
                ET.SubElement(case, "failure", message=stage.get("error", "failed"))
            elif stage["status"] == "running":
                ET.SubElement(case, "skipped", message="did not complete")
        ET.ElementTree(suite).write(self.output / "junit.xml", encoding="utf-8",
                                    xml_declaration=True)


@contextlib.contextmanager
def mounted(image, directory, readonly=False):
    directory.mkdir(parents=True, exist_ok=True)
    run(["mount", "-o", "loop,ro" if readonly else "loop,rw", image, directory])
    try:
        yield directory
    finally:
        run(["umount", directory])


def qemu_command(kernel, initrd, commandline, disks, accelerator, memory, cpus):
    command = ["qemu-system-x86_64", "-machine", f"q35,accel={accelerator}",
               "-cpu", "host" if accelerator == "kvm" else "max",
               "-m", str(memory), "-smp", str(cpus),
               "-display", "none", "-monitor", "none", "-serial", "stdio",
               "-no-reboot", "-nic", "none", "-device", "virtio-rng-pci",
               "-kernel", str(kernel), "-initrd", str(initrd), "-append", commandline,
               "-netdev", "user,id=network0", "-device", "virtio-net-pci,netdev=network0"]
    for index, (path, serial, readonly) in enumerate(disks):
        # Blockdev JSON safely represents file names, including commas.
        file_node, disk_node = f"file{index}", f"disk{index}"
        command.extend(["-blockdev", json.dumps({"driver": "file", "filename": str(path),
                         "node-name": file_node, "read-only": readonly}),
                        "-blockdev", json.dumps({"driver": "raw", "file": file_node,
                         "node-name": disk_node, "read-only": readonly}),
                        "-device", f"virtio-blk-pci,drive={disk_node}" +
                        (f",serial={serial}" if serial else "")])
    return command


def select_accelerator():
    # A visible /dev/kvm does not prove that this runner permits VM creation.
    # Probe the KVM API before choosing a CPU model that requires acceleration.
    try:
        descriptor = os.open("/dev/kvm", os.O_RDWR | os.O_CLOEXEC)
    except OSError:
        return "tcg"
    try:
        if fcntl.ioctl(descriptor, 0xAE00, 0) != 12:  # KVM_GET_API_VERSION
            return "tcg"
        vm_descriptor = fcntl.ioctl(descriptor, 0xAE01, 0)  # KVM_CREATE_VM
        os.close(vm_descriptor)
        return "kvm"
    except OSError:
        return "tcg"
    finally:
        os.close(descriptor)


def boot(command, logfile, timeout):
    print("Launching QEMU; serial output:", logfile, flush=True)
    print(shlex.join(command), flush=True)
    with logfile.open("wb") as log:
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL,
                                   stdout=log, stderr=subprocess.STDOUT)
        deadline = time.monotonic() + timeout
        fatal_markers = (b"INNEROS_BOOT_FAILED", b"INNEROS_PROVISION_FAILED",
                         b"INNEROS_CI_BOOT_FAILURE", b"Kernel panic - not syncing",
                         b"Failed to mount API filesystems. Freezing execution.")

        def stop():
            process.terminate()
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()

        try:
            with logfile.open("rb") as progress:
                seen = b""
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        stop()
                        raise RuntimeError(f"QEMU exceeded {timeout}s; see {logfile.name}")
                    try:
                        result = process.wait(timeout=min(10, remaining))
                    except subprocess.TimeoutExpired:
                        result = None
                    new_output = progress.read()
                    if new_output:
                        # Keep the Actions log live as package transactions run.
                        print(new_output.decode("utf-8", errors="replace"), end="", flush=True)
                        seen = (seen + new_output)[-65536:]
                    if any(marker in seen for marker in fatal_markers):
                        if result is None:
                            stop()
                        raise RuntimeError(f"Guest reported a fatal failure; see {logfile.name}")
                    if result is not None:
                        break
        finally:
            if process.poll() is None:
                stop()
            # A short log tail is useful in the Actions UI; full output is an artifact.
            log.flush()
            with logfile.open("rb") as tail:
                tail.seek(max(0, logfile.stat().st_size - 24000))
                print(tail.read().decode("utf-8", errors="replace"), flush=True)
    if result != 0:
        raise RuntimeError(f"QEMU exited with status {result}; see {logfile.name}")


def install_boot_probe(deployment, profile, os_id, hostname):
    etc = rooted(deployment, "/etc")
    directory = etc / "inneros-ci"
    if directory.exists():
        raise RuntimeError("The production image unexpectedly contains /etc/inneros-ci")
    directory.mkdir(mode=0o755)
    (directory / "persistence-probe").write_text("inneros-persistence-" + profile + "\n")
    script = directory / "verify-boot"
    # Values are chosen by CI, never interpreted from an untrusted image.
    script.write_text("""#!/bin/sh
set -eu
result=/etc/inneros-ci/boot-result.json
failed_units=/etc/inneros-ci/failed-units.txt
if test -e "$result" || test -L "$result"; then
    echo 'INNEROS_CI_BOOT_FAILURE PROFILE: existing result must not be overwritten'
    systemctl --no-block poweroff || true
    exit 1
fi
fail() {
    systemctl --failed --no-pager > "$failed_units" 2>&1 || true
    printf '{"status":"failed","profile":"%s"}\\n' PROFILE > "$result"
    echo 'INNEROS_CI_BOOT_FAILURE PROFILE'
    sync
    systemctl --no-block poweroff || true
    exit 1
}
trap fail EXIT
test "$(cat /proc/1/comm)" = systemd
systemctl is-active --quiet multi-user.target
test -x /sbin/init
test -x DESKTOP
. /etc/os-release
test "$ID" = OS_ID
test "$(cat /proc/sys/kernel/hostname)" = HOSTNAME
id inneros >/dev/null
test "$(cat /etc/inneros-ci/persistence-probe)" = inneros-persistence-PROFILE
network_json=
if test CHECK_ETHERNET = yes; then
    systemctl is-active --quiet NetworkManager.service
    nm-online --quiet --timeout=45
    LC_ALL=C nmcli -t -f DEVICE,TYPE,STATE device status |
        awk -F: '$2 == "ethernet" && $3 == "connected" { found=1 } END { exit !found }'
    network_json=',"ethernet":"NetworkManager"'
fi
systemctl --failed --no-pager > "$failed_units" 2>&1
printf '{"status":"passed","profile":"%s","pid1":"systemd"%s}\\n' PROFILE "$network_json" > "$result"
sync
echo 'INNEROS_CI_BOOT_SUCCESS PROFILE'
trap - EXIT
systemctl --no-block poweroff
""".replace("PROFILE", profile).replace("DESKTOP", shlex.quote(DESKTOP_EXECUTABLES[profile]))
        .replace("CHECK_ETHERNET", "yes" if profile in KUBUNTU_PROFILES else "no")
        .replace("OS_ID", shlex.quote(os_id)).replace("HOSTNAME", shlex.quote(hostname)))
    script.chmod(0o755)
    units = etc / "systemd/system"
    units.mkdir(parents=True, exist_ok=True)
    service = units / "inneros-ci.service"
    service.write_text("""[Unit]
Description=InnerOS installed-system CI verification
Requires=multi-user.target
After=multi-user.target
ConditionKernelCommandLine=inneros.ci=1

[Service]
Type=oneshot
ExecStart=/bin/bash /etc/inneros-ci/verify-boot
StandardOutput=journal+console
StandardError=journal+console
TimeoutStartSec=180
""")
    target = units / "inneros-ci.target"
    target.write_text("""[Unit]
Description=InnerOS CI boot target
Requires=multi-user.target inneros-ci.service
After=multi-user.target inneros-ci.service
AllowIsolate=yes
""")
    journal = etc / "systemd/journald.conf.d/90-inneros-ci.conf"
    journal.parent.mkdir(parents=True, exist_ok=True)
    with journal.open("x") as stream:
        stream.write("[Journal]\nStorage=persistent\nSystemMaxUse=64M\nRuntimeMaxUse=16M\n")
    if profile in ("fedora", "bazzite"):
        contexts = rooted(deployment, "/etc/selinux/targeted/contexts/files/file_contexts")
        if contexts.is_file():
            # Use the installed distribution's own policy. The test script is
            # read by bash, rather than executed as an incorrectly-labelled file.
            run(["setfiles", "-F", "-m", "-r", deployment, contexts,
                 directory, service, target, journal.parent])


def boot_identity(metadata):
    """BLS filenames can rotate without changing what would actually boot."""
    return (metadata.get("root"), metadata.get("kernel"), metadata.get("initrd"),
            tuple(shlex.split(metadata.get("options", ""))))


def require_boot_retry(previous, current, seen, attempt, limit):
    if previous["method"] != "ostree":
        raise RuntimeError("Installed system did not persist a fresh regular boot-test result")
    identity = boot_identity(current)
    if identity == boot_identity(previous):
        raise RuntimeError("Native boot stopped without a result or a changed BLS deployment/options")
    if identity in seen:
        raise RuntimeError("Native first-boot configuration cycled to an already attempted selection")
    if attempt >= limit:
        raise RuntimeError(f"Native first-boot configuration exceeded {limit} boot attempts")


def deployment_root(target_mount, metadata):
    return (rooted(target_mount, metadata["root"])
            if metadata["method"] == "ostree" else target_mount)


def deployment_copies(target_mount, metadata):
    if metadata["method"] != "ostree":
        return [target_mount]
    parent = deployment_root(target_mount, metadata).parent
    return [path for path in sorted(parent.iterdir())
            if re.fullmatch(r"[0-9a-f]{64}\.[0-9]+", path.name)
            and path.is_dir() and not path.is_symlink()]


def probe_files(deployment):
    """Capture original probe bytes; native /etc copies must retain them."""
    result = {}
    for name in PROBE_FILES:
        guest = PurePosixPath(name)
        path = rooted(deployment, str(guest.parent)) / guest.name
        if not path.is_file() or path.is_symlink():
            raise RuntimeError(f"Missing or unsafe copied CI probe file: {name}")
        result[name] = hashlib.sha256(path.read_bytes()).hexdigest()
    return result


def read_boot_result(deployment, profile):
    result = rooted(deployment, "/etc/inneros-ci") / "boot-result.json"
    if not result.exists() and not result.is_symlink():
        return None
    if not result.is_file() or result.is_symlink():
        raise RuntimeError("Installed system did not persist a regular boot-test result")
    value = json.loads(result.read_text())
    if (not isinstance(value, dict) or value.get("status") != "passed"
            or value.get("profile") != profile or value.get("pid1") != "systemd"):
        raise RuntimeError(f"Persisted boot-test result is not a success in {deployment.name}")
    if profile in KUBUNTU_PROFILES and value.get("ethernet") != "NetworkManager":
        raise RuntimeError("Kubuntu boot test did not report a NetworkManager-managed Ethernet link")
    return value


def collect_boot_diagnostics(target_mount, metadata, output, attempt):
    """Retain evidence even when the VM stopped before the test service ran."""
    diagnostics = output / f"installed-diagnostics-{attempt}.log"
    with diagnostics.open("w") as notes:
        try:
            for deployment in deployment_copies(target_mount, metadata):
                probe = rooted(deployment, "/etc/inneros-ci")
                suffix = deployment.name if metadata["method"] == "ostree" else "direct"
                for name, extension in (("failed-units.txt", "log"), ("boot-result.json", "json")):
                    source = probe / name
                    if source.is_file() and not source.is_symlink():
                        destination = output / f"installed-{attempt}-{suffix}-{name.rsplit('.', 1)[0]}.{extension}"
                        shutil.copyfile(source, destination)
                        notes.write(f"Collected {destination.name}\n")
            var = rooted(target_mount, metadata["var"]) if metadata["method"] == "ostree" else rooted(target_mount, "/var")
            journal = var / "log/journal"
            if journal.is_dir():
                with (output / f"installed-journal-{attempt}.log").open("w") as stream:
                    result = subprocess.run(
                        ["journalctl", "--directory=" + str(journal), "--no-pager",
                         "--all", "--output=short-iso-precise"],
                        stdout=stream, stderr=subprocess.STDOUT, timeout=30, check=False)
                notes.write(f"Offline journalctl exit status: {result.returncode}\n")
            else:
                notes.write("No persistent journal directory was created before this boot stopped.\n")
        except Exception as exc:
            # A diagnostic reader failure must not replace the actual VM error.
            notes.write(f"Diagnostic collection error: {exc}\n")
            print(f"Boot diagnostic collection: {exc}", flush=True)


def remove_boot_probes(target_mount, metadata, expected_probe):
    for deployment in deployment_copies(target_mount, metadata):
        directory = rooted(deployment, "/etc/inneros-ci")
        if not directory.exists():
            continue
        if probe_files(deployment) != expected_probe:
            raise RuntimeError("A deployment's copied CI probe changed before cleanup")
        shutil.rmtree(directory)
        for name in PROBE_FILES[2:]:
            guest = PurePosixPath(name)
            (rooted(deployment, str(guest.parent)) / guest.name).unlink()


def validate_installation_manifest(manifest, profile, config):
    if (not isinstance(manifest, dict) or type(manifest.get("schema_version")) is not int
            or manifest.get("schema_version") != 1 or manifest.get("state") != "complete"
            or manifest.get("profile") != profile):
        raise RuntimeError("Unexpected or incomplete installation manifest")
    normalized = validate_config(config)
    if (normalized["profile"] != profile
            or manifest.get("config_sha256") != config_digest(normalized)):
        raise RuntimeError("Installation manifest does not match the exact normalized configuration")


def package_inventory(deployment, distribution):
    if distribution == "arch":
        packages = []
        for desc in sorted(rooted(deployment, "/var/lib/pacman/local").glob("*/desc")):
            if desc.is_symlink() or desc.parent.is_symlink():
                raise RuntimeError(f"Unexpected symlink in installed pacman database: {desc}")
            fields = dict(section.split("\n", 1) for section in desc.read_text().strip().split("\n\n"))
            packages.append({"name": fields["%NAME%"], "version": fields["%VERSION%"],
                             "architecture": fields["%ARCH%"]})
        return packages

    if distribution in {"debian", "ubuntu"}:
        command = ["dpkg-query", "-W", "-f=${db:Status-Status}\\t${Package}\\t${Version}\\t${Architecture}\\n"]
    else:
        command = ["rpm", "-qa", "--qf", "%{NAME}\\t%{EPOCHNUM}:%{VERSION}-%{RELEASE}\\t%{ARCH}\\n"]
    result = run(["chroot", deployment, *command], capture_output=True, text=True)
    packages = []
    for line in sorted(result.stdout.splitlines()):
        columns = line.split("\t")
        if distribution in {"debian", "ubuntu"} and columns.pop(0) != "installed":
            continue
        name, version, architecture = columns
        packages.append({"name": name, "version": version, "architecture": architecture})
    return packages


def excluded_package_patterns(distribution):
    if distribution in {"debian", "ubuntu"}:
        path = REPOSITORY / "profiles/apt-sandbox/etc/apt/preferences.d/inneros-external-kernel"
        return next(line.split()[1:] for line in path.read_text().splitlines() if line.startswith("Package:"))
    if distribution == "arch":
        return ("linux", "linux-lts", "linux-zen", "linux-hardened", "linux-rt", "linux-rt-lts",
                "linux-firmware*", "amd-ucode", "intel-ucode", "grub", "mkinitcpio", "dracut")
    path = REPOSITORY / "profiles/fedora/mkosi.sandbox/etc/dnf/dnf.conf"
    settings = ConfigParser()
    settings.read(path)
    return settings["main"]["excludepkgs"].split(",")


def inspect_installation(target_mount, profile, config, artifacts, output,
                         *, inject=True, expected_manifest=None, attempt=None):
    profile_data = json.loads((REPOSITORY / "profiles/profiles.json").read_text())["profiles"][profile]
    marker = target_mount / ".inneros-install.json"
    if not marker.is_file() or marker.is_symlink():
        raise RuntimeError("Installation did not publish its completion manifest")
    manifest = json.loads(marker.read_text())
    validate_installation_manifest(manifest, profile, config)
    if expected_manifest is not None and manifest != expected_manifest:
        raise RuntimeError("The original installation manifest changed during the boot test")
    if inject:
        (output / "installation.json").write_text(json.dumps(manifest, indent=2) + "\n")
    metadata = manifest.get("boot", {})
    method = metadata.get("method")
    if method == "direct":
        if profile == "bazzite":
            raise RuntimeError("Bazzite was flattened instead of installed with native deployment semantics")
        deployment = target_mount
        kernel, initrd = artifacts / "vmlinuz", artifacts / "initrd.img"
        options = "rootfstype=ext4"
    elif method == "ostree":
        # Native first-boot setup can create a new deployment and change kargs.
        # The completion manifest retains the initial installation identity;
        # current BLS entries select the deployment that must actually be tested.
        metadata = select_native_boot(target_mount, rooted)
        root = absolute_guest_path(metadata.get("root"), "boot.root")
        deployment = rooted(target_mount, root)
        if not root.startswith("/ostree/deploy/") or not deployment.is_dir():
            raise RuntimeError("Invalid OSTree deployment root")
        kernel = output / "installed-vmlinuz"
        initrd = output / "installed-initrd.img"
        for field, destination in (("kernel", kernel), ("initrd", initrd)):
            source = rooted(target_mount, absolute_guest_path(metadata.get(field), "boot." + field))
            if not source.is_file():
                raise RuntimeError(f"Missing installed {field}")
            shutil.copyfile(source, destination)
        options = metadata.get("options", "")
        if not any(word.startswith("ostree=") for word in shlex.split(options)):
            raise RuntimeError("Native Bazzite boot metadata lacks an ostree= argument")
    else:
        raise RuntimeError(f"Unknown boot method: {method!r}")
    init = rooted(deployment, "/sbin/init")
    if not init.is_file() or not (init.stat().st_mode & 0o111):
        raise RuntimeError("Installed /sbin/init does not resolve to an executable")
    os_release = parse_os_release(rooted(deployment, "/etc/os-release"))
    if os_release.get("ID") not in EXPECTED_IDS[profile]:
        raise RuntimeError(f"Wrong installed OS for {profile}: {os_release}")
    if profile == "bazzite" and not any("bazzite" in str(value).lower() for value in os_release.values()):
        raise RuntimeError("OCI installation does not identify itself as Bazzite")
    if os_release.get("ID") != profile_data["expected_os_id"]:
        raise RuntimeError("Installed OS does not match the profile's expected_os_id")
    for executable in profile_data["expected_executables"]:
        path = rooted(deployment, executable)
        if not path.is_file() or not (path.stat().st_mode & 0o111):
            raise RuntimeError(f"Expected distro executable missing: {executable}")
    for filename in profile_data.get("expected_files", ()):
        if not rooted(deployment, filename).is_file():
            raise RuntimeError(f"Expected distro file missing: {filename}")
    distribution = profile_data["distribution"]
    packages = package_inventory(deployment, distribution)
    names = {package["name"] for package in packages}
    patterns = excluded_package_patterns(distribution)
    boot_packages = sorted(name for name in names if any(fnmatchcase(name, pattern) for pattern in patterns))
    package_evidence = {"packages": packages, "external_kernel_exclusions_found": boot_packages}
    suffix = "" if attempt is None else f"-boot-{attempt}"
    try:
        if method == "direct" and boot_packages:
            raise RuntimeError(f"Direct root unexpectedly contains excluded packages: {', '.join(boot_packages)}")
        missing = set(profile_data["expected_packages"]) - names
        if missing:
            raise RuntimeError(f"Required packages not installed: {', '.join(sorted(missing))}")
        package_evidence["venus"] = venus_files(deployment, distribution)
        if distribution == "ubuntu" and inject:
            package_evidence["snap_seed"] = ubuntu_snap_seed(deployment)
    finally:
        (output / ("packages" + suffix + ".json")).write_text(json.dumps(package_evidence, indent=2) + "\n")
    if rooted(deployment, "/etc/hostname").read_text().strip() != config["hostname"]:
        raise RuntimeError("Configured hostname was not installed")
    username = config["user"]["name"]
    passwd = rooted(deployment, "/etc/passwd").read_text().splitlines()
    if not any(line.startswith(username + ":") for line in passwd):
        raise RuntimeError("Configured user was not created")
    shadow = rooted(deployment, "/etc/shadow").read_text().splitlines()
    if not any(line.split(":", 2)[:2] == [username, config["user"]["password_hash"]] for line in shadow):
        raise RuntimeError("Configured user password hash was not installed")
    (output / ("os-release" + suffix + ".json")).write_text(json.dumps(os_release, indent=2) + "\n")
    if inject:
        install_boot_probe(deployment, profile, os_release["ID"], config["hostname"])
    return metadata, kernel, initrd, normalized_boot_options(options)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", choices=sorted([*EXPECTED_IDS, "core-like"]), required=True)
    parser.add_argument("--artifacts", type=Path, default=Path("dist"))
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--memory", type=int, default=4096)
    parser.add_argument("--cpus", type=int, default=2)
    parser.add_argument("--timeout", type=int, default=7200)
    parser.add_argument("--export-target", action="store_true")
    args = parser.parse_args()
    args.output = args.output.resolve()
    args.artifacts = args.artifacts.resolve()
    args.output.mkdir(parents=True, exist_ok=True)
    evidence = Evidence(args.output, args.profile, args.memory)
    core_like = args.profile == "core-like"
    profile = "kubuntu" if core_like else args.profile
    evidence.report["distro_profile"] = profile
    result_image = args.output / "result.raw" if core_like else None
    try:
        with evidence.stage("prepare installer drives"):
            if os.geteuid() != 0:
                raise RuntimeError("This test requires root for loop mounts on its disposable CI runner")
            if args.memory < 2048 or args.cpus < 1 or args.timeout < 1:
                raise ValueError("Invalid VM resource limits")
            for name in ("provisioner.squashfs", "vmlinuz", "initrd.img", "SHA256SUMS"):
                if not (args.artifacts / name).is_file():
                    raise RuntimeError("Missing build artifact: " + name)
            run(["sha256sum", "--check", "SHA256SUMS"], cwd=args.artifacts)
            minimum_free = (50 if profile == "bazzite" else 25) * 1024**3
            if shutil.disk_usage(args.output).free < minimum_free:
                raise RuntimeError(f"Need at least {minimum_free // 1024**3} GiB of real free disk space")
            accelerator = select_accelerator()
            evidence.report["accelerator"] = accelerator
            # No reusable test credential is stored or uploaded with CI evidence.
            password_hash = run(["openssl", "passwd", "-6", "-stdin"], capture_output=True, text=True,
                                input=secrets.token_urlsafe(32) + "\n").stdout.strip()
            config = {
                "schema_version": 1,
                "profile": profile,
                "target": {"device": "/dev/vdc" if core_like else "/dev/disk/by-id/virtio-INNEROS_TARGET",
                           "allow_format": True},
                "hostname": "inneros-ci-" + profile,
                "user": {"name": "inneros", "password_hash": password_hash, "ssh_authorized_keys": []},
                "packages": [],
                "on_success": "poweroff",
            }
            config_json, config_image = args.output / "provision.json", args.output / "config.img"
            config_json.write_text(json.dumps(config, indent=2) + "\n")
            if result_image is not None:
                frame = encode_frame(CONFIG_MAGIC, validate_config(config))
                config_image.write_bytes(frame + bytes(-len(frame) % 512))
                with result_image.open("xb") as image:
                    image.truncate(DEVICE_BYTES)
            else:
                run([sys.executable, REPOSITORY / "scripts/make-config.py", config_json, config_image])
            config_image.chmod(0o444)
            target = args.output / "target.raw"
            # Exclusive creation prevents a rerun from erasing an existing disk.
            with target.open("xb") as image:
                image.truncate(96 * 1024**3)
            initial_config_hash = hashlib.sha256(config_image.read_bytes()).hexdigest()
            evidence.report["config_image_sha256"] = initial_config_hash
        with evidence.stage("boot SquashFS and provision target in VM"):
            disks = [(args.artifacts / "provisioner.squashfs", "INNEROS_PROVISIONER", True),
                     (config_image, "INNEROS_CONFIG", True), (target, "INNEROS_TARGET", False)]
            cmdline = ("root=/dev/vda rootfstype=squashfs ro console=ttyS0,115200n8 "
                       "inneros.test=1 systemd.log_target=console panic=30 "
                       "rd.shell=0 rd.emergency=poweroff rd.retry=60 rd.timeout=90")
            if result_image is not None:
                disks = [(path, None, readonly) for path, _, readonly in disks]
                disks.append((result_image, None, False))
                cmdline += " inneros.config_raw=/dev/vdb inneros.result_raw=/dev/vdd"
            command = qemu_command(args.artifacts / "vmlinuz", args.artifacts / "initrd.img",
                                   cmdline, disks, accelerator, args.memory, args.cpus)
            boot(command, args.output / "provision-serial.log", args.timeout)
            serial = (args.output / "provision-serial.log").read_text(errors="replace")
            evidence.report["provision_console_success_seen"] = (
                f"INNEROS_PROVISION_SUCCESS {profile}" in serial)
            if not evidence.report["provision_console_success_seen"]:
                print("No intact provisioning success marker in serial output; "
                      "checking the durable completion manifest.", flush=True)
            if hashlib.sha256(config_image.read_bytes()).hexdigest() != initial_config_hash:
                raise RuntimeError("Read-only configuration image was changed")
        with evidence.stage("verify installed filesystem and inject isolated boot test"):
            with mounted(target, args.output / "mount") as target_mount:
                metadata, kernel, initrd, options = inspect_installation(
                    target_mount, profile, config, args.artifacts, args.output)
                expected_probe = probe_files(deployment_root(target_mount, metadata))
                manifest = json.loads((args.output / "installation.json").read_text())
                if result_image is not None:
                    with result_image.open("rb") as image:
                        result = read_raw_result(image)
                    (args.output / "provision-result.json").write_text(json.dumps(result, indent=2) + "\n")
                    if result != manifest:
                        raise RuntimeError("Raw provision result does not match the on-disk manifest")
            run(["e2fsck", "-f", "-n", target])
        # A native first boot may update its own kargs and deliberately reboot.
        # Bound the whole sequence, not each individual restart, to 15 minutes.
        boot_deadline = time.monotonic() + 900
        boot_limit = 3 if metadata["method"] == "ostree" else 1
        seen = set()
        evidence.report["boot_attempts"] = []
        for attempt in range(1, boot_limit + 1):
            stage_name = "boot installed distro to systemd multi-user target"
            if boot_limit > 1:
                stage_name = f"boot installed distro and inspect native transition (attempt {attempt})"
            with evidence.stage(stage_name):
                booted_metadata = metadata
                seen.add(boot_identity(booted_metadata))
                attempt_report = {"attempt": attempt, "selection": booted_metadata}
                evidence.report["boot_attempts"].append(attempt_report)
                (args.output / f"installed-selection-{attempt}.json").write_text(
                    json.dumps(booted_metadata, indent=2) + "\n")
                remaining = boot_deadline - time.monotonic()
                if remaining <= 0:
                    raise RuntimeError("Installed-system boot attempts exceeded the shared 900s deadline")
                command = qemu_command(kernel, initrd, options,
                                       [(target, None if core_like else "INNEROS_TARGET", False)],
                                       accelerator, args.memory, args.cpus)
                serial_path = args.output / ("installed-serial.log" if attempt == 1
                                             else f"installed-serial-{attempt}.log")
                try:
                    boot(command, serial_path, remaining)
                except Exception:
                    # QEMU has stopped before boot() returns or raises. Mount
                    # only now, retaining diagnostics before propagating failure.
                    try:
                        with mounted(target, args.output / "mount") as target_mount:
                            collect_boot_diagnostics(target_mount, booted_metadata, args.output, attempt)
                    except Exception as diagnostic_error:
                        (args.output / f"installed-diagnostics-{attempt}.log").write_text(
                            f"Could not mount the failed boot's target for diagnostics: {diagnostic_error}\n")
                    raise
                serial = serial_path.read_text(errors="replace")
                success_seen = f"INNEROS_CI_BOOT_SUCCESS {profile}" in serial
                attempt_report["console_success_seen"] = success_seen
                evidence.report["boot_console_success_seen"] = success_seen
                if not success_seen:
                    print("No intact boot success marker in serial output; "
                          "checking the fresh persisted boot-test result.", flush=True)
                with mounted(target, args.output / "mount") as target_mount:
                    collect_boot_diagnostics(target_mount, booted_metadata, args.output, attempt)
                    current, kernel, initrd, options = inspect_installation(
                        target_mount, profile, config, args.artifacts, args.output,
                        inject=False, expected_manifest=manifest, attempt=attempt)
                    # Any explicit failed result remains fatal, including one
                    # retained in a previous deployment's mutable /etc copy.
                    for deployment in deployment_copies(target_mount, current):
                        read_boot_result(deployment, profile)
                    deployment = deployment_root(target_mount, current)
                    if probe_files(deployment) != expected_probe:
                        raise RuntimeError("The selected native deployment did not preserve the original CI probe")
                    result = read_boot_result(deployment, profile)
                    if result is not None:
                        if boot_identity(current) != boot_identity(booted_metadata):
                            raise RuntimeError("A result was copied into a selected deployment that has not been booted")
                        (args.output / "boot-result.json").write_text(json.dumps(result, indent=2) + "\n")
                        shutil.copyfile(rooted(deployment, "/etc/inneros-ci/failed-units.txt"),
                                        args.output / "failed-units.log")
                        attempt_report["outcome"] = "passed"
                        metadata = current
                        break
                    require_boot_retry(booted_metadata, current, seen, attempt, boot_limit)
                    attempt_report["outcome"] = "native configuration advanced; restart required"
                    attempt_report["next_selection"] = current
                    metadata = current
                    print(f"Native first boot advanced to {current['root']}; "
                          "continuing with its current BLS kernel, initramfs and arguments.", flush=True)
        with evidence.stage("verify persistence and remove test-only files"):
            with mounted(target, args.output / "mount") as target_mount:
                if read_boot_result(deployment_root(target_mount, metadata), profile) is None:
                    raise RuntimeError("Fresh boot-test result disappeared before final cleanup")
                remove_boot_probes(target_mount, metadata, expected_probe)
            run(["e2fsck", "-f", "-n", target])
        if args.export_target:
            with evidence.stage("export installed disk"):
                run(["qemu-img", "convert", "-f", "raw", "-O", "qcow2", "-c",
                     target, args.output / "installed.qcow2"])
        evidence.report["status"] = "passed"
        evidence.write()
        print(f"PASS: {args.profile} installed and booted.")
        return 0
    except BaseException as exc:
        evidence.report["status"] = "failed"
        evidence.report["error"] = str(exc)
        evidence.write()
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
