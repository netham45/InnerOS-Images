# Bazzite and the external-kernel boot contract

The `bazzite` profile installs the official
`ghcr.io/ublue-os/bazzite:stable` KDE image. It pulls the AMD64 image by its
resolved OCI digest and runs the image's own `bootc install to-filesystem`
installer. The result retains Bazzite's native OSTree deployment, writable state,
and update origin. It is not an OCI extraction presented as an ordinary rootfs.

This profile is different from the four mkosi package profiles. An OSTree disk
has a physical filesystem root containing `ostree/` and `boot/`; the system's
`/sbin/init` is inside a selected deployment. A launcher that only mounts the
physical disk and executes `/sbin/init` cannot boot native Bazzite.

## Booting

The installation marker contains a `boot` object with:

| Field | Meaning |
| --- | --- |
| `method` | `ostree` |
| `root` | The initial deployment directory, relative to the physical root |
| `var` | Shared writable state for the deployment's stateroot |
| `kernel` | The upstream kernel installed under the physical root |
| `initrd` | Its upstream initramfs, including OSTree root preparation |
| `options` | The boot-loader specification options, including `ostree=` |
| `source_image` | Requested upstream tag or digest |
| `source_digest` | The exact image digest installed |

GitHub's Bazzite VM test boots the upstream kernel and initramfs referenced by
that metadata. This tests the native installed OS; it does not demonstrate that
the PS5 cooperative kernel can boot an OSTree deployment. No bootloader is
installed, and no firmware boot mode is needed for QEMU's direct kernel launch.

For InnerOS, the external kernel's early userspace must run
`ostree-prepare-root` against the mounted physical root with the selected
deployment's `ostree=` argument, then switch root and execute the deployment's
`/sbin/init`. Merely chrooting to the deployment directory misses the `/usr`,
`/var`, `/etc`, and `/sysroot` mount semantics. Native composefs deployments also
need their kernel features. The target is formatted with ext4's `verity`
feature so a native image which uses fs-verity can retain it.

After native updates, select the current boot-loader specification entry under
`boot/loader/entries/`; the installation marker records the initial deployment
and is not a replacement for OSTree's boot selection. Updating the userspace
does not update InnerOS's cooperative kernel.

Bazzite can also change that selection during its first boot. Its upstream
hardware-setup service adds required kernel arguments with `rpm-ostree kargs`
and requests a restart. An external launcher must reload the current boot entry
and its deployment/options after that restart, rather than repeatedly launching
the initial entry saved in the installation marker. The CI harness follows this
native first-boot transition with a bounded number of attempts and still
requires a persisted successful boot result.

## Observed bootloader-service limitation

The [verified five-profile workflow run](https://github.com/netham45/InnerOS-Images/actions/runs/46090744809)
installed Bazzite `45.20261125`, followed its native first-boot restart, reached
the systemd multi-user target, and passed the persisted-result and filesystem
checks. Its archived journal also records two failed upstream services in this
installation without a bootloader:

- `bootloader-update.service`: `bootupctl` expects `/boot/grub2`, which is absent.
- `greenboot-healthcheck.service`: its enabled required checks pass, but writing
  `boot_success` with `grub2-editenv` fails because `/boot/grub2` is absent.

The provisioner preserves these upstream services. The VM pass verifies the
installed userspace and native deployment transitions; it does not certify
bootloader updates or GRUB-dependent health bookkeeping and rollback. An
external launcher must manage its own boot selection. The evidence artifact
contains the exact failed-unit snapshot and per-attempt journals.

## Configuration and storage

Hostname and account configuration are applied to the deployed `/etc`, with the
stateroot's writable `/var` mounted in place for account home directories.
Arbitrary extra RPMs are not applied by the provisioning `packages` option for
this profile. Use Bazzite's supported application installation or image
customization mechanisms after installation.

The upstream image's `display-manager.service` selection is preserved and
checked with `systemctl --root ... is-enabled`. Current desktop Bazzite inherits
Plasma Login from Kinoite; Bazzite's separate Deck build switches to SDDM. The
provisioner enables NetworkManager and selects the graphical target without
replacing the upstream login manager.

The container cache and bootc temporary files live on the target while it is
being installed and are removed after success. An 80 GiB target is required by
the profile; sparse CI disks still need enough actual host space for the
container layers and deployment. This is a network installation, not an offline
Bazzite distribution.

The initial pull uses registry HTTPS and a resolved OCI digest; it does not
perform independent cosign signature verification. The installation requests
`--enforce-container-sigpolicy` for the native update origin, using the policy
included in Bazzite. To reproduce a selected image,
use an explicit `ghcr.io/ublue-os/bazzite@sha256:…` reference. Stock applications
installed later by Bazzite's own setup flows may require additional downloads.

## Upstream references

- [Bazzite container build](https://github.com/ublue-os/bazzite/blob/main/Containerfile)
- [Bazzite generic initramfs](https://github.com/ublue-os/bazzite/blob/main/build_files/build-initramfs.sh)
- [Fedora and Kinoite's switch to Plasma Login](https://fedoraproject.org/wiki/Changes/PlasmaLoginManager)
- [Desktop KDE configuration at the tested image revision](https://github.com/ublue-os/bazzite/blob/b42cdec64f91b8218ff710724099cce6245805e0/build_files/bazzite/desktop_env/configure-kde.sh)
- [Separate Deck login-manager configuration at that revision](https://github.com/ublue-os/bazzite/blob/b42cdec64f91b8218ff710724099cce6245805e0/build_files/bazzite-deck/01-configure-desktop.sh)
- [First-boot hardware and kernel-argument setup at that revision](https://github.com/ublue-os/bazzite/blob/b42cdec64f91b8218ff710724099cce6245805e0/system_files/desktop/shared/usr/libexec/bazzite-hardware-setup)
- [bootc installation to a mounted filesystem](https://bootc.dev/bootc/man/bootc-install-to-filesystem.8.html)
- [bootc bootloader selection](https://bootc.dev/bootc/bootc-bootloaders.7.html)
- [OSTree root preparation](https://ostreedev.github.io/ostree/man/ostree-prepare-root.html)
