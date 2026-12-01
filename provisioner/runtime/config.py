"""Strict, non-executable configuration shared by the installer and image writer."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import PurePosixPath
from typing import Any

PROFILES = {"debian", "ubuntu", "kubuntu", "kodi", "retroarch", "fedora", "arch", "bazzite"}
MAX_CONFIG_BYTES = 1024 * 1024
PASSWORD_HASH = re.compile(
    r"\$(?:6\$(?:rounds=[1-9][0-9]{3,8}\$)?[A-Za-z0-9./]{1,16}\$[A-Za-z0-9./]{86}"
    r"|y\$[A-Za-z0-9./]{1,11}\$[A-Za-z0-9./]{1,86}\$[A-Za-z0-9./]{43})"
)


class ConfigError(ValueError):
    """A configuration cannot safely be used for provisioning."""


def _object(value: Any, name: str, allowed: set[str]) -> dict:
    if not isinstance(value, dict):
        raise ConfigError(f"{name} must be an object")
    unknown = set(value) - allowed
    if unknown:
        raise ConfigError(f"Unknown {name} field(s): {', '.join(sorted(unknown))}")
    return value


def _string(value: Any, name: str, pattern: str, maximum: int = 256) -> str:
    if not isinstance(value, str) or not value or len(value) > maximum:
        raise ConfigError(f"{name} must be a nonempty string (maximum {maximum} characters)")
    if not re.fullmatch(pattern, value):
        raise ConfigError(f"Invalid {name}")
    return value


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict:
    result: dict = {}
    for key, value in pairs:
        if key in result:
            raise ConfigError(f"Duplicate configuration field: {key}")
        result[key] = value
    return result


def device_path(value: Any, name: str = "target.device") -> str:
    value = _string(value, name, r"/dev/[A-Za-z0-9_./:+-]+")
    if ".." in PurePosixPath(value).parts or value.endswith("/"):
        raise ConfigError(f"Invalid {name}")
    return value


def validate_config(raw: Any) -> dict:
    """Return a normalized copy; never interpret supplied configuration as code."""
    raw = _object(raw, "configuration", {
        "schema_version", "profile", "release", "target", "hostname", "timezone",
        "user", "packages", "on_success", "bazzite_image",
    })
    if type(raw.get("schema_version")) is not int or raw["schema_version"] != 1:
        raise ConfigError("schema_version must be 1")
    profile = raw.get("profile")
    if not isinstance(profile, str) or profile not in PROFILES:
        raise ConfigError(f"profile must be one of: {', '.join(sorted(PROFILES))}")
    target = _object(raw.get("target"), "target", {"device", "allow_format", "serial"})
    if target.get("allow_format") is not True:
        raise ConfigError("target.allow_format must explicitly be true; only a blank device is accepted")
    target_out: dict[str, Any] = {
        "device": device_path(target.get("device")), "allow_format": True,
    }
    if "serial" in target:
        target_out["serial"] = _string(target["serial"], "target.serial", r"[A-Za-z0-9_.:-]+", 128)

    hostname = _string(raw.get("hostname", "inneros"), "hostname", r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", 63)
    timezone = _string(raw.get("timezone", "Etc/UTC"), "timezone", r"[A-Za-z0-9_+/-]+")
    if timezone.startswith("/") or ".." in PurePosixPath(timezone).parts:
        raise ConfigError("timezone must be a relative zoneinfo name")
    user = _object(raw.get("user"), "user", {
        "name", "admin", "password_hash", "ssh_authorized_keys",
    })
    username = _string(user.get("name"), "user.name", r"[a-z_][a-z0-9_-]{0,30}", 31)
    if username in {"root", "daemon", "bin", "sys", "sync", "nobody", "systemd-network", "sshd"}:
        raise ConfigError("user.name must name a new, non-system account")
    admin = user.get("admin", True)
    if type(admin) is not bool:
        raise ConfigError("user.admin must be a boolean")
    password_hash = user.get("password_hash")
    if not isinstance(password_hash, str) or not PASSWORD_HASH.fullmatch(password_hash):
        raise ConfigError("user.password_hash must be a SHA-512-crypt or yescrypt hash; locked passwords are not accepted")
    keys = user.get("ssh_authorized_keys", [])
    if not isinstance(keys, list) or len(keys) > 64:
        raise ConfigError("user.ssh_authorized_keys must be a list of at most 64 public keys")
    for key in keys:
        _string(key, "SSH public key", r"(?:ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(?:256|384|521)|sk-ssh-ed25519@openssh.com|sk-ecdsa-sha2-nistp256@openssh.com) [A-Za-z0-9+/]+={0,3}(?: [^\r\n\x00]*)?", 16384)

    packages = raw.get("packages", [])
    if not isinstance(packages, list) or len(packages) > 256:
        raise ConfigError("packages must be a list of at most 256 package names")
    for package in packages:
        _string(package, "package name", r"[A-Za-z0-9@][A-Za-z0-9.+:_@=~-]*")
    if profile == "bazzite" and packages:
        raise ConfigError("Bazzite installs its upstream OCI image; additional packages require your own bootc image")

    on_success = raw.get("on_success", "poweroff")
    if not isinstance(on_success, str) or on_success not in {"poweroff", "stay"}:
        raise ConfigError("on_success must be poweroff or stay")
    result: dict[str, Any] = {
        "schema_version": 1, "profile": profile, "target": target_out,
        "hostname": hostname, "timezone": timezone,
        "user": {"name": username, "admin": admin, "password_hash": password_hash, "ssh_authorized_keys": keys.copy()},
        "packages": list(dict.fromkeys(packages)), "on_success": on_success,
    }
    if "release" in raw:
        if profile == "bazzite":
            raise ConfigError("Use bazzite_image, not release, to choose a Bazzite version")
        result["release"] = _string(raw["release"], "release", r"[A-Za-z0-9][A-Za-z0-9._-]*", 64)
        if profile == "arch" and result["release"] != "rolling":
            raise ConfigError("Arch Linux release must be rolling; the repository snapshot is fixed by the profile")
    if "bazzite_image" in raw:
        if profile != "bazzite":
            raise ConfigError("bazzite_image is only valid with the bazzite profile")
        result["bazzite_image"] = _string(
            raw["bazzite_image"], "bazzite_image",
            r"ghcr\.io/ublue-os/bazzite(?::[A-Za-z0-9_][A-Za-z0-9_.-]*|@sha256:[a-f0-9]{64})", 256,
        )
    return result


def load_config(data: bytes) -> dict:
    if len(data) > MAX_CONFIG_BYTES:
        raise ConfigError("Configuration exceeds 1 MiB")
    try:
        raw = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_pairs)
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ConfigError(f"Invalid UTF-8 JSON configuration: {exc}") from exc
    return validate_config(raw)


def config_digest(config: dict) -> str:
    return hashlib.sha256(json.dumps(config, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
