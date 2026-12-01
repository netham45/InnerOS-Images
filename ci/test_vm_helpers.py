"""Unit tests for host/guest path isolation; executed in GitHub Actions."""

import importlib.util
from fnmatch import fnmatchcase
import json
from pathlib import Path
import tempfile
import unittest


spec = importlib.util.spec_from_file_location("run_vm", Path(__file__).with_name("run_vm.py"))
vm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(vm)


class RootedPathTests(unittest.TestCase):
    def test_absolute_symlinks_stay_inside_guest(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "sbin").symlink_to("/usr/sbin")
            (root / "usr/sbin").mkdir(parents=True)
            (root / "usr/sbin/init").symlink_to("../lib/systemd/systemd")
            self.assertEqual(vm.rooted(root, "/sbin/init"), root / "usr/lib/systemd/systemd")

    def test_escape_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "etc").symlink_to("../host")
            with self.assertRaises(ValueError):
                vm.rooted(root, "/etc/passwd")

    def test_symlink_loop_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "a").symlink_to("b")
            (root / "b").symlink_to("a")
            with self.assertRaises(ValueError):
                vm.rooted(root, "/a")

    def test_boot_options_keep_ostree_and_replace_only_transport(self):
        options = vm.normalized_boot_options(
            "root=UUID=example ro quiet console=tty0 ostree=/ostree/boot.1/default/checksum/0 "
            "rd.luks=0 systemd.unit=graphical.target")
        self.assertIn("ostree=/ostree/boot.1/default/checksum/0", options)
        self.assertIn("rd.luks=0", options)
        self.assertIn("root=/dev/vda", options)
        self.assertNotIn("root=UUID=", options)
        self.assertIn("systemd.unit=inneros-ci.target", options)

    def test_metadata_requires_absolute_paths(self):
        for path in ("../../host", "/boot/../etc/passwd", None, "boot/kernel"):
            with self.assertRaises(ValueError):
                vm.absolute_guest_path(path, "boot.kernel")


class InstallationManifestTests(unittest.TestCase):
    def setUp(self):
        self.config = {
            "schema_version": 1, "profile": "kubuntu",
            "target": {"device": "/dev/disk/by-id/virtio-INNEROS_TARGET", "allow_format": True},
            "hostname": "inneros-ci-kubuntu",
            "user": {"name": "inneros", "password_hash": "$6$test$" + "a" * 86},
        }
        self.manifest = {
            "schema_version": 1, "state": "complete", "profile": "kubuntu",
            "config_sha256": vm.config_digest(vm.validate_config(self.config)),
        }

    def test_complete_manifest_matches_normalized_configuration(self):
        # Defaults added by make-config.py and the guest do not change identity.
        vm.validate_installation_manifest(self.manifest, "kubuntu", self.config)
        vm.validate_installation_manifest(self.manifest, "kubuntu", vm.validate_config(self.config))

    def test_incomplete_wrong_profile_and_wrong_config_are_rejected(self):
        for field, value in (("state", "installing"), ("profile", "ubuntu"),
                             ("config_sha256", "0" * 64), ("schema_version", True)):
            with self.subTest(field=field):
                manifest = self.manifest | {field: value}
                with self.assertRaises(RuntimeError):
                    vm.validate_installation_manifest(manifest, "kubuntu", self.config)
        changed = self.config | {"hostname": "another-installation"}
        with self.assertRaises(RuntimeError):
            vm.validate_installation_manifest(self.manifest, "kubuntu", changed)


class NativeBootRetryTests(unittest.TestCase):
    def setUp(self):
        self.initial = {
            "method": "ostree", "root": "/ostree/deploy/inneros/deploy/initial.0",
            "kernel": "/boot/kernel", "initrd": "/boot/initrd",
            "options": "rw ostree=/ostree/boot.1/inneros/checksum/0",
            "bls_entry": "/boot/loader.1/entries/ostree-1.conf",
        }
        self.advanced = self.initial | {
            "root": "/ostree/deploy/inneros/deploy/initial.1",
            "options": self.initial["options"] + " bluetooth.disable_ertm=1",
        }

    def test_bls_filename_rotation_alone_does_not_allow_retry(self):
        renamed = self.initial | {"bls_entry": "/boot/loader.0/entries/ostree-2.conf"}
        self.assertEqual(vm.boot_identity(self.initial), vm.boot_identity(renamed))
        with self.assertRaisesRegex(RuntimeError, "without a result or a changed"):
            vm.require_boot_retry(self.initial, renamed, {vm.boot_identity(self.initial)}, 1, 3)

    def test_advanced_native_selection_obeys_attempt_limit(self):
        seen = {vm.boot_identity(self.initial)}
        vm.require_boot_retry(self.initial, self.advanced, seen, 1, 3)
        with self.assertRaisesRegex(RuntimeError, "exceeded 3 boot attempts"):
            vm.require_boot_retry(self.initial, self.advanced, seen, 3, 3)

    def test_cycle_and_missing_direct_result_are_fatal(self):
        seen = {vm.boot_identity(self.initial), vm.boot_identity(self.advanced)}
        with self.assertRaisesRegex(RuntimeError, "cycled"):
            vm.require_boot_retry(self.advanced, self.initial, seen, 2, 3)
        with self.assertRaisesRegex(RuntimeError, "fresh regular boot-test result"):
            vm.require_boot_retry({"method": "direct"}, {"method": "direct"}, set(), 1, 1)


class VMTransportTests(unittest.TestCase):
    def test_raw_disks_have_no_serials(self):
        disks = [(f"drive-{index}.raw", None, index < 2) for index in range(4)]
        command = vm.qemu_command("vmlinuz", "initrd", "root=/dev/vda", disks, "tcg", 4096, 2)
        devices = [value for value in command if value.startswith("virtio-blk-pci,")]
        self.assertEqual(devices, [f"virtio-blk-pci,drive=disk{index}" for index in range(4)])


class PackagePolicyTests(unittest.TestCase):
    def test_arch_inventory_reads_native_package_database(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            database = root / "var/lib/pacman/local"
            database.mkdir(parents=True)
            (database / "ALPM_DB_VERSION").write_text("9\n")
            for name, version, arch in (("base", "3-3", "any"), ("mesa", "1:26.3.1-3", "x86_64")):
                package = database / f"{name}-{version}"
                package.mkdir()
                (package / "desc").write_text(f"%NAME%\n{name}\n\n%VERSION%\n{version}\n\n"
                                              f"%ARCH%\n{arch}\n\n%VALIDATION%\npgp\nsha256\n\n")
            self.assertEqual(vm.package_inventory(root, "arch"), [
                {"name": "base", "version": "3-3", "architecture": "any"},
                {"name": "mesa", "version": "1:26.3.1-3", "architecture": "x86_64"},
            ])

    def test_arch_headers_are_not_an_external_kernel_payload(self):
        patterns = vm.excluded_package_patterns("arch")
        self.assertFalse(any(fnmatchcase("linux-api-headers", pattern) for pattern in patterns))
        for package in ("linux", "linux-lts", "linux-firmware-intel", "grub", "mkinitcpio"):
            with self.subTest(package=package):
                self.assertTrue(any(fnmatchcase(package, pattern) for pattern in patterns))

    def test_documented_hard_dependencies_are_not_filtered(self):
        required = {
            "ubuntu": ("grub2-common",),
            "fedora": ("kernel", "kernel-core", "kernel-modules", "kernel-modules-core", "dracut"),
        }
        for distribution, packages in required.items():
            patterns = vm.excluded_package_patterns(distribution)
            for package in packages:
                with self.subTest(distribution=distribution, package=package):
                    self.assertFalse(any(fnmatchcase(package, pattern) for pattern in patterns))


class PersistentBootEvidenceTests(unittest.TestCase):
    def test_missing_result_does_not_count_as_passed(self):
        with tempfile.TemporaryDirectory() as directory:
            deployment = Path(directory)
            probe = deployment / "etc/inneros-ci"
            probe.mkdir(parents=True)
            self.assertIsNone(vm.read_boot_result(deployment, "bazzite"))
            expected = {"status": "passed", "profile": "bazzite", "pid1": "systemd"}
            (probe / "boot-result.json").write_text(json.dumps(expected))
            self.assertEqual(vm.read_boot_result(deployment, "bazzite"), expected)

    def test_kubuntu_result_requires_networkmanager_ethernet_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            deployment = Path(directory)
            probe = deployment / "etc/inneros-ci"
            probe.mkdir(parents=True)
            path = probe / "boot-result.json"
            for profile in ("kubuntu", "kodi", "retroarch"):
                with self.subTest(profile=profile):
                    result = {"status": "passed", "profile": profile, "pid1": "systemd"}
                    path.write_text(json.dumps(result))
                    with self.assertRaisesRegex(RuntimeError, "NetworkManager-managed Ethernet"):
                        vm.read_boot_result(deployment, profile)
                    result["ethernet"] = "NetworkManager"
                    path.write_text(json.dumps(result))
                    self.assertEqual(vm.read_boot_result(deployment, profile), result)

    def test_failed_or_wrong_profile_result_is_never_overwritten(self):
        with tempfile.TemporaryDirectory() as directory:
            deployment = Path(directory)
            probe = deployment / "etc/inneros-ci"
            probe.mkdir(parents=True)
            path = probe / "boot-result.json"
            for value in ({"status": "failed", "profile": "bazzite"},
                          {"status": "passed", "profile": "fedora", "pid1": "systemd"}):
                original = json.dumps(value)
                path.write_text(original)
                with self.assertRaises(RuntimeError):
                    vm.read_boot_result(deployment, "bazzite")
                self.assertEqual(path.read_text(), original)

    def test_cleanup_removes_probe_from_all_native_deployment_copies(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory)
            roots = [target / "ostree/deploy/inneros/deploy" / ("a" * 64 + f".{serial}")
                     for serial in (0, 1)]
            for deployment in roots:
                for name in vm.PROBE_FILES:
                    path = deployment / name.lstrip("/")
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text("test-owned probe content\n")
            expected = vm.probe_files(roots[0])
            metadata = {"method": "ostree", "root": "/" + roots[1].relative_to(target).as_posix()}
            vm.remove_boot_probes(target, metadata, expected)
            for deployment in roots:
                for name in vm.PROBE_FILES:
                    self.assertFalse((deployment / name.lstrip("/")).exists())


if __name__ == "__main__":
    unittest.main()
