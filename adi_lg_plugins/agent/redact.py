"""Strip secrets from exporter config data before it leaves the host."""

from __future__ import annotations

import re
from typing import Any

# Twin of netbox-dut netbox_dut/proposals.py (SECRET_KEY, redact): keep in step.
SECRET_KEY = re.compile(r"(?i)(pass(word)?|token|secret|credential|api[_-]?key)")
REDACTED = "<redacted>"


def redact(value: Any) -> Any:
    """Copy of ``value`` with secret-keyed mapping values replaced by ``"<redacted>"``.

    Recurses into dicts, lists and tuples (returned as lists); never mutates the input. A secret-keyed value is
    redacted even when it is an ``{{ env["X"] }}`` placeholder.
    """
    if isinstance(value, dict):
        return {
            k: REDACTED if isinstance(k, str) and SECRET_KEY.search(k) else redact(v)
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [redact(v) for v in value]
    return value
