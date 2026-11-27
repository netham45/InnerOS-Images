# Upstream installation profiles

All profiles target x86-64. The package profiles build native installations from
the distribution's own signed repositories using mkosi. They use the upstream
desktop tasks or metapackages, including recommended packages; they do not
replace those desktops with a headless image for CI.

| Profile | Release | Desktop selection | Installer |
| --- | --- | --- | --- |
| `debian` | Debian 13 / `trixie` | `task-gnome-desktop` | mkosi / APT |
| `ubuntu` | Ubuntu 26.04 LTS / `resolute` | `ubuntu-desktop` | mkosi / APT |
| `kubuntu` | Kubuntu 26.04 LTS / `resolute` | `kubuntu-desktop` | mkosi / APT |
| `fedora` | Fedora 45 | `@workstation-product-environment` | mkosi / DNF5 |
| `bazzite` | Upstream `stable` image | Bazzite KDE | native bootc / OSTree |

`Bootable=no` means mkosi does not assemble an independently bootable disk or
install a bootloader. Desktop dependencies may still install upstream kernel
packages; the ordinary target boot test supplies its kernel externally, as
InnerOS does. Distro identity and package databases are retained so native
package managers remain usable.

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
