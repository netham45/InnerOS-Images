"""Run by the validate job; these tests never mount or format a device."""

import copy
import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "provisioner/runtime"))
from config import ConfigError, config_digest, load_config, validate_config

PASSWORD_HASH = "$6$test$" + "a" * 86


def example():
    return {
        "schema_version": 1, "profile": "debian",
        "target": {"device": "/dev/disk/by-id/virtio-INNEROS_TARGET", "allow_format": True},
        "user": {"name": "inneros", "password_hash": PASSWORD_HASH},
    }


class ConfigurationTests(unittest.TestCase):
    def test_normalization_keeps_the_supplied_password_hash(self):
        config = validate_config(example())
        self.assertEqual(config["user"]["password_hash"], PASSWORD_HASH)
        self.assertEqual(config["user"]["ssh_authorized_keys"], [])
        self.assertEqual(config["on_success"], "poweroff")

    def test_unknown_fields_are_errors_not_ignored_typos(self):
        for where in ("configuration", "target", "user"):
            with self.subTest(where=where):
                data = example()
                (data if where == "configuration" else data[where])["typo"] = True
                with self.assertRaises(ConfigError):
                    validate_config(data)

    def test_format_intent_must_be_explicit_boolean(self):
        for value in (False, 1, "true", None):
            with self.subTest(value=value):
                data = example()
                data["target"]["allow_format"] = value
                with self.assertRaises(ConfigError):
                    validate_config(data)

    def test_target_is_never_inferred(self):
        data = example()
        del data["target"]["device"]
        with self.assertRaises(ConfigError):
            validate_config(data)

    def test_device_paths_cannot_escape_or_be_shell_programs(self):
        for value in ("/dev/../etc/passwd", "/tmp/disk", "/dev/vda;reboot", "$(id)", "/dev/vda\n/dev/vdb"):
            with self.subTest(value=value):
                data = example()
                data["target"]["device"] = value
                with self.assertRaises(ConfigError):
                    validate_config(data)

    def test_plaintext_locked_empty_malformed_or_multiline_passwords_are_rejected(self):
        for value in ("password", "", "!", "*", "$6$abc\ncommand", "$6$abc$short", False, None):
            data = example()
            data["user"]["password_hash"] = value
            with self.assertRaises(ConfigError):
                validate_config(data)

    def test_password_is_required_even_with_an_ssh_key(self):
        data = example()
        del data["user"]["password_hash"]
        data["user"]["ssh_authorized_keys"] = ["ssh-ed25519 AAAA sample"]
        with self.assertRaisesRegex(ConfigError, "user.password_hash"):
            validate_config(data)

    def test_yescrypt_and_sha512_crypt_with_rounds_are_accepted(self):
        for value in ("$y$j9T$test$" + "a" * 43, "$6$rounds=10000$test$" + "a" * 86):
            with self.subTest(value=value):
                data = example()
                data["user"]["password_hash"] = value
                self.assertEqual(validate_config(data)["user"]["password_hash"], value)

    def test_duplicate_json_keys_are_rejected(self):
        with self.assertRaises(ConfigError):
            load_config(b'{"profile":"debian","profile":"fedora"}')

    def test_no_executable_configuration(self):
        for package in ("--script=x", "vim\nPostInstallationScripts=/evil", "$(id)", "vim,evil"):
            data = example()
            data["packages"] = [package]
            with self.assertRaises(ConfigError):
                validate_config(data)

    def test_bazzite_cannot_silently_ignore_package_requests(self):
        data = example()
        data.update(profile="bazzite", packages=["vim"])
        with self.assertRaises(ConfigError):
            validate_config(data)

    def test_bazzite_source_is_upstream_kde_only(self):
        for image in ("example.com/attacker/image:latest", "ghcr.io/ublue-os/bazzite-deck:stable"):
            data = example()
            data.update(profile="bazzite", bazzite_image=image)
            with self.assertRaises(ConfigError):
                validate_config(data)
        data.update(bazzite_image="ghcr.io/ublue-os/bazzite@sha256:" + "a" * 64)
        self.assertEqual(validate_config(data)["bazzite_image"], data["bazzite_image"])

    def test_normalization_is_stable_without_mutating_input(self):
        data = example()
        previous = copy.deepcopy(data)
        config = validate_config(data)
        self.assertEqual(data, previous)
        self.assertEqual(config_digest(config), config_digest(validate_config(config)))

    def test_invalid_on_success_is_a_configuration_error(self):
        data = example()
        data["on_success"] = []
        with self.assertRaises(ConfigError):
            validate_config(data)

    def test_arch_release_is_rolling(self):
        data = dict(example(), profile="arch", release="rolling")
        self.assertEqual(validate_config(data)["release"], "rolling")
        with self.assertRaisesRegex(ConfigError, "Arch Linux release must be rolling"):
            validate_config(dict(data, release="2026.11.25"))

    def test_examples_and_profile_metadata_agree(self):
        profiles = json.loads((ROOT / "profiles/profiles.json").read_text())["profiles"]
        for name, metadata in profiles.items():
            with self.subTest(profile=name):
                source = (ROOT / "examples" / f"{name}.json").read_bytes()
                with self.assertRaisesRegex(ConfigError, "user.password_hash"):
                    load_config(source)
                data = json.loads(source)
                data["user"]["password_hash"] = PASSWORD_HASH
                config = validate_config(data)
                self.assertEqual(config["profile"], name)
                self.assertGreaterEqual(metadata["minimum_disk_gib"], 16)
                self.assertTrue(metadata["expected_executables"])
                self.assertTrue(metadata["expected_packages"])
                if metadata["backend"] == "mkosi":
                    text = (ROOT / "profiles" / name / "mkosi.conf").read_text()
                    self.assertIn("Bootable=no", text)
                    self.assertIn("Release=" + metadata["release"], text)
                    if "snapshot" in metadata:
                        self.assertRegex(metadata["snapshot"], r"^\d{4}/\d{2}/\d{2}$")
                        self.assertIn("Snapshot=" + metadata["snapshot"], text.splitlines())
        schema = json.loads((ROOT / "schema/provision.schema.json").read_text())
        self.assertEqual(set(schema["properties"]["profile"]["enum"]), set(profiles))

    def test_media_profiles_only_add_archive_packages_to_kubuntu(self):
        profiles = json.loads((ROOT / "profiles/profiles.json").read_text())["profiles"]
        base = (ROOT / "profiles/kubuntu/mkosi.conf").read_text()
        for name, packages in (
            ("kodi", ("kodi", "kodi-peripheral-joystick")),
            ("retroarch", ("retroarch", "libretro-bsnes-mercury-balanced",
                           "libretro-nestopia", "libretro-mgba")),
        ):
            with self.subTest(profile=name):
                profile = profiles[name]
                for key in ("backend", "distribution", "release", "minimum_disk_gib", "desktop",
                            "expected_os_id", "admin_group", "display_manager", "ssh_service"):
                    self.assertEqual(profile[key], profiles["kubuntu"][key], key)
                self.assertEqual(set(profile["expected_packages"]),
                                 set(profiles["kubuntu"]["expected_packages"]) | set(packages))
                text = (ROOT / "profiles" / name / "mkosi.conf").read_text()
                for package in packages:
                    line = f"    {package}\n"
                    self.assertEqual(text.count(line), 1)
                    text = text.replace(line, "")
                self.assertEqual(text, base)


if __name__ == "__main__":
    unittest.main()
