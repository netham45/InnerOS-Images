"""Verify that package evidence reflects the files that will ship in the root."""

import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "provisioner/runtime"))
from profile_checks import UBUNTU_SNAPS, ubuntu_snap_seed, venus_files


class TemplateChecks(unittest.TestCase):
    def test_icd_references_the_actual_installed_library(self):
        for distro, json_name, libdir in (
            ("ubuntu", "virtio_icd.json", "usr/lib/x86_64-linux-gnu"),
            ("fedora", "virtio_icd.x86_64.json", "usr/lib64"),
        ):
            with self.subTest(distro=distro), tempfile.TemporaryDirectory() as path:
                root = Path(path)
                manifest = root / "usr/share/vulkan/icd.d" / json_name
                so = root / libdir / "libvulkan_virtio.so"
                manifest.parent.mkdir(parents=True)
                so.parent.mkdir(parents=True)
                library_path = "/" + str(so.relative_to(root))
                driver = library_path if distro == "ubuntu" else so.name
                manifest.write_text(json.dumps({"ICD": {"library_path": driver}}))
                with self.assertRaisesRegex(ValueError, "Missing Vulkan Venus"):
                    venus_files(root, distro)
                so.touch()
                self.assertEqual(venus_files(root, distro)["library"], library_path)
                manifest.write_text(json.dumps({"ICD": {"library_path": "libvulkan_lvp.so"}}))
                with self.assertRaisesRegex(ValueError, "reference"):
                    venus_files(root, distro)

    def test_signed_seed_includes_all_bases_and_content_snaps(self):
        with tempfile.TemporaryDirectory() as path:
            root = Path(path)
            seed = root / "var/lib/snapd/seed"
            (seed / "snaps").mkdir(parents=True)
            (seed / "assertions").mkdir()
            files = {name: f"{name}_{index}.snap" for index, name in enumerate(UBUNTU_SNAPS, 1)}
            (seed / "seed.yaml").write_text("snaps:\n" + "".join(f"- file: {name}\n" for name in files.values()))
            for name in files.values():
                (seed / "snaps" / name).write_bytes(b"snap")
            with self.assertRaisesRegex(ValueError, "signed Ubuntu snap seed metadata"):
                ubuntu_snap_seed(root)
            (seed / "assertions/snap-rev").write_text("assertion")
            self.assertEqual(ubuntu_snap_seed(root), files)
            (seed / "snaps" / files["core"]).unlink()
            with self.assertRaisesRegex(ValueError, "revision of core$"):
                ubuntu_snap_seed(root)
