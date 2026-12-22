#!/usr/bin/env python3
"""Harborline Crypto — sandbox entrypoint for make.fun predicted-crypto-race-01.

Copies the predicted.gg bind file (PREDICTED.json) into the sandbox output
directory after validating its shape: non-empty handle, signed receipt, and
a crypto bind order whose mf1: client_order_id matches the receipt.
Standard library only.

Behaviour:
  * Source: /bot/PREDICTED.json when present (sandbox mount), otherwise the
    PREDICTED.json sitting next to this script (local fallback).
  * Destination: /output/PREDICTED.json when /output exists, otherwise
    ./PREDICTED.json in the current working directory.
  * The copy is atomic (temp file in the destination directory + rename)
    and the result is chmod 0644.
  * Any validation or I/O problem prints a clear error to stderr and exits 1.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

SANDBOX_SOURCE = Path("/bot/PREDICTED.json")
SANDBOX_OUTPUT_DIR = Path("/output")
OUTPUT_NAME = "PREDICTED.json"


def fail(message: str) -> "SystemExit":
    """Print a clear error and exit nonzero."""
    print(f"error: {message}", file=sys.stderr)
    return SystemExit(1)


def pick_source() -> Path:
    """Return the bind file to copy: sandbox mount first, local fallback."""
    if SANDBOX_SOURCE.is_file():
        return SANDBOX_SOURCE
    local = Path(__file__).resolve().parent / OUTPUT_NAME
    if local.is_file():
        return local
    raise fail(
        f"no PREDICTED.json found at {SANDBOX_SOURCE} or next to main.py ({local})"
    )


def pick_destination() -> Path:
    """Return where the bind file must land."""
    if SANDBOX_OUTPUT_DIR.is_dir():
        return SANDBOX_OUTPUT_DIR / OUTPUT_NAME
    return Path.cwd() / OUTPUT_NAME


def load_and_validate(source: Path) -> bytes:
    """Read the source, validate handle + receipt signature, return raw bytes."""
    try:
        raw = source.read_bytes()
    except OSError as exc:
        raise fail(f"cannot read {source}: {exc}") from exc

    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise fail(f"{source} is not valid JSON: {exc}") from exc

    if not isinstance(data, dict):
        raise fail(f"{source} must contain a JSON object at the top level")

    handle = data.get("handle")
    if not isinstance(handle, str) or not handle.strip():
        raise fail(f"{source}: 'handle' must be a non-empty string")

    receipt = data.get("receipt")
    if not isinstance(receipt, dict):
        raise fail(f"{source}: 'receipt' must be a JSON object")

    signature = receipt.get("signature")
    if not isinstance(signature, str) or not signature.strip():
        raise fail(f"{source}: 'receipt.signature' must be a non-empty string")

    order = data.get("order")
    if not isinstance(order, dict):
        raise fail(f"{source}: 'order' must be a JSON object")

    if order.get("asset_class") != "crypto":
        raise fail(f"{source}: 'order.asset_class' must be 'crypto'")

    client_order_id = order.get("client_order_id")
    if (
        not isinstance(client_order_id, str)
        or not client_order_id.startswith("mf1:")
        or len(client_order_id) < 20
    ):
        raise fail(
            f"{source}: 'order.client_order_id' must be an 'mf1:' bind id "
            "of at least 20 characters"
        )

    if receipt.get("client_order_id") != client_order_id:
        raise fail(
            f"{source}: 'receipt.client_order_id' must match "
            "'order.client_order_id'"
        )

    return raw


def atomic_write(destination: Path, payload: bytes) -> None:
    """Write payload to destination atomically with mode 0644."""
    dest_dir = destination.parent
    fd, tmp_name = tempfile.mkstemp(prefix=".predicted-", dir=str(dest_dir))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, destination)
    except OSError as exc:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise fail(f"cannot write {destination}: {exc}") from exc


def main() -> int:
    source = pick_source()
    destination = pick_destination()
    payload = load_and_validate(source)

    if source.resolve() == destination.resolve():
        # Local fallback where source and destination are the same file:
        # it is already validated and in place, nothing to copy.
        print(f"PREDICTED.json already in place at {destination} (validated)")
        return 0

    atomic_write(destination, payload)
    print(f"copied {source} -> {destination} ({len(payload)} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
