# InnerOS raw installer devices, version 1

Attach the provisioner SquashFS read-only, the configuration device read-only,
then the blank target and a separate writable result device. In the core recipe
these are `/dev/vda`, `/dev/vdb`, `/dev/vdc`, and `/dev/vdd`, respectively. Pass
`inneros.config_raw=/dev/vdb inneros.result_raw=/dev/vdd` on the kernel command
line. Set `target.device` to `/dev/vdc` and omit `target.serial` for the core.
`inneros.config_raw` and the legacy `inneros.config` selector cannot be combined.

## Byte format

Starting at byte offset zero, concatenate the ASCII header and exactly `length`
bytes of UTF-8 JSON (no BOM). There is no intervening separator or terminator:

```
INNEROS-CONFIG-RAW 1 <length>\n<JSON bytes>
INNEROS-RESULT-RAW 1 <length>\n<JSON bytes>
```

Each line illustrates a separate device. `\n` is the single byte `0x0a` (not
CRLF). `<length>` is an unsigned decimal byte count, 1 through 1048576 inclusive,
with no leading zero, sign, or whitespace. JSON is an object. Any whitespace
in the JSON payload counts towards its length. There is no checksum or
terminating NUL in this framing. Readers ignore all bytes after the declared
payload; writers can zero-pad the config image to a 512-byte boundary so the
virtio disk exposes all payload bytes. The config payload uses the same
[configuration schema](../schema/provision.schema.json) and validator as
`provision.json` on the legacy labelled ext4 configuration device.
For a usable local login, the config must include `user.name` and a non-locked
SHA-512-crypt or yescrypt `user.password_hash`; SSH keys are optional.

Allocate a zero-filled (possibly sparse) result image of **1049088 bytes**
(1 MiB plus one 512-byte sector) before each run. The result writer overwrites
at offset zero without truncating the backing device and fsyncs it before
requesting poweroff. The target, configuration, and result must identify three
different block devices. The result device must be unused and must not have any
existing filesystem/partition/swap signatures. `inneros.result_raw` implies
poweroff on success or failure, irrespective of `on_success`. Read the result
only after the guest session has ended. No frame (including a zero header), an
invalid/truncated frame, or a stale/mismatched result is not success.

## Result JSON

On success, the payload is exactly the same JSON **object** as the target's
`/.inneros-install.json` (serialization/whitespace may differ), including:

- `schema_version`: integer `1`.
- `state`: `"complete"`.
- `profile`: selected distro profile, not an alias for a test transport.
- `config_sha256`: lowercase hex SHA-256 of the **normalized configuration**,
  not of the raw device or the input JSON bytes. See `validate_config` and
  `config_digest` in [`config.py`](../provisioner/runtime/config.py): hash
  `json.dumps(config, sort_keys=True, separators=(",", ":"), ensure_ascii=True)`
  encoded as UTF-8, sorting keys at every level and using Python JSON escaping.
  Supply all default fields explicitly, and avoid duplicate package names, if
  the caller hashes its own config instead of implementing normalization.
- `os_release`: installed `/etc/os-release` data, including `ID`.
- `boot`: for direct roots, `{"method":"direct","root":"/","init":"/sbin/init"}`;
  for Bazzite, `method` is `ostree` and the object includes installation-relative
  `root` and `var` paths and the BLS `options` string (including `ostree=`).
  Native kernel/initramfs fields are also present (see [Bazzite](bazzite.md)).
- The existing `root_uuid`, `hostname`, and `completed_at` fields are retained.

Successful repeated requests matching an existing complete target return that
same original object. On failure the result contains `schema_version: 1`,
`state: "failed"`, `profile`, `config_sha256`, `os_release`, `boot`, and a
human-readable `error` string. Fields not yet obtained are JSON `null` (profile
and digest are set only once the config fully validates). Failures before the
provisioner starts, failures resolving a safe result device, and failures
writing to it may leave no valid frame. Use the session logs for those cases.
For manager completion, require a supported frame, `state: "complete"`, and
matching profile and expected normalized configuration digest.
