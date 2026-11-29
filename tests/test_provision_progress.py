"""Exercise live tool output and installation notices without touching a disk."""

from contextlib import contextmanager, redirect_stdout
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Event
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "provisioner/runtime"))
import provision


class ProgressTests(unittest.TestCase):
    def test_tool_lines_are_flushed_and_exit_status_is_preserved(self):
        class Output(io.StringIO):
            def flush(self):
                flushed.append(self.getvalue().splitlines()[-1])

        flushed = []
        command = [sys.executable, "-c", "import os; "
                   "os.write(1, b'downloaded\\rinstalling\\n'); "
                   "os.write(2, b'failed'); raise SystemExit(7)"]
        with redirect_stdout(Output()), self.assertRaises(subprocess.CalledProcessError) as raised:
            provision.run_progress(command)
        self.assertEqual(flushed[1:], ["downloaded", "installing", "failed"])
        self.assertEqual((raised.exception.returncode, raised.exception.cmd), (7, command))

    def test_silent_stage_reports_elapsed_time_and_target_usage(self):
        lines = []
        reported = Event()
        target = Path("/mnt/test-target")
        usage = os.statvfs_result((4096, 4096, 2**20, 2**18, 0, 0, 0, 0, 0, 0))

        def record_line(line):
            lines.append(line)
            if "elapsed" in line:
                reported.set()

        with (patch.object(provision, "HEARTBEAT_SECONDS", 0.01),
              patch.object(provision, "write_line", side_effect=record_line),
              patch.object(os, "statvfs", return_value=usage) as statvfs):
            with provision.stage(4, "Installing Bazzite", target=target):
                self.assertTrue(reported.wait(2), "silent stage never sent a heartbeat")
            statvfs.assert_called_with(target)
        self.assertEqual(lines[0], "[InnerOS] 4/6 Installing Bazzite")
        self.assertRegex(lines[1], r"^\[InnerOS\] 4/6 Installing Bazzite: \d+m\d{2}s elapsed, 3\.00 GiB used on target$")

    def test_install_stages_wrap_each_backend(self):
        for profile, backend, method, build_notice in (
            ("kubuntu", "install_mkosi", "direct", "Downloading and installing packages with mkosi"),
            ("bazzite", "install_bazzite", "ostree", "Installing Bazzite from its upstream image"),
        ):
            with self.subTest(profile=profile), tempfile.TemporaryDirectory() as directory:
                self.check_install_stages(Path(directory), profile, backend, method, build_notice)

    def check_install_stages(self, target, profile, backend, method, build_notice):
        device = Path("/dev/vdc")
        config = {"profile": profile, "target": {}, "hostname": "inneros"}
        report = {"config_sha256": "test"}
        boot = {"method": method}
        output = io.StringIO()

        @contextmanager
        def mounted(*args, **kwargs):
            yield target

        def format_disk(args):
            self.assertEqual(args[:4], ["stdbuf", "-oL", "-eL", "mkfs.ext4"])
            self.assertTrue(output.getvalue().endswith("[InnerOS] 3/6 Formatting blank target disk /dev/vdc\n"))

        def install(*args):
            self.assertTrue(output.getvalue().endswith(f"[InnerOS] 4/6 {build_notice}\n"))
            return boot

        def configure(*args):
            self.assertTrue(output.getvalue().endswith("[InnerOS] 5/6 Configuring the installed system and user account\n"))
            self.assertEqual(args[-1], boot)
            return {"ID": profile}

        result = subprocess.CompletedProcess([], 0, "test-uuid\n")
        with (redirect_stdout(output), patch.object(provision, "PROFILE_ROOT", ROOT / "profiles"),
              patch.object(provision, "TARGET_ROOT", target), patch.object(provision, "mounted", mounted),
              patch.object(provision, "inspect_target", return_value=[]),
              patch.object(provision, "run", return_value=result),
              patch.object(provision, "run_progress", side_effect=format_disk),
              patch.object(provision, backend, side_effect=install),
              patch.object(provision, "configure_root", side_effect=configure), patch.object(os, "sync")):
            manifest = provision.provision(config, device, Path("/dev/vdb"), report, verify_fstab=False)
        self.assertEqual(manifest["state"], "complete")
        self.assertEqual(manifest["boot"], boot)
        self.assertTrue(output.getvalue().endswith("[InnerOS] 6/6 Saving installation metadata and syncing the target disk\n"))
