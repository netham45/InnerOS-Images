# InnerOS Images

One reusable, read-only installer for an external x86-64 Linux kernel. Boot
`provisioner.squashfs`, attach a static configuration drive and a blank target
drive, and the installer constructs the selected distribution on the target.
The conventional targets boot by mounting that filesystem and executing their
stock `/sbin/init`.

The project builds an **installer**, not five prebuilt PS5 distributions. Debian,
Ubuntu, Kubuntu, and Fedora are assembled with mkosi from upstream repositories.
Bazzite is installed from its official OCI image using its own bootc installer.
There are no PS5 kernels, drivers, or hardware-specific services added to the
installed distributions.

## Three drives

| Drive | Access | Contents |
| --- | --- | --- |
| Provisioner | Read-only | `provisioner.squashfs`: systemd, mkosi, APT/DNF, bootc installation tools |
| Configuration | Read-only | An ext4 image labeled `INNEROS_CONFIG`, with `provision.json` at its root |
| Target | Read/write | An explicitly selected, initially blank whole block device |

```mermaid
flowchart TD
    K["External x86-64 kernel"] --> P["Provisioner SquashFS"]
    C["Read-only config drive"] --> P
    P --> I["mkosi or native bootc install"]
    I --> T["Target ext4 filesystem"]
    T --> B["Restart Linux on installed system"]
```

The SquashFS contains a small `/sbin/init` bootstrap which creates a volatile
tmpfs overlay before starting systemd. The source image stays read-only. Large
package caches, build workspaces, and Bazzite container layers live on the target
during installation, not in that RAM overlay. mkosi's resulting root directory
is moved into place on the same filesystem, preserving ownership, hardlinks,
ACLs, and extended attributes without making a second full copy.

## Profiles

| Config `profile` | Upstream source | Desktop | Minimum target |
| --- | --- | --- | --- |
| `debian` | Debian 13 / `trixie` repositories | GNOME desktop task | 24 GiB |
| `ubuntu` | Ubuntu 26.04 LTS / `resolute` repositories | `ubuntu-desktop` | 32 GiB |
| `kubuntu` | Ubuntu 26.04 LTS / `resolute` repositories | `kubuntu-desktop` | 32 GiB |
| `fedora` | Fedora 45 repositories | Workstation / GNOME | 32 GiB |
| `bazzite` | `ghcr.io/ublue-os/bazzite:stable` | Upstream KDE image | 80 GiB |

Package profiles include their desktop task/metapackage/group and recommended
packages. They are native package installations, not byte-for-byte copies of a
vendor installer ISO. Snap/Flatpak applications normally provisioned by a
distro's first-run tools may still need downloading after boot. Upstream package
updates remain available through the installed native package manager.

**Bazzite has a different boot contract.** A native OSTree installation does
not put `/sbin/init` at the physical filesystem root. The backend preserves its
deployment layout and update origin. InnerOS needs OSTree root preparation in
early userspace to boot it; mount-physical-root-and-exec-init alone is insufficient.
The Bazzite CI job tests its installed upstream kernel/initramfs. See
[the Bazzite boot contract](docs/bazzite.md).

## Build and test in GitHub Actions

The [build workflow](.github/workflows/build.yml) runs on pushes to `main`, pull
requests, and manual **Actions → Build provisioner and test installations → Run
workflow** requests. It has four stages:

1. **Validate:** configuration and target-selection tests, Python compilation,
   shell syntax checks, and ShellCheck.
2. **Build:** build the Fedora-based provisioner, pack it into SquashFS, and
   generate a separate stock kernel/initramfs for the VM harness.
3. **Install and boot:** a matrix covering all five full desktop profiles.
   Each job starts QEMU with the real SquashFS, read-only config image, and a
   freshly created target. Package installation happens inside that VM. The
   job verifies the resulting filesystem and package database, then starts a
   second VM with only the installed target attached and checks that systemd
   reaches the test target and persists a success result. Native Bazzite can
   intentionally reboot after its first hardware setup; its test follows the
   current BLS entry and deployment for at most three target boots, within one
   shared fifteen-minute deadline. The other four profiles use one target boot.
4. **All selected installation tests passed:** a required aggregate result;
   it fails if validation, the build, or any selected VM test fails.

KVM is used when available, with a TCG fallback. Tests use 4 GiB of guest RAM,
two vCPUs, a 96 GiB sparse target, bounded timeouts, and five concurrent matrix
jobs. These jobs require internet access to the upstream repositories. The
workflow removes unused SDKs only on its disposable GitHub-hosted runners to
make room for desktop installations.

VM evidence includes `failed-units.log` from `systemctl --failed --no-pager`,
per-attempt serial logs, and persistent journals when the guest created them.
The boot check requires the systemd multi-user target and the documented
configuration checks; it does not assert that every optional distro service is
healthy. Service failures remain visible in this diagnostic and the serial log.
Installation success requires the on-disk completion manifest to match the
selected profile and normalized configuration digest, followed by a fresh
persisted result from the installed-system boot test. Console success messages
are diagnostic because kernel output can interleave with them; fatal console
messages and timeouts still fail the test.
Native retries require changed boot content and never revisit a previous
selection. Each selected deployment passes the same package and configuration
checks, and a failed probe result remains fatal. The test accepts success only
from the currently selected deployment after booting it; copied success files
cannot satisfy that requirement. Temporary test files are removed from every
deployment copy before an optional disk export.

The manual workflow lets you select one profile or all five, and optionally
upload installed disks. Default runs test **all five**. A single-profile run is
not evidence that the other profiles passed.

### Downloadable artifacts

`inneros-provisioner-<commit>` contains:

| File | Purpose |
| --- | --- |
| `provisioner.squashfs` | The reusable installer for InnerOS |
| `vmlinuz`, `initrd.img`, `kernel-version` | Stock external kernel/initramfs for CI and QEMU only |
| `SHA256SUMS` | Checksums for image and build metadata |
| `build-info.json` | Source revision, Fedora release, pinned mkosi revision |
| `provisioner-packages.txt` | Exact package versions included in that build |
| `build.log` | Image build log |

Every matrix job uploads `vm-evidence-<profile>-<commit>` with serial logs,
configuration, installed OS/package evidence, and JSON/JUnit reports, including
on failure. Optional `installed-<profile>-<commit>` artifacts contain the tested
target as QCOW2 after the test-only files are removed.

The provisioner artifact is uploaded before VM testing so failed runs remain
debuggable. Check the aggregate result before treating a build as validated.
See [CI details and the limits of its assertions](ci/README.md).

## Make a configuration drive

On a Linux machine with Python 3 and `e2fsprogs`, copy one of the
[examples](examples/) and edit it. For example:

```json
{
  "schema_version": 1,
  "profile": "kubuntu",
  "target": {
    "device": "/dev/disk/by-id/virtio-INNEROS_TARGET",
    "serial": "INNEROS_TARGET",
    "allow_format": true
  },
  "hostname": "inneros",
  "timezone": "Etc/UTC",
  "user": {
    "name": "inneros",
    "admin": true,
    "ssh_authorized_keys": []
  },
  "packages": [],
  "on_success": "poweroff"
}
```

Then create the image and blank target:

```bash
python3 scripts/make-config.py provision.json config.img
truncate -s 96G target.img
```

The config-image helper needs no root privileges or loop mounts and refuses to
overwrite an existing output. Attach `config.img` read-only. The serial and
`by-id` path in the examples match the QEMU harness; **set `target.device` to the
actual device exposed by your InnerOS kernel**. If that kernel does not expose
disk serials, omit `target.serial` and use its explicit block-device path.

The target is formatted as a whole-device ext4 filesystem, without a partition
table, ESP, or bootloader. After successful provisioning the VM/Linux instance
powers off. Have the launcher use `target.img` as the root on its next start.

The examples deliberately do not contain a reusable password. Set a password
hash or add your SSH public key before installation. To create a SHA-512 password
hash interactively, run `openssl passwd -6` and put its output in
`user.password_hash`. With no hash, password login for the new account is locked.
The root account is locked. SSH is enabled when authorized keys are supplied.
SSH keys alone allow login but do not satisfy sudo's password prompt; set
`user.password_hash` as well when the account needs administrator access.

### Configuration fields

| Field | Default / behavior |
| --- | --- |
| `schema_version` | Required; `1` |
| `profile` | Required; one of the five profiles above |
| `target.device` | Required; explicit whole block device under `/dev` |
| `target.allow_format` | Required; literal `true`; applies only to an empty target |
| `target.serial` | Optional; require this exact disk serial in addition to its path |
| `hostname` | `inneros` |
| `timezone` | `Etc/UTC` |
| `user.name` | `inneros` if the entire `user` object is omitted |
| `user.admin` | `true`; password-authenticated sudo, not passwordless sudo |
| `user.password_hash` | Locked by default; SHA-512 or yescrypt hash accepted |
| `user.ssh_authorized_keys` | Empty list |
| `packages` | Additional package names for the four mkosi profiles |
| `release` | Optional mkosi release override; the matrix tests the profile's default release |
| `bazzite_image` | Official Bazzite KDE tag or SHA-256 digest; only valid for Bazzite |
| `on_success` | `poweroff`; `stay` leaves the provisioner running for inspection |

The machine-readable format is [schema/provision.schema.json](schema/provision.schema.json).
The shared Python validator additionally checks disk paths, SSH keys, and
profile-specific restrictions. Unknown fields and duplicate JSON keys are
errors. Config images cannot inject shell scripts or arbitrary mkosi hooks.

The installer locates the configuration by filesystem label. Use
`inneros.config=/dev/<device>` on the kernel command line if a specific input
device should be used instead. Multiple matching config drives are an error.

## Target protection and completion

The installer does not guess which disk to erase. It refuses a read-only target,
a mounted/in-use device, the config device, a partitioned device, a mismatching
serial, an undersized target, or a device with existing filesystem/partition
signatures. No automatic wipe or force-reinstall option is provided.

An exact repeat using the same normalized configuration and a successfully
completed target is a no-op. An interrupted installation is not marked complete
and is not silently resumed or reformatted: preserve its logs and provide a
fresh blank image for another attempt.

Only after successful installation and configuration does the installer sync
the target and publish `/.inneros-install.json`. It includes `state: complete`,
the config hash, installed OS identity, root UUID, and the boot method. Password
hashes and SSH keys are not included in that marker or command logs. The marker
describes the initial installation; Bazzite boot selection after updates uses
the current OSTree boot entries.

## Kernel and hardware requirements

The provisioner is ordinary x86-64 Linux userspace. Its kernel needs Linux
namespaces and the mount APIs required by current mkosi (`mount_setattr`, Linux
5.12 or newer), cgroups, networking, devtmpfs, tmpfs, overlayfs, ext4, and SquashFS
with xz decompression. Native Bazzite also requires the features used by its
OSTree/composefs deployment, including fs-verity where applicable. Support for
these facilities matters independently of the kernel's version string.
Required drivers must be built into the cooperative kernel, preloaded, or
provided by a matching module tree/initramfs. The SquashFS does not contain
kernel modules; its init bootstrap needs tmpfs and overlayfs immediately.

The installer uses DHCP on Ethernet interfaces named `en*` or `eth*`; adjust
`build/rootfs/etc/systemd/network/20-inneros.network` if the cooperative kernel
uses another interface name. The kernel must supply working block and network
drivers. The target distributions retain their stock services and may install
stock kernel packages as dependencies of a desktop task; those kernels are not
selected by the conventional InnerOS boot path.

QEMU tests exercise the installer, package installation, filesystem metadata,
and userspace startup. They do not test the PS5 cooperative kernel, GameOS
coexistence, GPU acceleration, sound, or an interactive desktop session.

## Repository layout

| Path | Responsibility |
| --- | --- |
| `build/` | Fedora provisioner recipe, pinned tool version, read-only init bootstrap |
| `provisioner/runtime/` | JSON validation, target checks, installation and user configuration |
| `provisioner/backends/` | Native Bazzite bootc installation |
| `profiles/` | Distro package manifests and expected installed state |
| `examples/`, `schema/` | Config-drive examples and JSON schema |
| `scripts/` | SquashFS build, test kernel/initramfs build, config-image creator |
| `ci/`, `tests/` | QEMU lifecycle, evidence collection, and fast validation tests |
| `.github/workflows/build.yml` | Build and VM-test pipeline |

mkosi is pinned by full source commit in `build/versions.env`. Fedora packages,
distro repositories, and Bazzite's default `stable` tag receive upstream
updates, so the overall build is not bit-for-bit reproducible. The artifact
records tool/package versions; use a Bazzite digest and package repository
snapshots when you need stronger reproducibility.

## Upstream documentation

- [mkosi v27.1 manual](https://github.com/systemd/mkosi/blob/v27.1/mkosi/resources/man/mkosi.1.md)
- [mkosi releases](https://github.com/systemd/mkosi/releases)
- [bootc installation to a mounted filesystem](https://bootc.dev/bootc/man/bootc-install-to-filesystem.8.html)
- [Bazzite source](https://github.com/ublue-os/bazzite)
