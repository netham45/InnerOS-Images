"""Exercise refusal paths with command/device mocks, never real disks."""

from contextlib import ExitStack
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "provisioner/runtime"))
import provision


class TargetSafetyTests(unittest.TestCase):
    def inspect(self, changes=None, mounts="", serial=None, config_is_target=False, signatures=None):
        disk = {"name": "/dev/vdc", "type": "disk", "maj:min": "252:32", "ro": False,
                "size": 96 * 1024**3, "serial": "INNEROS_TARGET", "mountpoints": [None]}
        disk.update(changes or {})
        commands = []

        def fake_run(args, **kwargs):
            commands.append(args)
            if args[0] == "lsblk":
                return subprocess.CompletedProcess(args, 0, json.dumps({"blockdevices": [disk]}))
            if args[0] == "wipefs":
                self.assertEqual(args[:2], ["wipefs", "--json"])
                return subprocess.CompletedProcess(args, 0, json.dumps({"signatures": signatures or []}))
            self.fail("Unexpected command in preflight: " + repr(args))

        def identity(path):
            return "252:32" if config_is_target or str(path) == "/dev/vdc" else "252:16"

        def read(path, *args, **kwargs):
            return mounts if str(path) == "/proc/self/mountinfo" else "Filename Type Size Used Priority\n"

        with ExitStack() as stack:
            stack.enter_context(patch.object(provision, "block_identity", side_effect=identity))
            stack.enter_context(patch.object(provision, "run", side_effect=fake_run))
            stack.enter_context(patch.object(Path, "read_text", autospec=True, side_effect=read))
            stack.enter_context(patch.object(Path, "exists", return_value=False))
            target = {"allow_format": True}
            if serial:
                target["serial"] = serial
            result = provision.inspect_target(Path("/dev/vdc"), Path("/dev/vdb"), target, 32)
        return result, commands

    def test_empty_selected_target_passes_read_only_checks(self):
        result, commands = self.inspect(serial="INNEROS_TARGET")
        self.assertEqual(result, [])
        self.assertEqual([command[0] for command in commands], ["lsblk", "wipefs"])

    def test_config_disk_cannot_be_formatted(self):
        with self.assertRaisesRegex(provision.ProvisionError, "config device"):
            self.inspect(config_is_target=True)

    def test_partitioned_readonly_mounted_and_undersized_targets_are_rejected(self):
        for changed in (
            {"type": "part"}, {"children": [{"name": "/dev/vdc1"}]},
            {"ro": True}, {"mountpoints": ["/somewhere"]}, {"size": 1024**3},
        ):
            with self.subTest(changes=changed), self.assertRaises(provision.ProvisionError):
                self.inspect(changed)

    def test_mount_under_installer_overlay_is_protected(self):
        with self.assertRaisesRegex(provision.ProvisionError, "mounted filesystem"):
            self.inspect(mounts="42 1 252:32 / /.inneros-lower ro - squashfs /dev/vdc ro\n")

    def test_serial_mismatch_is_rejected(self):
        with self.assertRaisesRegex(provision.ProvisionError, "serial"):
            self.inspect(serial="ANOTHER_DISK")

    def test_existing_signatures_are_returned_for_refusal_or_idempotency(self):
        signatures = [{"type": "ext4", "offset": "0x438"}]
        result, _ = self.inspect(signatures=signatures)
        self.assertEqual(result, signatures)

    def test_non_ext4_is_not_considered_a_completed_install(self):
        with patch.object(provision, "mounted") as mounted:
            self.assertIsNone(provision.completed_install(Path("/dev/vdc"), [{"type": "gpt"}], "digest", "debian"))
            mounted.assert_not_called()


if __name__ == "__main__":
    unittest.main()
