"""Keep typed passwords out of the decoy's log."""

from __future__ import annotations

from typing import Any


def hide_passwords(data: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of an OpenCanary event without the password.

    SECURITY: somebody of the household can take the decoy for the real thing
    and type a real password. Everybody who can read the logs would have it.
    """
    details = data.get("logdata")
    if not isinstance(details, dict):
        return data
    hidden = {k: "(hidden)" if "PASS" in str(k).upper() else v for k, v in details.items()}
    return {**data, "logdata": hidden}
