# Upstream installation profiles

All profiles target x86-64. The package profiles build native installations from
the distribution's own signed repositories using mkosi. They use the upstream
desktop tasks or metapackages, including recommended packages; they do not
replace those desktops with a headless image for CI.

| Profile | Release | Desktop selection | Installer |
| --- | --- | --- | --- |
| `kubuntu` | Ubuntu 26.04 LTS / `resolute` | `kubuntu-desktop` | mkosi / APT |
| `ubuntu` | Ubuntu 26.04 LTS / `resolute` | `ubuntu-desktop` | mkosi / APT |
| `debian` | Debian 13 / `trixie` | `task-gnome-desktop` | mkosi / APT |
| `fedora` | Fedora 45 | `@workstation-product-environment` | mkosi / DNF5 |
| `bazzite` | Upstream `stable` image | Bazzite KDE | native bootc / OSTree |

Direct roots use the external kernel. `Bootable=no` disables mkosi boot
assembly; the APT pins and Fedora DNF exclusions are build-sandbox-only.
They omit optional kernel images, loader packages, initramfs builders,
firmware and microcode without removing dependencies from an installed
root. Userspace packages such as `linux-libc-dev`, Fedora `kernel-headers`,
`kernel-tools` and `grub-common` are not kernel payloads. APT direct roots
exclude distro kernel images and platform-specific GRUB packages. Kubuntu
retains `grub2-common`, required by `kubuntu-desktop` via
`plymouth-theme-kubuntu-logo`. Fedora Workstation retains documented hard
dependencies: `virtualbox-guest-additions` requires a `kernel` provider;
the stock `kernel` package requires matching `kernel-core`, `kernel-modules`
and `kernel-modules-core`. `plymouth` requires `plymouth-scripts`, which
requires `dracut`; `kernel-core` also requires `dracut`. These packages are
inventoried but are not used to boot the InnerOS root. Bazzite is exempt from
these exclusions: native bootc and BLS use its upstream kernel and initramfs.
The distro package databases and normal upgrade configuration remain intact.

Ubuntu and Kubuntu select NetworkManager with Netplan and seed `snapd`, `core`,
`bare`, `core26`, `gnome-core26`, `mesa-2604`, `gtk-common-themes` and `firefox`
with the distro's `snap prepare-image --classic` and Snap Store assertions.
All profiles require a login password hash; no greeter autologin is added.

The direct-root templates explicitly install distro Mesa packages and verify
the Virtio Vulkan ICD and its library. Debian 13's stock Mesa 25.0 is below
the Venus 25.2 baseline: **no supported accelerated Vulkan** on that default
profile, even though it includes the ICD. CI records the exact Mesa package
version, ICD paths, boot-package presence, and Ubuntu snap revisions.

Minimum target capacities (32 GiB Debian, 40 GiB Ubuntu/Kubuntu/Fedora,
80 GiB Bazzite) include package downloads, build workspace and slack, not just
the installed desktop. Use 64 GiB or larger for direct roots if adding a large
package selection; sparse sizing does not replace real free host storage.

These are fresh installations assembled by this provisioner, not official
installer-media images. They include the requested hostname, account, and
network configuration. Desktop graphics and input still depend on the external
kernel's drivers. The test stage checks installed desktop packages and a real
systemd boot, not accelerated graphics on PS5 hardware.

Release identifiers are deliberately named, rather than tracking the next
release through aliases such as `stable` or `latest`. Package revisions within
the release repositories remain current. Bazzite's rolling `stable` tag is
recorded as a resolved image digest in installation metadata. See
[Bazzite's boot contract](../docs/bazzite.md) before using it with a launcher that
expects a conventional filesystem root.

## Release and tooling references

- [Debian releases](https://www.debian.org/releases/)
- [Ubuntu release list](https://ubuntu.com/project/docs/release-team/list-of-releases/)
- [Fedora Workstation downloads](https://fedoraproject.org/workstation/download/)
- [Kubuntu metapackage](https://packages.ubuntu.com/resolute/kubuntu-desktop)
- [Ubuntu desktop metapackage](https://packages.ubuntu.com/resolute/ubuntu-desktop)
- [mkosi v27.1 manual](https://github.com/systemd/mkosi/blob/v27.1/mkosi/resources/man/mkosi.1.md)
- [DNF5 install groups and environments](https://dnf5.readthedocs.io/en/latest/commands/install.8.html)
