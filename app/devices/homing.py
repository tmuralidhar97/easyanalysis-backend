from __future__ import annotations

import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from app.devices.commands import HomingAxes
from app.devices.errors import ControlError, ControlErrorCode
from app.devices.status import DeviceStatus

PhysicalSafetyCheck = Callable[[HomingAxes, DeviceStatus], bool | None]


@dataclass(frozen=True)
class HomingObservation:
    telemetry: DeviceStatus
    stationary: bool | None


@dataclass(frozen=True)
class HomingControl:
    submit: Callable[[HomingAxes], Awaitable[None]]
    timeout: float
    live_authorized: bool = False
    validated_requests: frozenset[HomingAxes] = frozenset()
    physical_safety: PhysicalSafetyCheck | None = None
    inhibit: HomingInhibit | None = None
    observe: Callable[[], Awaitable[HomingObservation]] | None = None
    manual_safety_check: bool = False


class HomingInhibit:
    """A marker left behind if a live operation needs operator reconciliation."""

    def __init__(self, path: Path) -> None:
        self._path = path.absolute()

    def require_clear(self, *, action: str = "homing") -> None:
        try:
            try:
                self._path.lstat()
            except FileNotFoundError:
                if self._path.parent.is_dir():
                    return
                raise
        except OSError:
            raise ControlError(
                ControlErrorCode.INHIBIT_UNAVAILABLE, "P1 homing inhibit storage is unavailable."
            ) from None
        raise ControlError(
            ControlErrorCode.UNKNOWN_OUTCOME,
            f"P1 requires operator reconciliation before {action}.",
        )

    def arm(self, operation_id: UUID) -> None:
        try:
            with self._path.open("x", encoding="ascii") as marker:
                marker.write(f"{operation_id}\n")
                marker.flush()
                os.fsync(marker.fileno())
        except FileExistsError:
            raise ControlError(
                ControlErrorCode.UNKNOWN_OUTCOME,
                "P1 requires operator reconciliation before homing.",
            ) from None
        except OSError:
            raise ControlError(
                ControlErrorCode.INHIBIT_UNAVAILABLE, "Could not record the P1 homing inhibit."
            ) from None

    def clear_after_completion(self) -> None:
        try:
            self._path.unlink()
        except OSError:
            raise ControlError(
                ControlErrorCode.INHIBIT_UNAVAILABLE, "Could not clear the P1 homing inhibit."
            ) from None
