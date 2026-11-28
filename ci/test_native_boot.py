"""Current native boot selection checks, executed only in GitHub Actions."""

from pathlib import Path
import tempfile
import unittest

from native_boot import select_native_boot
from run_vm import rooted


class NativeBootSelectionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.checksum = "a" * 64
        self.boot_checksum = "b" * 64
        self.entries = self.root / "boot/loader.1/entries"
        self.entries.mkdir(parents=True)
        (self.root / "boot/loader").symlink_to("loader.1")
        (self.root / "ostree/deploy/inneros/var").mkdir(parents=True)
        boot_files = self.root / "boot/ostree" / ("inneros-" + self.boot_checksum)
        boot_files.mkdir(parents=True)
        for name in ("vmlinuz", "initramfs.img"):
            (boot_files / name).write_bytes(b"upstream boot file")
        self.add_entry(1, 0)
        self.add_entry(2, 1, " bluetooth.disable_ertm=1")

    def add_entry(self, priority, serial, extra_options=""):
        deployment = "/ostree/deploy/inneros/deploy/" + self.checksum + f".{serial}"
        systemd = self.root / deployment.lstrip("/") / "usr/lib/systemd/systemd"
        systemd.parent.mkdir(parents=True, exist_ok=True)
        systemd.write_bytes(b"native init")
        boot_argument = f"/ostree/boot.1/inneros/{self.boot_checksum}/{serial}"
        link = self.root / boot_argument.lstrip("/")
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(deployment)
        path = self.entries / f"ostree-{priority}.conf"
        path.write_text(
            f"title Bazzite (ostree:{2 - priority})\n"
            f"version {priority}\n"
            f"linux /ostree/inneros-{self.boot_checksum}/vmlinuz\n"
            f"initrd /ostree/inneros-{self.boot_checksum}/initramfs.img\n"
            f"options root=UUID=example rw ostree={boot_argument}{extra_options}\n"
        )
        return path

    def select(self):
        return select_native_boot(self.root, rooted)

    def test_new_default_follows_deployment_serial_and_updated_options(self):
        boot = self.select()
        self.assertEqual(boot["root"], f"/ostree/deploy/inneros/deploy/{self.checksum}.1")
        self.assertEqual(boot["var"], "/ostree/deploy/inneros/var")
        self.assertEqual(boot["bls_entry"], "/boot/loader.1/entries/ostree-2.conf")
        self.assertIn("bluetooth.disable_ertm=1", boot["options"])
        self.assertEqual(boot["kernel"], f"/boot/ostree/inneros-{self.boot_checksum}/vmlinuz")

    def test_explicit_loader_default_overrides_numeric_order(self):
        (self.root / "boot/loader.1/loader.conf").write_text("default ostree-1\n")
        self.assertTrue(self.select()["root"].endswith(".0"))

    def test_loader_glob_uses_ostree_priority(self):
        (self.root / "boot/loader.1/loader.conf").write_text("default ostree-*.conf\n")
        self.assertTrue(self.select()["root"].endswith(".1"))

    def test_explicit_bootprefix_is_not_added_twice(self):
        path = self.entries / "ostree-2.conf"
        path.write_text(path.read_text().replace("linux /ostree/", "linux /boot/ostree/")
                        .replace("initrd /ostree/", "initrd /boot/ostree/"))
        self.assertEqual(self.select()["kernel"],
                         f"/boot/ostree/inneros-{self.boot_checksum}/vmlinuz")

    def test_ambiguous_priority_is_rejected(self):
        path = self.entries / "ostree-2.conf"
        path.write_text(path.read_text().replace("version 2", "version 1"))
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            self.select()

    def test_unknown_or_firmware_loader_defaults_are_rejected(self):
        for value in ("@saved", "unknown-entry"):
            with self.subTest(value=value):
                (self.root / "boot/loader.1/loader.conf").write_text(f"default {value}\n")
                with self.assertRaises(ValueError):
                    self.select()

    def test_non_ostree_priority_format_is_rejected(self):
        path = self.entries / "ostree-2.conf"
        path.write_text(path.read_text().replace("version 2", "version 45.20261125"))
        with self.assertRaisesRegex(ValueError, "Non-numeric"):
            self.select()

    def test_duplicate_ostree_argument_is_rejected(self):
        path = self.entries / "ostree-2.conf"
        path.write_text(path.read_text().replace(" rw ", " rw ostree=/another-root "))
        with self.assertRaisesRegex(ValueError, "exactly one ostree="):
            self.select()

    def test_missing_initrd_is_rejected(self):
        (self.root / f"boot/ostree/inneros-{self.boot_checksum}/initramfs.img").unlink()
        with self.assertRaisesRegex(ValueError, "does not exist"):
            self.select()

    def test_symlink_escape_is_rejected(self):
        path = self.root / f"ostree/boot.1/inneros/{self.boot_checksum}/1"
        path.unlink()
        path.symlink_to("../../../../../../host-root")
        with self.assertRaises(ValueError):
            self.select()


if __name__ == "__main__":
    unittest.main()
