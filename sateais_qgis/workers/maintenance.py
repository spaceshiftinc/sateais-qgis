"""How a planned stop travels from a worker to the screen.

Workers report failures as short codes and the panels map them to sentences.
Maintenance also carries when to come back, so the seconds ride on the code
(``MAINTENANCE:300``) and are turned into the shared sentence here.
"""

from __future__ import annotations

from ..core import wording

ERROR_MAINTENANCE = "MAINTENANCE"


def maintenance_code(retry_after: int | None) -> str:
    return ERROR_MAINTENANCE if retry_after is None else f"{ERROR_MAINTENANCE}:{retry_after}"


def is_maintenance(code: object) -> bool:
    return isinstance(code, str) and code.split(":", 1)[0] == ERROR_MAINTENANCE


def maintenance_message(code: object) -> str:
    """The sentence for a maintenance code, or "" when ``code`` is something else."""
    if not isinstance(code, str) or not is_maintenance(code):
        return ""
    seconds = code.partition(":")[2]
    return wording.maintenance_label(int(seconds) if seconds else None)
