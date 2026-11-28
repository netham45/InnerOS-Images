"""Version 1 framing shared by the installer and the QEMU harness."""

import json
import os
import re

from config import MAX_CONFIG_BYTES, load_config

CONFIG_MAGIC = b"INNEROS-CONFIG-RAW"
RESULT_MAGIC = b"INNEROS-RESULT-RAW"
MAX_PAYLOAD = MAX_CONFIG_BYTES
DEVICE_BYTES = MAX_PAYLOAD + 512


class RawDeviceError(ValueError):
    pass


def read_payload(stream, magic: bytes) -> bytes:
    prefix = magic + b" 1 "
    # One extra byte distinguishes an overlong header without scanning the disk.
    header = stream.readline(len(prefix) + len(str(MAX_PAYLOAD)) + 2)
    if not header.startswith(prefix):
        raise RawDeviceError("Invalid raw device magic or version")
    token = header[len(prefix):]
    if not re.fullmatch(rb"[1-9][0-9]*\n", token):
        raise RawDeviceError("Invalid raw device length header")
    length = int(token[:-1])
    if length > MAX_PAYLOAD:
        raise RawDeviceError("Raw device payload exceeds 1 MiB")
    data = stream.read(length)
    if len(data) != length:
        raise RawDeviceError("Truncated raw device payload")
    return data


def encode_frame(magic: bytes, value: dict) -> bytes:
    payload = json.dumps(value, separators=(",", ":"), allow_nan=False).encode("utf-8")
    if len(payload) > MAX_PAYLOAD:
        raise RawDeviceError("Raw device payload exceeds 1 MiB")
    return magic + b" 1 " + str(len(payload)).encode("ascii") + b"\n" + payload


def read_raw_config(stream) -> dict:
    return load_config(read_payload(stream, CONFIG_MAGIC))


def read_raw_result(stream) -> dict:
    result = json.loads(read_payload(stream, RESULT_MAGIC).decode("utf-8"))
    if not isinstance(result, dict):
        raise RawDeviceError("Raw result must contain a JSON object")
    return result


def write_raw_result(device, result: dict) -> None:
    frame = encode_frame(RESULT_MAGIC, result)
    with device.open("r+b") as stream:
        stream.write(frame)
        stream.flush()
        os.fsync(stream.fileno())
