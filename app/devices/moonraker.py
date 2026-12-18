import logging
from decimal import Decimal
from math import hypot, isclose, isfinite
from typing import Any

import httpx
from pydantic import ValidationError

from app.devices.commands import HomingAxes
from app.devices.errors import ControlError, ControlErrorCode
from app.devices.homing import HomingObservation
from app.devices.jog import JogObservation
from app.devices.safety import TravelLimits
from app.devices.status import (
    AXES,
    Axis,
    DeviceStatus,
    NavigationObjectStatus,
    NavigationTelemetry,
    ObjectStatus,
    Position,
    PrinterInfo,
    TeachingObjectStatus,
    TeachingTelemetry,
    now,
)
from app.schemas.jog import JOG_STEPS_MM

logger = logging.getLogger(__name__)

# Klipper can report floating-point residue at the end of an interpolated move.
_VELOCITY_ZERO_TOLERANCE = 1e-9  # mm/s

_HOME_SCRIPTS = {
    HomingAxes.ALL: "G28",
    HomingAxes.X: "G28 X",
    HomingAxes.Y: "G28 Y",
    HomingAxes.Z: "G28 Z",
}


class MoonrakerDevice:
    """Moonraker telemetry and allowlisted homing transport."""

    def __init__(self, client: httpx.AsyncClient) -> None:
        self.client = client

    async def _get(self, path: str) -> Any:
        response = await self.client.get(path)
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict) or "error" in payload or "result" not in payload:
            raise ValueError("Invalid Moonraker response")
        return payload["result"]

    async def home(self, axes: HomingAxes, *, timeout: float) -> None:
        if not isinstance(axes, HomingAxes):
            raise ControlError(ControlErrorCode.INVALID_COMMAND, "Invalid homing axes.")
        await self._submit_script(_HOME_SCRIPTS[axes], timeout=timeout, operation="homing")

    async def eject_pipette(self) -> None:
        await self._submit_script("EJECT_PIPETTE\nM400", timeout=30, operation="pipette ejection")

    async def jog(self, axis: Axis, distance: float, speed: float) -> None:
        if (
            axis not in AXES
            or abs(distance) not in JOG_STEPS_MM
            or not isfinite(speed * 60)
            or speed <= 0
        ):
            raise ControlError(ControlErrorCode.INVALID_COMMAND, "Invalid P1 jog.")
        await self._relative_move(
            f"{axis.upper()}{distance:g}", speed, abs(distance), "p1_manual_jog", "jog"
        )

    async def navigate_relative(self, delta: Position, speed: float) -> None:
        if delta.z < 0 or (delta.z and (delta.x or delta.y)):
            raise ControlError(ControlErrorCode.INVALID_COMMAND, "Invalid rack travel segment.")
        distance = hypot(delta.x, delta.y, delta.z)
        if distance == 0:
            return
        axes = " ".join(
            f"{axis.upper()}{Decimal(str(value)):f}"
            for axis, value in (("x", delta.x), ("y", delta.y), ("z", delta.z))
            if value
        )
        await self._relative_move(axes, speed, distance, "p1_rack_travel", "rack travel")

    async def navigate_vertical(self, delta_z: float, speed: float) -> None:
        if not isfinite(delta_z) or delta_z == 0:
            raise ControlError(ControlErrorCode.INVALID_COMMAND, "Invalid vertical rack travel.")
        await self._relative_move(
            f"Z{Decimal(str(delta_z)):f}",
            speed,
            abs(delta_z),
            "p1_rack_travel",
            "vertical rack travel",
        )

    async def _relative_move(
        self, axes: str, speed: float, distance: float, state_name: str, operation: str
    ) -> None:
        if not isfinite(speed) or speed <= 0:
            raise ControlError(ControlErrorCode.INVALID_COMMAND, "Invalid P1 movement speed.")
        feed = speed * 60
        timeout = distance / speed + 10
        if not isfinite(feed) or not isfinite(timeout):
            raise ControlError(ControlErrorCode.INVALID_COMMAND, "P1 move is out of range.")
        script = "\n".join(
            (
                f"SAVE_GCODE_STATE NAME={state_name}",
                "G91",
                "M220 S100",
                f"G1 {axes} F{Decimal(str(feed)).normalize():f}",
                "M400",
                f"RESTORE_GCODE_STATE NAME={state_name} MOVE=0",
            )
        )
        await self._submit_script(
            script,
            timeout=max(30, timeout),
            operation=operation,
        )

    async def _submit_script(self, script: str, *, timeout: float, operation: str) -> None:
        try:
            response = await self.client.post(
                "/printer/gcode/script", json={"script": script}, timeout=timeout
            )
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict) or "error" in payload or payload.get("result") != "ok":
                raise ValueError("Unexpected Moonraker command response")
        except httpx.TimeoutException:
            code = (
                ControlErrorCode.HOMING_TIMEOUT
                if operation == "homing"
                else ControlErrorCode.MOONRAKER_COMMUNICATION
            )
            raise ControlError(code, f"Moonraker {operation} timed out.") from None
        except (httpx.HTTPError, ValueError):
            raise ControlError(
                ControlErrorCode.MOONRAKER_COMMUNICATION, f"Moonraker did not confirm {operation}."
            ) from None

    async def status(self) -> DeviceStatus:
        return (await self._read_status()).telemetry

    async def homing_status(self) -> HomingObservation:
        return await self._read_status(include_motion=True)

    async def rack_teaching_status(self) -> HomingObservation:
        return await self._motion_status()

    async def jog_status(self) -> JogObservation:
        return await self._motion_status(include_limits=True)

    async def navigation_status(self) -> JogObservation:
        return await self._motion_status(include_limits=True, navigation=True)

    async def _motion_status(
        self, *, include_limits: bool = False, navigation: bool = False
    ) -> JogObservation:
        started_at = now()
        try:
            info = PrinterInfo.model_validate(await self._get("/printer/info"))
            if info.state != "ready":
                raise ControlError(ControlErrorCode.FIRMWARE_NOT_READY, "P1 firmware is not ready.")
            toolhead_fields = "homed_axes,position,print_time,estimated_print_time"
            if include_limits:
                toolhead_fields += ",axis_minimum,axis_maximum"
            query = (
                "/printer/objects/query?webhooks=state&print_stats=state&idle_timeout=state"
                f"&toolhead={toolhead_fields}&motion_report=live_velocity"
            )
            if navigation:
                query += "&gcode_move=position&bed_mesh=mesh_matrix&z_thermal_adjust=enabled&configfile=settings"
            payload = await self._get(query)
            telemetry: TeachingObjectStatus
            if navigation:
                navigation_status = NavigationTelemetry.model_validate(payload).status
                self._validate_navigation_frame(navigation_status)
                telemetry = navigation_status
            else:
                telemetry = TeachingTelemetry.model_validate(payload).status
            toolhead = telemetry.toolhead
            axes, xyz = toolhead.homed_axes, toolhead.position
            if len(xyz) < 3 or len(set(axes)) != len(axes) or set(axes) - AXES:
                raise ValueError("Invalid toolhead position or homing data")
            limits = None
            if include_limits:
                low, high = toolhead.axis_minimum, toolhead.axis_maximum
                if low is None or high is None or len(low) < 3 or len(high) < 3:
                    raise ValueError("Missing axis limits")
                limits = TravelLimits(
                    minimum=Position(x=low[0], y=low[1], z=low[2]),
                    maximum=Position(x=high[0], y=high[1], z=high[2]),
                )
            return JogObservation(
                DeviceStatus(
                    mode="live",
                    connected=True,
                    firmware_state=telemetry.webhooks.state,
                    homed_axes=sorted(axis for axis in AXES if axis in axes),
                    position=Position(x=xyz[0], y=xyz[1], z=xyz[2]),
                    job_state=telemetry.print_stats.state,
                    observed_at=started_at,
                    detail="Klipper machine coordinates.",
                ),
                stationary=(
                    telemetry.idle_timeout.state in {"Ready", "Idle"}
                    and isclose(
                        telemetry.motion_report.live_velocity,
                        0,
                        rel_tol=0,
                        abs_tol=_VELOCITY_ZERO_TOLERANCE,
                    )
                    and toolhead.print_time <= toolhead.estimated_print_time
                ),
                limits=limits,
            )
        except httpx.RequestError:
            raise ControlError(
                ControlErrorCode.DISCONNECTED, "P1 telemetry is unavailable."
            ) from None
        except httpx.HTTPStatusError:
            raise ControlError(
                ControlErrorCode.MOONRAKER_COMMUNICATION, "Moonraker did not return P1 telemetry."
            ) from None
        except (ValueError, TypeError) as exc:
            if (
                navigation
                and isinstance(exc, ValidationError)
                and any(
                    error["loc"][:2] == ("status", "z_thermal_adjust") for error in exc.errors()
                )
            ):
                raise ControlError(
                    ControlErrorCode.INVALID_TELEMETRY,
                    "Moonraker returned malformed z_thermal_adjust telemetry.",
                ) from None
            context = "rack navigation" if navigation else "teaching"
            raise ControlError(
                ControlErrorCode.INVALID_TELEMETRY,
                f"Moonraker returned invalid P1 {context} telemetry.",
            ) from None

    @staticmethod
    def _validate_navigation_frame(status: NavigationObjectStatus) -> None:
        gcode, config = status.gcode_move, status.configfile
        xyz = status.toolhead.position
        if gcode is None or len(gcode.position) < 3 or config is None or len(xyz) < 3:
            raise ValueError("Missing G-code motion or firmware configuration")
        thermal = status.z_thermal_adjust
        thermal_enabled = thermal.enabled if thermal is not None else None
        if thermal_enabled is None and "z_thermal_adjust" in config.settings:
            raise ControlError(
                ControlErrorCode.INVALID_TELEMETRY,
                "Klipper z_thermal_adjust is configured, but Moonraker did not report whether it is enabled.",
            )
        if status.bed_mesh is not None and any(status.bed_mesh.mesh_matrix):
            raise ControlError(
                ControlErrorCode.UNSAFE_CONDITIONS,
                "Rack navigation is blocked by an active Klipper bed mesh.",
            )
        if thermal_enabled is True:
            raise ControlError(
                ControlErrorCode.UNSAFE_CONDITIONS,
                "Rack navigation is blocked while Klipper z_thermal_adjust is enabled.",
            )
        if {"bed_tilt", "skew_correction"}.intersection(config.settings) or not all(
            isclose(machine, commanded, rel_tol=0, abs_tol=1e-6)
            for machine, commanded in zip(xyz[:3], gcode.position[:3], strict=True)
        ):
            raise ControlError(
                ControlErrorCode.UNSAFE_CONDITIONS,
                "Rack navigation is blocked by Klipper coordinate compensation or a position-frame mismatch.",
            )

    async def _read_status(self, *, include_motion: bool = False) -> HomingObservation:
        started_at = now()
        try:
            info = PrinterInfo.model_validate(await self._get("/printer/info"))
            if info.state != "ready":
                return HomingObservation(
                    DeviceStatus(
                        mode="live",
                        connected=True,
                        firmware_state=info.state,
                        observed_at=started_at if include_motion else now(),
                        detail="Firmware is not ready; position is unavailable.",
                    ),
                    stationary=None,
                )
            query = "/printer/objects/query?toolhead=homed_axes,position&print_stats=state"
            if include_motion:
                query += "&idle_timeout=state"
            payload = await self._get(query)
            if not isinstance(payload, dict):
                raise TypeError("Invalid status payload")
            raw_status = payload.get("status")
            status = ObjectStatus.model_validate(raw_status)
            xyz = status.toolhead.position
            axes = status.toolhead.homed_axes
            if len(xyz) < 3 or any(axis not in "xyz" for axis in axes):
                raise ValueError("Invalid position or homing data")
            homed = sorted(axis for axis in AXES if axis in axes)
            return HomingObservation(
                DeviceStatus(
                    mode="live",
                    connected=True,
                    firmware_state=info.state,
                    homed_axes=homed,
                    position=Position(x=xyz[0], y=xyz[1], z=xyz[2]),
                    job_state=status.print_stats.state,
                    observed_at=started_at if include_motion else now(),
                    detail="Controller-reported coordinates; not independently measured.",
                ),
                stationary=self._stationary(raw_status) if include_motion else None,
            )
        except (httpx.HTTPError, ValidationError, ValueError, TypeError) as exc:
            logger.warning("Telemetry unavailable: %s", type(exc).__name__)
            return HomingObservation(
                DeviceStatus(
                    mode="live",
                    connected=False,
                    observed_at=now(),
                    detail="Telemetry unavailable or invalid. Check the device connection.",
                ),
                stationary=None,
            )

    @staticmethod
    def _stationary(status: Any) -> bool | None:
        if not isinstance(status, dict) or not isinstance(idle := status.get("idle_timeout"), dict):
            return None
        state = idle.get("state")
        if state in ("Ready", "Idle"):
            return True
        if state == "Printing":
            return False
        return None
