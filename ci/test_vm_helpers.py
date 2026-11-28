"""Unit tests for host/guest path isolation; executed in GitHub Actions."""

import importlib.util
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
            "hostname": "inneros-ci-kubuntu", "user": {"name": "inneros"},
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


if __name__ == "__main__":
    unittest.main()
