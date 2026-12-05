# InnerOS Images

![InnerOS Banner](https://i.imgur.com/dEPe7Hf.png)

---

## About InnerOS

[InnerOS](https://netham45.org/inneros.html) runs unmodified x86-64 Linux distributions and applications on PlayStation 5 without replacing GameOS. A modified Linux Kernel Library (LKL) provides Linux syscalls, process semantics, and memory management while GameOS handles scheduling and hardware access. Linux code executes directly on the console's x86-64 processor.

The PS5 configuration runs as a foreground game session, with a Linux desktop, graphics, audio, input, storage, and networking provided through the InnerOS components. FreeBSD is also supported as a development host. InnerOS releases are free; [Patreon](https://www.patreon.com/InnerOS) is an optional way to support development.


---

## About This Repo

**InnerOS-Images** builds the Linux installer used to create distribution installations for InnerOS. It provides a reusable, read-only `provisioner.squashfs` rather than shipping a separate prebuilt disk image for every distribution.

The provisioner installs packages and configures a selected root filesystem using upstream distribution sources. Debian, Ubuntu, Kubuntu, Fedora, and Arch Linux use **mkosi**; Bazzite uses its upstream **bootc/OSTree** image. The installed systems use the InnerOS kernel and do not need a PS5-specific kernel or bootloader.

Available installer profiles:

| Profile | Source | Desktop |
| --- | --- | --- |
| `debian` | Debian 13 | GNOME |
| `ubuntu` | Ubuntu 26.04 LTS | Ubuntu Desktop |
| `kubuntu` | Ubuntu 26.04 LTS | KDE Plasma |
| `kodi` | Ubuntu 26.04 LTS | KDE Plasma + Kodi (HTPC) |
| `retroarch` | Ubuntu 26.04 LTS | KDE Plasma + RetroArch |
| `fedora` | Fedora 45 | Workstation / GNOME |
| `arch` | Arch Linux (pinned rolling snapshot) | GNOME |
| `bazzite` | Official Bazzite image | KDE |

---

## Technical Usage

### Build the provisioner

The [release workflow](.github/workflows/build.yml) produces the versioned `provisioner.squashfs` artifact. The [installation test workflow](.github/workflows/tests.yml) builds a fresh installer, installs the selected profiles in QEMU, and checks that the installed systems start successfully.

For a local release build on a Linux host with Docker BuildKit, `squashfs-tools`, Git, Python 3.11+, and a working `sudo` installation:

```sh
bash scripts/build-provisioner.sh dist --release-only
```

The provisioner and build metadata are written to `dist/`. Omit `--release-only` to include the stock kernel and initramfs used by the QEMU test harness.

The build verifies mkosi against `build/versions.env` before Docker runs. It
reuses `build-work/sources` and fetches from the `deps-cache` pre-release first;
upstream is used only if an asset is missing. When updating the pin, publish the
new archive and update the mirror's `SHA256SUMS` without removing older assets.

### Create an installation configuration

Start from a profile in [`examples/`](examples/) and set the installation target, account, and password hash. You can create a password hash with `openssl passwd -6` and put it in the `user.password_hash` field; don't put a plaintext password in the JSON.

```sh
python3 scripts/make-config.py provision.json config.img
truncate -s 96G target.img
```

Attach `provisioner.squashfs` read-only, `config.img` read-only, and the blank `target.img` read/write. The provisioner validates the target before formatting it. **The selected target must be an empty disk image or block device**; the installer will not overwrite existing partitions or filesystem signatures.

See [`schema/provision.schema.json`](schema/provision.schema.json) for the configuration format and [`docs/raw-devices.md`](docs/raw-devices.md) for the raw configuration/result-device protocol. The launcher uses these artifacts to automate installation and collects the result after the provisioning session ends.

The provisioner service is considered started as soon as the installer process is launched, so systemd does not display a running start-job timer over the installer’s progress. Reaching `multi-user.target` does not mean the installation is complete; use the provisioner’s completion message or the result device.

### Installed root filesystems

Most profiles boot from a direct ext4 root with their normal `/sbin/init`. Bazzite uses an OSTree deployment and needs its specific root selection and boot arguments; see [`docs/bazzite.md`](docs/bazzite.md). Disk-size requirements and package choices are documented in [`profiles/README.md`](profiles/README.md).

---

## Credits

Uses [systemd/mkosi](https://github.com/systemd/mkosi), [bootc](https://bootc.dev/), and the upstream Debian, Ubuntu, Fedora, Arch Linux, and Bazzite distributions. Their respective licenses and trademarks remain with the upstream projects.

