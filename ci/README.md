# What the GitHub workflow proves

The workflow builds one `provisioner.squashfs`, then downloads that exact artifact
into each distro test job. The installation runs **inside QEMU**. It is not a
host-side mkosi build passed off as an installer test.

The manual `workflow_dispatch` can test all eight profiles and the core-like
Kubuntu run, or select one job. None uses `continue-on-error`.

## Test sequence

1. Verify the downloaded image and boot-file checksums.
2. Create a read-only ext4 configuration image labelled `INNEROS_CONFIG`, using
   `scripts/make-config.py`, and a new 96 GiB sparse, entirely blank target image.
3. Boot the SquashFS as `/dev/vda` with the config as `/dev/vdb` and the target as
   `/dev/vdc`. The guest selects the target by its `INNEROS_TARGET` virtio serial;
   the config never relies on a guessed `/dev/vd*` target name in these jobs.
   The core-like job instead uses raw devices, adds `/dev/vdd` for the result,
   omits all disk serials, and explicitly selects `/dev/vdc`.
4. Require a successful guest exit and a complete `/.inneros-install.json` on
   the target, matching the exact profile and normalized configuration digest.
   Confirm the config image's bytes are unchanged and compare the raw result
   with the manifest in the core-like job. For direct roots, the provisioner
   also compares `/etc/fstab` byte-for-byte with stock mkosi output before
   publishing the manifest.
5. Inspect the actual installed root: `/sbin/init`, `/etc/os-release`, each
   profile's required native packages, executables and any required shared libraries,
   hostname and login hash.
   Record the full versioned package inventory and Venus ICD files; assert
   direct-root boot-payload exclusions and inventory the Ubuntu snap seed.
6. Inject a temporary test service into the installed root's `/etc`. Boot the
   target as the VM's only disk. The verification service starts **after
   `multi-user.target`** and checks PID 1, distro identity, the desktop binary,
   the configured hostname and user, and persistence of a file from the first
   boot. The Kubuntu profiles additionally require a connected Ethernet device
   owned by NetworkManager. The probe writes an on-disk result, prints a success
   message, and powers off.
   Native Bazzite may first update its own kernel arguments and intentionally
   reboot. Allow at most three target boots, following the current selected BLS
   entry and its resolved OSTree deployment each time. A retry requires changed
   boot content; an unchanged or previously attempted selection fails.
7. Require the fresh persisted success result from that installed-system boot.
   The probe directory must not already exist when the test installs its
   service. New native deployments must preserve that probe's original files,
   and each selected deployment must pass the OS, package and configuration
   checks. A failed result in any deployment remains fatal; a copied result
   cannot prove that a newly selected deployment booted. Remove the temporary
   service, journal configuration and test data from every deployment copy;
   check the ext4 filesystem after unmounting.

Success messages on the serial console are diagnostic only: kernel messages
can interleave with them and split a success token. The durable installation
manifest and fresh boot-test result determine success, together with the
filesystem, package, configuration and QEMU-exit checks. Fatal console messages
and timeouts still fail the test; the complete serial log is retained.

Debian, Ubuntu, all Kubuntu variants, Fedora and Arch use the same external kernel and generic
initramfs as the provisioner and each has one target-boot attempt. Native Bazzite
uses the upstream kernel/initramfs and OSTree arguments selected by its current
BLS entries. The original installation manifest remains unchanged as evidence
of what the provisioner installed. This validates Bazzite's native
deployment layout, **not** an unimplemented direct-root InnerOS boot path.

These are full desktop package profiles. The VM smoke test boots to the normal
systemd multi-user target; it does not assert a working graphical session, GPU
acceleration, audio, the PS5 cooperative kernel, or GameOS integration.
The installed-system probe also records `systemctl --failed --no-pager` in
`failed-units.log`. This is diagnostic evidence: the test does not require every
optional distribution service to be healthy, and it does not suppress their
failures.
The temporary journal configuration enables bounded persistent logs during the
test. Each boot attempt collects its journal and any available probe result and
failed-unit snapshot before checking for success, including when QEMU reports
a fatal boot failure or times out. These diagnostic files also expose failures
before the verification service could start.

## Resources and artifacts

Each guest defaults to 4 GiB RAM and two virtual CPUs so the test can run on the
smaller hosted runners used by private repositories. KVM is used when available;
otherwise the harness uses TCG. Emulation can take substantially longer and is
still subject to the test timeout. Installation has a two-hour deadline, the
installed-system boot sequence has one shared fifteen-minute deadline (including
any bounded native restarts), and each matrix job has a
150-minute deadline. Jobs run at most five profiles concurrently, on separate
hosted runners.

The target's 96 GiB is sparse capacity, not a 96 GiB initial allocation. The
workflow removes unused SDKs from its disposable GitHub-hosted runner, and the
harness requires at least 50 GiB of actual free space for Bazzite or 25 GiB for
the other profiles. Package repositories and GHCR must be reachable from the
guest through QEMU's NAT connection.

Artifacts include the SquashFS, external boot files, checksums, build provenance,
package inventory, configuration image, complete serial logs, JSON evidence and
JUnit results. Failure logs are uploaded even when a VM test fails. Installed
disks are uploaded only when the manual `upload_targets` option is enabled;
they can be many gigabytes. Optional disk exports have the CI-only service
removed. CI uses a one-time random password whose plaintext is not retained.

The final `All selected installation tests passed` job requires validation,
image construction and every selected VM job to succeed. A successful build
artifact alone does not imply a successful installation test.

The repository authoring task did not run local image builds or virtual
machines. Test results are supplied by the workflow runs.
