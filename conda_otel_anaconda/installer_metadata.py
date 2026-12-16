"""Read installer metadata for the telemetry resource."""

from __future__ import annotations

import json
from enum import IntEnum, StrEnum
from pathlib import Path


class InstallerFile(IntEnum):
    """Limits for reading installer metadata."""

    MAX_BYTES = 100 * 1024
    MAX_FIELD_LENGTH = 256


class InstallerField(StrEnum):
    """Installer metadata fields that can be exported."""

    NAME = "name"
    PLATFORM = "platform"
    VERSION = "version"


def get_installer_data(root_prefix: str) -> dict[str, str]:
    """Read installer metadata from a regular file by using a bounded read."""
    path = Path(root_prefix, ".installer.info")
    try:
        if not path.is_file():
            return {}
        with path.open("rb") as file:
            # Read one extra byte to detect files over the limit.
            content = file.read(InstallerFile.MAX_BYTES + 1)

        if len(content) > InstallerFile.MAX_BYTES:
            return {}

        def reject_constant(_: str) -> None:
            # The standard decoder accepts NaN and Infinity by default.
            raise ValueError

        data = json.loads(content.decode("utf-8"), parse_constant=reject_constant)
        if not isinstance(data, dict):
            return {}
        for field in (*InstallerField, "type"):
            value = data.get(field)
            if (
                not isinstance(value, str)
                or not 0 < len(value) <= InstallerFile.MAX_FIELD_LENGTH
            ):
                return {}
            # Reject text that cannot be sent as UTF-8.
            value.encode("utf-8")
        return {f"installer.{field}": data[field] for field in InstallerField}
    except (OSError, ValueError, RecursionError):
        return {}
