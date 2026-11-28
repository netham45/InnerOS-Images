"""Exercise versioned frames and installer dispatch without real block devices."""

from contextlib import ExitStack
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "provisioner/runtime"))
import provision
from config import validate_config
from raw_devices import (CONFIG_MAGIC, DEVICE_BYTES, MAX_PAYLOAD, RESULT_MAGIC,
                         RawDeviceError, encode_frame, read_raw_config,
                         read_raw_result, write_raw_result)


CONFIG = {
    "schema_version": 1, "profile": "kubuntu",
    "target": {"allow_format": True, "device": "/dev/vdc"},
    "user": {"name": "inneros", "password_hash": "$6$test$" + "a" * 86},
    "on_success": "stay",
}


class RawFrameTests(unittest.TestCase):
    def test_good_config_uses_existing_validator_and_ignores_padding(self):
        data = encode_frame(CONFIG_MAGIC, CONFIG)
        self.assertEqual(read_raw_config(io.BytesIO(data + b"\0" * 32)), validate_config(CONFIG))
        with self.assertRaisesRegex(ValueError, "allow_format"):
            read_raw_config(io.BytesIO(encode_frame(CONFIG_MAGIC, CONFIG | {"target": {}})))

    def test_good_result_replaces_frame_without_truncating_and_is_fsynced(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "result.raw"
            path.write_bytes(bytes(DEVICE_BYTES))
            result = {"state": "failed", "error": "Révision incorrecte"}
            with patch("raw_devices.os.fsync", wraps=provision.os.fsync) as fsync:
                write_raw_result(path, result)
                fsync.assert_called_once()
            self.assertEqual(path.stat().st_size, DEVICE_BYTES)
            with path.open("rb") as stream:
                self.assertEqual(read_raw_result(stream), result)

    def test_bad_frames_are_rejected_for_both_devices(self):
        for magic, reader in ((CONFIG_MAGIC, read_raw_config), (RESULT_MAGIC, read_raw_result)):
            for suffix, reason in ((b" 1 3\n{}", "Truncated"),
                                   (f" 1 {MAX_PAYLOAD + 1}\n".encode(), "exceeds"),
                                   (b" 2 2\n{}", "magic or version"),
                                   (b" 1 02\n{}", "length header"),
                                   (b" 1 2\r\n{}", "length header")):
                with self.subTest(magic=magic, suffix=suffix), self.assertRaisesRegex(RawDeviceError, reason):
                    reader(io.BytesIO(magic + suffix))
            with self.subTest(magic=magic), self.assertRaisesRegex(RawDeviceError, "magic or version"):
                reader(io.BytesIO(b"OTHER-MAGIC 1 2\n{}"))


class RawProvisionTests(unittest.TestCase):
    def invoke(self, config_frame, *, alias_target=False, failure=None):
        with tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
            root = Path(directory)
            cfg = root / "vdb"
            tgt = root / "vdc"
            out = tgt if alias_target else root / "vdd"
            cfg.write_bytes(config_frame)
            out.write_bytes(bytes(DEVICE_BYTES))
            args = {"inneros.config_raw": "/dev/vdb", "inneros.result_raw": "/dev/vdd"}
            events = []

            def install(config, device, config_device, report, *, verify_fstab):
                self.assertEqual((device, config_device), (tgt, cfg))
                self.assertEqual(config, validate_config(CONFIG))
                events.append("install")
                if failure:
                    raise provision.ProvisionError(failure)
                return report | {"state": "complete", "boot": {"method": "direct"}, "os_release": {"ID": "ubuntu"}}

            def poweroff(command):
                self.assertEqual(command, ["systemctl", "--no-block", "poweroff"])
                events.append("poweroff")
                if not alias_target:
                    with out.open("rb") as stream:
                        events.append(read_raw_result(stream))

            for name, value in {
                "RUNTIME_ROOT": root,
                "command_line": lambda: args,
                "wait_for_device": {"/dev/vdb": cfg, "/dev/vdc": tgt, "/dev/vdd": out}.__getitem__,
                "block_identity": str,
                "inspect_writable_disk": lambda *_: {"size": DEVICE_BYTES},
                "disk_signatures": lambda _: [],
                "provision": install,
                "run": poweroff,
            }.items():
                stack.enter_context(patch.object(provision, name, value))
            stack.enter_context(patch.object(provision.os, "geteuid", return_value=0))
            mount = stack.enter_context(patch.object(provision, "mounted"))
            status = provision.main()
            mount.assert_not_called()
            if alias_target:
                self.assertEqual(out.read_bytes(), bytes(DEVICE_BYTES))
            return status, events

    def test_success_publishes_before_poweroff_even_with_stay(self):
        status, events = self.invoke(encode_frame(CONFIG_MAGIC, CONFIG))
        self.assertEqual(status, 0)
        self.assertEqual(events[:2], ["install", "poweroff"])
        self.assertEqual(events[2]["state"], "complete")
        self.assertEqual(events[2]["config_sha256"], provision.config_digest(validate_config(CONFIG)))

    def test_early_config_failure_is_published_before_poweroff(self):
        status, events = self.invoke(b"bad format")
        self.assertEqual(status, 1)
        self.assertEqual(events[0], "poweroff")
        self.assertEqual(events[1]["state"], "failed")
        self.assertIsNone(events[1]["config_sha256"])
        self.assertIn("magic", events[1]["error"])

    def test_install_failure_retains_validated_profile(self):
        status, events = self.invoke(encode_frame(CONFIG_MAGIC, CONFIG), failure="installation failed")
        self.assertEqual(status, 1)
        self.assertEqual(events[:2], ["install", "poweroff"])
        self.assertEqual(events[2]["profile"], CONFIG["profile"])
        self.assertEqual(events[2]["error"], "installation failed")

    def test_result_cannot_write_into_target(self):
        self.assertEqual(self.invoke(encode_frame(CONFIG_MAGIC, CONFIG), alias_target=True), (1, ["poweroff"]))
