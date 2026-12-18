import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager, suppress
from dataclasses import replace
from datetime import datetime, timedelta
from math import isclose, isfinite
from typing import Literal
from uuid import UUID, uuid4

from app.devices.commands import Command, HomingAxes, Stop
from app.devices.errors import ControlError, ControlErrorCode, MotionStopRequested
from app.devices.homing import HomingControl, HomingObservation
from app.devices.jog import JogControl, JogObservation
from app.devices.navigation import PIPETTE_TRANSFER_CLEARANCE_MM, PositionTravel, RackNavigation
from app.devices.racks import RackPositionCalculator, RackStore
from app.devices.safety import (
    OperationPlan,
    SafetyEvidence,
    TravelLimits,
    require_physical_safety,
    require_simulation_authorization,
    telemetry_is_fresh,
    validate_operation,
    validate_ready_telemetry,
    validate_telemetry,
)
from app.devices.state import MachineState, MachineStateTracker, observed_state
from app.devices.status import AXES, Device, DeviceStatus, Position, SimulatedDevice, now
from app.schemas.homing import (
    ControlStatus,
    HomingAccepted,
    HomingAvailability,
    HomingOperation,
    OperationReconciliation,
    OperationReconciliationRequest,
    OperationStatus,
)
from app.schemas.jog import JogAvailability, JogRequest, JogResult
from app.schemas.navigation import (
    LowerToPositionPreview,
    LowerToPositionRequest,
    LowerToPositionResult,
    MoveAbovePreview,
    MoveAboveRequest,
    MoveAboveResult,
    MoveToPositionPreview,
    MoveToPositionResult,
    RaiseToSafeHeightRequest,
    VerticalMovePreview,
    VerticalMoveResult,
)
from app.schemas.racks import RackConfiguration, RackPosition, RackToolheadCapture

logger = logging.getLogger(__name__)


class MachineController:
    def __init__(
        self,
        device: Device,
        *,
        mode: Literal["simulation", "live"],
        simulation_authorized: bool = False,
        max_telemetry_age: timedelta,
        evidence: SafetyEvidence | None = None,
        simulated_executor: Callable[[OperationPlan], Awaitable[None]] | None = None,
        homing_control: HomingControl | None = None,
        teaching_observation: Callable[[], Awaitable[HomingObservation]] | None = None,
        jog_control: JogControl | None = None,
        rack_navigation: RackNavigation | None = None,
        low_clearance_maintenance: bool = False,
        check_tip_motion: Callable[[], None] | None = None,
        working_height_revisions: Mapping[str, int | None] | None = None,
        check_working_tip: Callable[[], None] | None = None,
        simulated_working_tip_attached: bool = False,
        clock: Callable[[], datetime] = now,
    ) -> None:
        self._device = device
        self._mode = mode
        self._simulation_authorized = simulation_authorized
        self._max_telemetry_age = max_telemetry_age
        self._evidence = evidence if evidence is not None else SafetyEvidence()
        self._simulated_executor = simulated_executor
        self._homing_control = homing_control
        self._teaching_observation = teaching_observation
        self._jog_control = jog_control
        self._rack_navigation = rack_navigation
        self._low_clearance_maintenance = low_clearance_maintenance
        self._check_tip_motion = check_tip_motion
        self._working_height_revisions = working_height_revisions or {}
        self._check_working_tip = check_working_tip
        self._simulated_working_tip_attached = simulated_working_tip_attached
        self._clock = clock
        self._tracker = MachineStateTracker()
        self._operation_lock = asyncio.Lock()
        self._automation_owner: asyncio.Task[object] | None = None
        self._automation_checkpoint: Callable[[], None] | None = None
        self._automation_check_attachment: Callable[[], None] | None = None
        self._fault_code: ControlErrorCode | None = None
        self._homing_task: asyncio.Task[None] | None = None
        self._operations: dict[UUID, HomingOperation] = {}
        self._idempotency: dict[str, UUID] = {}
        self._jogs: dict[str, tuple[JogRequest, JogResult | None]] = {}

    @property
    def state(self) -> MachineState:
        return self._tracker.state

    @property
    def fault_code(self) -> ControlErrorCode | None:
        return self._fault_code

    def _is_fresh(self, status: DeviceStatus, at: datetime) -> bool:
        return telemetry_is_fresh(status, now=at, max_age=self._max_telemetry_age)

    def _observe(self, status: DeviceStatus) -> bool:
        fresh = self._is_fresh(status, self._clock())
        if status.mode == self._mode:
            self._tracker.observe(status, fresh=fresh)
            if self.state == MachineState.FAULT and self._fault_code is None:
                self._fault_code = ControlErrorCode.FIRMWARE_NOT_READY
        return fresh

    def _record_unknown_outcome(self) -> None:
        self._tracker.transition(MachineState.FAULT)
        self._fault_code = ControlErrorCode.UNKNOWN_OUTCOME

    def _require_operation_slot(self) -> None:
        if self._operation_lock.locked():
            raise ControlError(
                ControlErrorCode.CONCURRENT_OPERATION, "P1 is handling an operation."
            )

    def _owns_automation(self) -> bool:
        return (
            self._automation_owner is not None and asyncio.current_task() is self._automation_owner
        )

    @asynccontextmanager
    async def reserve_rack_operation(self) -> AsyncIterator[None]:
        if self._owns_automation():
            yield
            return
        self._require_operation_slot()
        async with self._operation_lock:
            yield

    @asynccontextmanager
    async def reserve_automation(
        self, checkpoint: Callable[[], None], check_attachment: Callable[[], None]
    ) -> AsyncIterator[None]:
        async with self.reserve_rack_operation():
            self._automation_owner = asyncio.current_task()
            self._automation_checkpoint = checkpoint
            self._automation_check_attachment = check_attachment
            try:
                yield
            finally:
                self._automation_owner = None
                self._automation_checkpoint = None
                self._automation_check_attachment = None

    def _motion_checkpoint(self) -> None:
        if self._automation_checkpoint is not None:
            self._automation_checkpoint()

    def _require_jog_authorization(self) -> None:
        self._require_motion_authorization(
            "jogging",
            live_available=self._jog_control is not None,
            disabled_message=(
                "Live jogging requires MACHINE_CONTROL_ENABLED, MANUAL_JOG_ENABLED, and "
                "configured XY and Z jog speeds."
            ),
        )

    def _require_motion_authorization(
        self, action: str, *, live_available: bool, disabled_message: str
    ) -> None:
        if self._check_tip_motion is not None:
            self._check_tip_motion()
        if self.fault_code == ControlErrorCode.UNKNOWN_OUTCOME:
            raise ControlError(
                ControlErrorCode.UNKNOWN_OUTCOME,
                f"Reconcile the previous P1 operation before {action}.",
            )
        if self.state in {MachineState.FAULT, MachineState.STOPPED}:
            raise ControlError(
                ControlErrorCode.INVALID_STATE, f"P1 cannot start {action} while {self.state}."
            )
        if self._mode == "simulation":
            require_simulation_authorization(self._mode, authorized=self._simulation_authorized)
            return
        homing = self._homing_control
        if homing is None or not homing.live_authorized or not live_available:
            raise ControlError(ControlErrorCode.CONTROL_DISABLED, disabled_message)
        if homing.inhibit is None:
            raise ControlError(
                ControlErrorCode.INHIBIT_UNAVAILABLE, "P1 operation storage is unavailable."
            )
        homing.inhibit.require_clear(action=action)

    async def _read_jog(self) -> JogObservation:
        if self._mode == "live" and self._jog_control is not None:
            return await self._jog_control.observe()
        return JogObservation(await self._device.status(), stationary=self._mode == "simulation")

    def _validate_motion(
        self, observation: JogObservation, *, require_stationary: bool = True
    ) -> Position:
        status = observation.telemetry
        validate_ready_telemetry(
            status, fresh=self._is_fresh(status, self._clock()), mode=self._mode
        )
        if status.job_state not in {"standby", "complete", "cancelled"}:
            raise ControlError(
                ControlErrorCode.INVALID_STATE, "P1 job state does not allow motion."
            )
        if not AXES.issubset(status.homed_axes):
            raise ControlError(ControlErrorCode.INVALID_STATE, "Home X, Y and Z before moving P1.")
        if require_stationary and observation.stationary is not True:
            raise ControlError(ControlErrorCode.INVALID_STATE, "Wait for P1 to become stationary.")
        if status.position is None:
            raise ControlError(
                ControlErrorCode.INVALID_TELEMETRY, "P1 coordinates are unavailable."
            )
        if self._mode == "live" and (
            observation.limits is None or not observation.limits.contains(status.position)
        ):
            raise ControlError(
                ControlErrorCode.UNSAFE_CONDITIONS, "P1 is outside its travel limits."
            )
        return status.position

    async def jog_availability(self) -> JogAvailability:
        reason = None
        try:
            self._require_operation_slot()
            self._require_jog_authorization()
            observation = await self._read_jog()
            self._require_operation_slot()
            self._require_jog_authorization()
            self._validate_motion(observation)
        except ControlError as exc:
            reason = str(exc)
        return JogAvailability(
            allowed=reason is None,
            reason=reason,
            operator_confirmation_required=self._mode == "live",
        )

    async def jog(self, request: JogRequest, *, idempotency_key: str) -> JogResult:
        previous = self._jogs.get(idempotency_key)
        if previous is not None:
            earlier, result = previous
            if earlier != request:
                raise ControlError(
                    ControlErrorCode.IDEMPOTENCY_CONFLICT, "This jog key was already used."
                )
            if result is None:
                raise ControlError(
                    ControlErrorCode.CONCURRENT_OPERATION,
                    "This jog has no confirmed result. Check P1 before issuing another command.",
                )
            return result

        self._require_operation_slot()
        async with self._operation_lock:
            self._require_jog_authorization()
            if self._mode == "live" and not request.operator_confirmed:
                raise ControlError(
                    ControlErrorCode.UNSAFE_CONDITIONS,
                    "Confirm the in-person path clearance check for this jog.",
                )
            before = await self._read_jog()
            start = self._validate_motion(before)
            target = Position.model_validate(
                {
                    **start.model_dump(),
                    request.axis: getattr(start, request.axis) + request.distance,
                }
            )
            if before.limits is not None and not before.limits.contains(target):
                raise ControlError(
                    ControlErrorCode.UNSAFE_CONDITIONS, "The jog exceeds P1 travel limits."
                )

            control = self._jog_control if self._mode == "live" else None
            executor = self._simulated_executor if self._mode == "simulation" else None
            if control is None and executor is None:
                raise ControlError(ControlErrorCode.CONTROL_DISABLED, "P1 jogging is unavailable.")
            minimum_z = None
            if (
                control is not None
                and not self._low_clearance_maintenance
                and (request.axis != "z" or request.distance < 0)
            ):
                minimum_z = control.safe_z
                if minimum_z is None or min(start.z, target.z) < minimum_z:
                    raise ControlError(
                        ControlErrorCode.UNSAFE_CONDITIONS,
                        "This jog requires a configured safe Z and a path at or above it. "
                        "Use Z+ to retract or enable supervised low-clearance maintenance.",
                    )
            async with self._track_movement("jog"):
                self._jogs[idempotency_key] = (request, None)
                if control is not None:
                    speed = control.z_speed if request.axis == "z" else control.xy_speed
                    await control.submit(request.axis, request.distance, speed)
                elif executor is not None:
                    await executor(OperationPlan(target=target))
                position, _ = await self._confirm_motion(
                    target, self._read_jog, tolerance=0.02, minimum_z=minimum_z
                )
            result = JogResult(mode=self._mode, position=position)
            self._jogs[idempotency_key] = (request, result)
            return result

    @asynccontextmanager
    async def _track_movement(
        self, operation: str, *, operation_id: UUID | None = None
    ) -> AsyncIterator[None]:
        homing = self._homing_control
        inhibit = homing.inhibit if self._mode == "live" and homing is not None else None
        if inhibit is not None:
            inhibit.arm(operation_id or uuid4())
        try:
            try:
                yield
            except MotionStopRequested:
                if inhibit is not None:
                    inhibit.clear_after_completion()
                raise
            if inhibit is not None:
                inhibit.clear_after_completion()
        except MotionStopRequested:
            raise
        except asyncio.CancelledError:
            self._record_unknown_outcome()
            raise
        except Exception as exc:  # noqa: BLE001
            self._record_unknown_outcome()
            logger.warning("P1 %s outcome unknown: %r", operation, exc)
            detail = f" {exc}" if isinstance(exc, ControlError) else ""
            raise ControlError(
                ControlErrorCode.UNKNOWN_OUTCOME,
                f"P1 {operation} outcome is unknown.{detail} Reconcile P1 before retrying.",
            ) from None

    async def _confirm_motion(
        self,
        target: Position,
        observe: Callable[[], Awaitable[JogObservation]],
        *,
        tolerance: float,
        minimum_z: float | None = None,
    ) -> tuple[Position, TravelLimits | None]:
        last_issue = "Stationary telemetry was not confirmed."
        try:
            async with asyncio.timeout(10):
                while True:
                    try:
                        observation = await observe()
                        position = self._validate_motion(observation, require_stationary=False)
                    except ControlError as exc:
                        if exc.code not in {
                            ControlErrorCode.DISCONNECTED,
                            ControlErrorCode.MOONRAKER_COMMUNICATION,
                            ControlErrorCode.STALE_TELEMETRY,
                        }:
                            raise
                        # The command was already acknowledged. Only retry reading telemetry.
                        last_issue = str(exc)
                    else:
                        if observation.stationary is True:
                            if minimum_z is not None and position.z < minimum_z:
                                raise ControlError(
                                    ControlErrorCode.UNKNOWN_OUTCOME,
                                    f"P1 stopped at Z {position.z:.9g} mm, below the required "
                                    f"clearance of {minimum_z:.9g} mm.",
                                )
                            if not all(
                                isclose(
                                    getattr(position, axis),
                                    getattr(target, axis),
                                    rel_tol=0,
                                    abs_tol=tolerance,
                                )
                                for axis in AXES
                            ):
                                raise ControlError(
                                    ControlErrorCode.UNKNOWN_OUTCOME,
                                    "P1 stopped outside the expected travel position.",
                                )
                            return position, observation.limits
                        last_issue = "Stationary telemetry was not confirmed."
                    await asyncio.sleep(0.15)
        except TimeoutError:
            raise ControlError(
                ControlErrorCode.UNKNOWN_OUTCOME, f"P1 motion verification timed out. {last_issue}"
            ) from None

    def _rack_navigation_controls(
        self,
    ) -> tuple[RackNavigation, Callable[[], Awaitable[JogObservation]]]:
        navigation = self._rack_navigation
        if navigation is None:
            raise ControlError(
                ControlErrorCode.CONTROL_DISABLED,
                "Rack navigation requires enablement, a safe Z height, both speeds, and a tolerance.",
            )
        self._require_motion_authorization(
            "rack navigation",
            live_available=navigation.submit is not None and navigation.observe is not None,
            disabled_message="Live rack navigation requires MACHINE_CONTROL_ENABLED.",
        )
        observe = navigation.observe if self._mode == "live" else self._read_jog
        if observe is None or (self._mode == "simulation" and self._simulated_executor is None):
            raise ControlError(
                ControlErrorCode.CONTROL_DISABLED, "P1 rack navigation is unavailable."
            )
        return navigation, observe

    def _navigation_rack_position(
        self,
        rack: RackConfiguration,
        calculator: RackPositionCalculator,
        position_id: str,
        *,
        expected_revision: int | None = None,
    ) -> RackPosition:
        if expected_revision is not None and rack.revision != expected_revision:
            raise ControlError(
                ControlErrorCode.RACK_REVISION_CONFLICT,
                "Reload the rack and confirm its current revision.",
            )
        if self._mode == "live" and rack.reference_mode != "live":
            raise ControlError(
                ControlErrorCode.RACK_UNTAUGHT,
                "Teach this rack with live machine coordinates before navigating.",
            )
        return calculator.calculate(rack, position_id)

    def _require_working_position(
        self,
        rack: RackConfiguration,
        target: Position,
        navigation: RackNavigation,
        *,
        require_attachment: bool = True,
    ) -> None:
        rack_type = {"U": "original_sample", "Q": "cuvette"}.get(rack.rack_id)
        if rack_type is None:
            return
        if self._low_clearance_maintenance:
            raise ControlError(
                ControlErrorCode.CONTROL_DISABLED,
                "U and Q working descents are disabled during low-clearance maintenance.",
            )
        if rack.rack_type != rack_type:
            raise ControlError(
                ControlErrorCode.INVALID_COMMAND, f"Rack {rack.rack_id} must have type {rack_type}."
            )
        if self._working_height_revisions.get(rack.rack_id) != rack.revision:
            raise ControlError(
                ControlErrorCode.UNVALIDATED_HARDWARE,
                f"Verify the working heights for rack {rack.rack_id} revision {rack.revision}.",
            )
        if navigation.safe_z - target.z <= navigation.tolerance:
            raise ControlError(
                ControlErrorCode.UNSAFE_CONDITIONS,
                "The working height must be below safe travel Z by more than the positioning tolerance.",
            )
        if not require_attachment:
            return
        if self._owns_automation() and self._automation_check_attachment is not None:
            self._automation_check_attachment()
            return
        if self._mode == "simulation":
            if not self._simulated_working_tip_attached:
                raise ControlError(
                    ControlErrorCode.TIP_ATTACHMENT_CONFLICT,
                    "A simulated attached pipette is required for working-position approach.",
                )
        elif self._check_working_tip is None:
            raise ControlError(
                ControlErrorCode.TIP_ATTACHMENT_CONFLICT, "P1 attachment state is unavailable."
            )
        else:
            self._check_working_tip()

    async def preview_move_above(
        self,
        store: RackStore,
        calculator: RackPositionCalculator,
        rack_id: str,
        position_id: str,
        *,
        safe_z_mm: float | None,
    ) -> MoveAbovePreview:
        rack = store.get(rack_id)
        try:
            self._require_operation_slot()
            navigation, observe = self._rack_navigation_controls()
            calculated = self._navigation_rack_position(rack, calculator, position_id)
            start, raised, target = await self._plan_rack_travel(
                navigation, calculated.coordinates, observe
            )
            self._require_operation_slot()
            self._rack_navigation_controls()
            current_rack = store.get(rack_id)
            if current_rack.revision != rack.revision:
                rack = current_rack
                raise ControlError(
                    ControlErrorCode.RACK_REVISION_CONFLICT,
                    "The rack changed during preview. Reload it and select the position again.",
                )
        except ControlError as exc:
            if exc.code == ControlErrorCode.INVALID_COMMAND:
                raise
            return MoveAbovePreview(
                rack_id=rack.rack_id,
                position_id=position_id.upper(),
                revision=rack.revision,
                mode=self._mode,
                allowed=False,
                reason=str(exc),
                reason_code=exc.code,
                safe_z_mm=safe_z_mm,
                current_position=None,
                target=None,
                lift_required=None,
            )
        return MoveAbovePreview(
            rack_id=calculated.rack_id,
            position_id=calculated.position_id,
            revision=calculated.revision,
            mode=self._mode,
            allowed=True,
            reason=None,
            reason_code=None,
            safe_z_mm=navigation.safe_z,
            current_position=start,
            target=target,
            lift_required=raised != start,
        )

    async def _plan_rack_travel(
        self,
        navigation: RackNavigation,
        coordinates: Position,
        observe: Callable[[], Awaitable[JogObservation]],
    ) -> tuple[Position, Position, Position]:
        before = await observe()
        start = self._validate_motion(before)
        raised, target = navigation.travel_targets(start, coordinates, before.limits)
        return start, raised, target

    async def move_above(
        self,
        store: RackStore,
        calculator: RackPositionCalculator,
        rack_id: str,
        position_id: str,
        request: MoveAboveRequest,
    ) -> MoveAboveResult:
        async with self.reserve_rack_operation():
            navigation, observe = self._rack_navigation_controls()
            if not request.operator_confirmed:
                raise ControlError(
                    ControlErrorCode.UNSAFE_CONDITIONS,
                    "Confirm clearance for the entire rack travel path.",
                )
            calculated = self._navigation_rack_position(
                store.get(rack_id),
                calculator,
                position_id,
                expected_revision=request.expected_revision,
            )

            start, raised, target = await self._plan_rack_travel(
                navigation, calculated.coordinates, observe
            )
            current = start
            if target != start or raised != start:
                async with self._track_movement("rack navigation"):
                    if raised != start:
                        await self._travel_segment(navigation, start, raised, navigation.z_speed)
                        current, limits = await self._confirm_motion(
                            raised,
                            observe,
                            tolerance=navigation.tolerance,
                            minimum_z=navigation.safe_z,
                        )
                        navigation.travel_targets(current, calculated.coordinates, limits)
                    if (current.x, current.y) != (target.x, target.y):
                        traverse = Position(x=target.x, y=target.y, z=current.z)
                        await self._travel_segment(
                            navigation, current, traverse, navigation.xy_speed
                        )
                        current, _ = await self._confirm_motion(
                            target,
                            observe,
                            tolerance=navigation.tolerance,
                            minimum_z=navigation.safe_z,
                        )
            return MoveAboveResult(
                rack_id=calculated.rack_id,
                position_id=calculated.position_id,
                revision=calculated.revision,
                mode=self._mode,
                target=target,
                position=current,
                completed_at=self._clock(),
            )

    async def preview_lower_to_position(
        self,
        store: RackStore,
        calculator: RackPositionCalculator,
        rack_id: str,
        position_id: str,
        *,
        safe_z_mm: float | None,
    ) -> LowerToPositionPreview:
        rack = store.get(rack_id)

        async def plan(
            navigation: RackNavigation, observe: Callable[[], Awaitable[JogObservation]]
        ) -> tuple[Position, Position]:
            calculated = self._navigation_rack_position(rack, calculator, position_id)
            self._require_working_position(rack, calculated.coordinates, navigation)
            travel = await self._plan_lower(navigation, calculated.coordinates, observe)
            if store.get(rack_id).revision != rack.revision:
                raise ControlError(
                    ControlErrorCode.RACK_REVISION_CONFLICT,
                    "The rack changed during preview. Reload it and select the position again.",
                )
            return travel

        preview = await self._preview_vertical_travel(plan, safe_z_mm)
        return LowerToPositionPreview(
            **preview.model_dump(),
            rack_id=rack.rack_id,
            position_id=position_id.upper(),
            revision=rack.revision,
        )

    async def preview_raise_to_safe_height(self, *, safe_z_mm: float | None) -> VerticalMovePreview:
        return await self._preview_vertical_travel(self._plan_raise, safe_z_mm)

    def _vertical_navigation_controls(
        self,
    ) -> tuple[RackNavigation, Callable[[], Awaitable[JogObservation]]]:
        navigation, observe = self._rack_navigation_controls()
        if self._mode == "live" and navigation.submit_vertical is None:
            raise ControlError(
                ControlErrorCode.CONTROL_DISABLED, "P1 vertical rack travel is unavailable."
            )
        return navigation, observe

    async def _preview_vertical_travel(
        self,
        plan: Callable[
            [RackNavigation, Callable[[], Awaitable[JogObservation]]],
            Awaitable[tuple[Position, Position]],
        ],
        safe_z_mm: float | None,
    ) -> VerticalMovePreview:
        try:
            self._require_operation_slot()
            navigation, observe = self._vertical_navigation_controls()
            start, target = await plan(navigation, observe)
            self._require_operation_slot()
            self._vertical_navigation_controls()
        except ControlError as exc:
            if exc.code == ControlErrorCode.INVALID_COMMAND:
                raise
            return VerticalMovePreview(
                mode=self._mode,
                allowed=False,
                reason=str(exc),
                reason_code=exc.code,
                safe_z_mm=safe_z_mm,
                current_position=None,
                target=None,
                movement_required=None,
            )
        return VerticalMovePreview(
            mode=self._mode,
            allowed=True,
            reason=None,
            reason_code=None,
            safe_z_mm=navigation.safe_z,
            current_position=start,
            target=target,
            movement_required=target != start,
        )

    async def preview_move_to_position(
        self,
        store: RackStore,
        calculator: RackPositionCalculator,
        rack_id: str,
        position_id: str,
        *,
        from_position_id: str | None,
        safe_z_mm: float | None,
    ) -> MoveToPositionPreview:
        rack = store.get(rack_id)
        travel_z_mm = None

        async def plan(
            navigation: RackNavigation, observe: Callable[[], Awaitable[JogObservation]]
        ) -> tuple[Position, Position]:
            nonlocal travel_z_mm
            destination = self._navigation_rack_position(rack, calculator, position_id)
            self._require_working_position(rack, destination.coordinates, navigation)
            source = self._position_travel_source(rack, calculator, from_position_id)
            travel = await self._plan_position_travel(
                navigation, destination.coordinates, source, observe
            )
            if store.get(rack_id).revision != rack.revision:
                raise ControlError(
                    ControlErrorCode.RACK_REVISION_CONFLICT,
                    "The rack changed during preview. Reload it and select the position again.",
                )
            travel_z_mm = travel.raised.z
            return travel.start, travel.final

        preview = await self._preview_vertical_travel(plan, safe_z_mm)
        return MoveToPositionPreview(
            **preview.model_dump(),
            rack_id=rack.rack_id,
            position_id=position_id.upper(),
            revision=rack.revision,
            travel_z_mm=travel_z_mm if preview.allowed else None,
        )

    def _position_travel_source(
        self,
        rack: RackConfiguration,
        calculator: RackPositionCalculator,
        from_position_id: str | None,
    ) -> Position | None:
        if from_position_id is None:
            return None
        if rack.rack_type != "pipette_tip":
            raise ControlError(
                ControlErrorCode.UNSAFE_CONDITIONS,
                "Local 10 mm clearance is available only within a pipette tip rack.",
            )
        return self._navigation_rack_position(rack, calculator, from_position_id).coordinates

    async def _plan_position_travel(
        self,
        navigation: RackNavigation,
        destination: Position,
        source: Position | None,
        observe: Callable[[], Awaitable[JogObservation]],
    ) -> PositionTravel:
        before = await observe()
        start = self._validate_motion(before)
        return self._position_travel(navigation, destination, source, start, before.limits)

    def _position_travel(
        self,
        navigation: RackNavigation,
        destination: Position,
        source: Position | None,
        start: Position,
        limits: TravelLimits | None,
    ) -> PositionTravel:
        navigation.vertical_target(start, start.z, limits)
        clearance = navigation
        if source is not None:
            if limits is not None and not limits.contains(source):
                raise ControlError(
                    ControlErrorCode.UNSAFE_CONDITIONS,
                    "The starting pipette position exceeds P1 travel limits.",
                )
            if not self._matches_xy(start, source, navigation.tolerance) or not isclose(
                start.z, source.z, rel_tol=0, abs_tol=navigation.tolerance
            ):
                raise ControlError(
                    ControlErrorCode.UNSAFE_CONDITIONS,
                    "P1 is no longer at the specified pipette position. Refresh the travel preview.",
                )
            clearance_z = max(start.z, source.z, destination.z) + PIPETTE_TRANSFER_CLEARANCE_MM
            clearance = replace(navigation, safe_z=clearance_z)
        raised, traverse = clearance.travel_targets(start, destination, limits)
        final = self._lower_target(clearance, traverse, destination, limits)
        return PositionTravel(start, raised, traverse, final)

    async def preflight_dry_run(
        self,
        store: RackStore,
        calculator: RackPositionCalculator,
        selections: Mapping[str, tuple[str, int]],
        *,
        return_z_offset_mm: float,
    ) -> dict[str, str]:
        navigation, observe = self._vertical_navigation_controls()
        observation = await observe()
        start = self._validate_motion(observation)
        canonical = {}
        tip = None
        for rack_id in ("TU", "U", "Q"):
            position_id, revision = selections[rack_id]
            rack = store.get(rack_id)
            if rack_id == "TU" and rack.rack_type != "pipette_tip":
                raise ControlError(
                    ControlErrorCode.INVALID_COMMAND, "TU must be a pipette tip rack."
                )
            if self._mode == "simulation" and rack.reference_mode != "simulation":
                raise ControlError(
                    ControlErrorCode.RACK_UNTAUGHT, "Teach dry-run racks in simulation."
                )
            point = self._navigation_rack_position(
                rack, calculator, position_id, expected_revision=revision
            )
            target = point.coordinates
            if rack_id == "TU":
                tip = target
                self._tip_height(navigation, tip, 0)
            else:
                self._require_working_position(rack, target, navigation, require_attachment=False)
            travel = self._position_travel(navigation, target, None, start, observation.limits)
            start = navigation.vertical_target(travel.final, navigation.safe_z, observation.limits)
            canonical[rack_id] = point.position_id
        assert tip is not None
        returned = self._position_travel(
            navigation,
            self._tip_height(navigation, tip, return_z_offset_mm),
            None,
            start,
            observation.limits,
        )
        navigation.vertical_target(returned.final, navigation.safe_z, observation.limits)
        return canonical

    async def move_to_position(
        self,
        store: RackStore,
        calculator: RackPositionCalculator,
        rack_id: str,
        position_id: str,
        request: LowerToPositionRequest,
        *,
        from_position_id: str | None = None,
    ) -> MoveToPositionResult:
        async with self.reserve_rack_operation():
            navigation, observe = self._vertical_navigation_controls()
            if not request.operator_confirmed:
                raise ControlError(
                    ControlErrorCode.UNSAFE_CONDITIONS,
                    "Confirm clearance for the entire lift, traverse, and descent.",
                )
            rack = store.get(rack_id)
            destination = self._navigation_rack_position(
                rack, calculator, position_id, expected_revision=request.expected_revision
            )
            self._require_working_position(rack, destination.coordinates, navigation)
            source = self._position_travel_source(rack, calculator, from_position_id)
            travel = await self._plan_position_travel(
                navigation, destination.coordinates, source, observe
            )
            target = travel.final
            position = travel.start
            moved = position != target
            if moved:
                async with self._track_movement("supervised rack travel"):
                    target, position = await self._travel_and_lower(
                        navigation, observe, travel, destination.coordinates
                    )
            return MoveToPositionResult(
                rack_id=rack.rack_id,
                position_id=destination.position_id,
                revision=rack.revision,
                mode=self._mode,
                target=target,
                position=position,
                moved=moved,
                completed_at=self._clock(),
                travel_z_mm=travel.raised.z,
            )

    async def move_to_sample(
        self,
        store: RackStore,
        calculator: RackPositionCalculator,
        position_id: str,
        request: LowerToPositionRequest,
    ) -> MoveToPositionResult:
        return await self.move_to_position(store, calculator, "U", position_id, request)

    async def move_to_cuvette(
        self,
        store: RackStore,
        calculator: RackPositionCalculator,
        position_id: str,
        request: LowerToPositionRequest,
    ) -> MoveToPositionResult:
        return await self.move_to_position(store, calculator, "Q", position_id, request)

    async def _travel_and_lower(
        self,
        navigation: RackNavigation,
        observe: Callable[[], Awaitable[JogObservation]],
        travel: PositionTravel,
        destination: Position,
    ) -> tuple[Position, Position]:
        clearance = replace(navigation, safe_z=travel.raised.z)
        position = travel.start
        limits = None
        if travel.raised.z > position.z:
            await self._travel_segment(navigation, position, travel.raised, navigation.z_speed)
            position, limits = await self._confirm_motion(
                travel.raised, observe, tolerance=navigation.tolerance, minimum_z=clearance.safe_z
            )
            clearance.travel_targets(position, destination, limits)
        if (position.x, position.y) != (travel.traverse.x, travel.traverse.y):
            traverse = Position(x=travel.traverse.x, y=travel.traverse.y, z=position.z)
            await self._travel_segment(navigation, position, traverse, navigation.xy_speed)
            position, limits = await self._confirm_motion(
                traverse, observe, tolerance=navigation.tolerance, minimum_z=clearance.safe_z
            )
        target = self._lower_target(clearance, position, destination, limits)
        position = await self._submit_vertical_and_confirm(
            navigation, observe, position, target, rack_position=destination
        )
        return target, position

    async def execute_tip_transfer(
        self,
        store: RackStore,
        calculator: RackPositionCalculator,
        position_id: str,
        request: MoveAboveRequest,
        *,
        record_intent: Callable[[], UUID],
        return_z_offset_mm: float = 0,
        eject: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        # The transfer service holds the P1 operation lock for preflight, motion and persistence.
        if self._mode != "live" and not self._owns_automation():
            raise ControlError(ControlErrorCode.CONTROL_DISABLED, "Tip transfer requires live P1.")
        if not request.operator_confirmed:
            raise ControlError(
                ControlErrorCode.UNSAFE_CONDITIONS, "Confirm clearance for the entire tip transfer."
            )
        navigation, observe = self._vertical_navigation_controls()
        rack = store.get("TU")
        if rack.rack_type != "pipette_tip":
            raise ControlError(ControlErrorCode.INVALID_COMMAND, "TU must be a pipette tip rack.")
        calculated = self._navigation_rack_position(
            rack, calculator, position_id, expected_revision=request.expected_revision
        )
        target = self._tip_height(navigation, calculated.coordinates, return_z_offset_mm)
        travel = await self._plan_position_travel(navigation, target, None, observe)
        self._motion_checkpoint()
        operation_id = record_intent()
        async with self._track_movement("tip transfer", operation_id=operation_id):
            lowered, _ = await self._travel_and_lower(navigation, observe, travel, target)
            if eject is not None:
                self._motion_checkpoint()
                await eject()
            current, limits = await self._confirm_motion(
                lowered, observe, tolerance=navigation.tolerance
            )
            retract = navigation.vertical_target(current, navigation.safe_z, limits)
            await self._submit_vertical_and_confirm(
                navigation,
                observe,
                current,
                retract,
                minimum_z=navigation.safe_z,
                rack_position=target,
            )

    @staticmethod
    def _tip_height(navigation: RackNavigation, xyz: Position, offset: float) -> Position:
        target_z = xyz.z + offset
        if not isfinite(target_z):
            raise ControlError(
                ControlErrorCode.UNSAFE_CONDITIONS, "The tip height is out of range."
            )
        if navigation.safe_z - target_z <= navigation.tolerance:
            raise ControlError(
                ControlErrorCode.UNSAFE_CONDITIONS,
                "The tip height must be below safe travel Z by more than the positioning tolerance.",
            )
        return Position(x=xyz.x, y=xyz.y, z=target_z)

    async def review_operation(
        self, confirmation: OperationReconciliationRequest | None = None
    ) -> OperationReconciliation:
        homing = self._homing_control
        observe = self._teaching_observation
        if self._mode != "live" or homing is None or homing.inhibit is None or observe is None:
            raise ControlError(
                ControlErrorCode.CONTROL_DISABLED, "P1 live recovery is unavailable."
            )
        if confirmation is not None and not confirmation.operator_confirmed:
            raise ControlError(
                ControlErrorCode.UNSAFE_CONDITIONS, "Confirm that you inspected the P1 in person."
            )
        async with self.reserve_rack_operation():
            if self.state == MachineState.STOPPED:
                raise ControlError(ControlErrorCode.INVALID_STATE, "P1 is stopped.")
            if self._check_tip_motion is not None:
                self._check_tip_motion()
            operation_id = homing.inhibit.pending_operation_id()
            if operation_id is None and self.fault_code == ControlErrorCode.UNKNOWN_OUTCOME:
                raise ControlError(
                    ControlErrorCode.INHIBIT_UNAVAILABLE,
                    "P1 could not identify the unresolved operation.",
                )
            if confirmation is not None and operation_id != confirmation.operation_id:
                raise ControlError(
                    ControlErrorCode.CONCURRENT_OPERATION,
                    "The unresolved P1 operation changed. Review it again before confirming.",
                )
            observation = await observe()
            status = observation.telemetry
            validate_ready_telemetry(
                status, fresh=self._is_fresh(status, self._clock()), mode=self._mode
            )
            if observation.stationary is not True or status.job_state not in {
                "standby",
                "complete",
                "cancelled",
            }:
                raise ControlError(
                    ControlErrorCode.INVALID_STATE, "P1 must be idle and stationary for recovery."
                )
            if status.position is None:
                raise ControlError(
                    ControlErrorCode.INVALID_TELEMETRY, "P1 coordinates are unavailable."
                )
            if confirmation is not None:
                if operation_id is not None:
                    if homing.inhibit.pending_operation_id() != operation_id:
                        raise ControlError(
                            ControlErrorCode.CONCURRENT_OPERATION,
                            "The unresolved P1 operation changed. Review it again before confirming.",
                        )
                    homing.inhibit.clear_after_completion()
                    if self._fault_code == ControlErrorCode.UNKNOWN_OUTCOME:
                        self._tracker = MachineStateTracker()
                        self._fault_code = None
                        self._observe(status)
                    logger.info(
                        "Operator reconciled P1 operation %s at %s", operation_id, status.position
                    )
                operation_id = None
            return OperationReconciliation(
                operation_id=operation_id, position=status.position, observed_at=status.observed_at
            )

    async def reconcile_tip_motion(self, operation_id: UUID | None) -> None:
        homing = self._homing_control
        observe = self._teaching_observation
        if self._mode != "live" or homing is None or homing.inhibit is None or observe is None:
            raise ControlError(
                ControlErrorCode.CONTROL_DISABLED, "Tip reconciliation requires live P1."
            )
        observation = await observe()
        status = observation.telemetry
        validate_ready_telemetry(
            status, fresh=self._is_fresh(status, self._clock()), mode=self._mode
        )
        if observation.stationary is not True or status.job_state not in {
            "standby",
            "complete",
            "cancelled",
        }:
            raise ControlError(
                ControlErrorCode.INVALID_STATE, "P1 must be idle and stationary to reconcile a tip."
            )
        homing.inhibit.reconcile_tip_transfer(operation_id)
        if operation_id is not None and self._fault_code == ControlErrorCode.UNKNOWN_OUTCOME:
            self._tracker = MachineStateTracker()
            self._fault_code = None
            self._observe(status)

    async def lower_to_position(
        self,
        store: RackStore,
        calculator: RackPositionCalculator,
        rack_id: str,
        position_id: str,
        request: LowerToPositionRequest,
    ) -> LowerToPositionResult:
        async with self.reserve_rack_operation():
            navigation, observe = self._vertical_navigation_controls()
            self._require_vertical_clearance(request.operator_confirmed)
            configuration = store.get(rack_id)
            rack = self._navigation_rack_position(
                configuration,
                calculator,
                position_id,
                expected_revision=request.expected_revision,
            )
            self._require_working_position(configuration, rack.coordinates, navigation)
            start, target = await self._plan_lower(navigation, rack.coordinates, observe)
            position = await self._execute_vertical_travel(
                navigation, observe, start, target, rack_position=rack.coordinates
            )
            return LowerToPositionResult(
                rack_id=rack.rack_id,
                position_id=rack.position_id,
                revision=rack.revision,
                mode=self._mode,
                target=target,
                position=position,
                moved=True,
                completed_at=self._clock(),
            )

    async def _plan_lower(
        self,
        navigation: RackNavigation,
        rack: Position,
        observe: Callable[[], Awaitable[JogObservation]],
    ) -> tuple[Position, Position]:
        before = await observe()
        start = self._validate_motion(before)
        return start, self._lower_target(navigation, start, rack, before.limits)

    def _lower_target(
        self,
        navigation: RackNavigation,
        start: Position,
        rack: Position,
        limits: TravelLimits | None,
    ) -> Position:
        if not self._matches_xy(start, rack, navigation.tolerance):
            raise ControlError(
                ControlErrorCode.UNSAFE_CONDITIONS,
                "P1 must be directly above the selected rack position before lowering.",
            )
        if start.z < navigation.safe_z:
            raise ControlError(
                ControlErrorCode.UNSAFE_CONDITIONS,
                "Raise P1 to the configured safe travel height before lowering.",
            )
        if rack.z >= navigation.safe_z:
            raise ControlError(
                ControlErrorCode.UNSAFE_CONDITIONS,
                "The taught rack Z must be below the configured safe travel height.",
            )
        if limits is not None and not limits.contains(rack):
            raise ControlError(
                ControlErrorCode.UNSAFE_CONDITIONS,
                "The taught rack position exceeds P1 travel limits.",
            )
        return navigation.vertical_target(start, rack.z, limits)

    async def _plan_raise(
        self, navigation: RackNavigation, observe: Callable[[], Awaitable[JogObservation]]
    ) -> tuple[Position, Position]:
        before = await observe()
        start = self._validate_motion(before)
        return start, navigation.vertical_target(
            start, max(start.z, navigation.safe_z), before.limits
        )

    async def raise_to_safe_height(self, request: RaiseToSafeHeightRequest) -> VerticalMoveResult:
        async with self.reserve_rack_operation():
            navigation, observe = self._vertical_navigation_controls()
            self._require_vertical_clearance(request.operator_confirmed)
            start, target = await self._plan_raise(navigation, observe)
            moved = target.z > start.z
            position = start
            if moved:
                position = await self._execute_vertical_travel(
                    navigation, observe, start, target, minimum_z=navigation.safe_z
                )
            return VerticalMoveResult(
                mode=self._mode,
                target=target,
                position=position,
                moved=moved,
                completed_at=self._clock(),
            )

    @staticmethod
    def _require_vertical_clearance(confirmed: bool) -> None:
        if not confirmed:
            raise ControlError(
                ControlErrorCode.UNSAFE_CONDITIONS,
                "Confirm clearance for the entire vertical path.",
            )

    @staticmethod
    def _matches_xy(position: Position, rack: Position, tolerance: float) -> bool:
        return isclose(position.x, rack.x, rel_tol=0, abs_tol=tolerance) and isclose(
            position.y, rack.y, rel_tol=0, abs_tol=tolerance
        )

    async def _execute_vertical_travel(
        self,
        navigation: RackNavigation,
        observe: Callable[[], Awaitable[JogObservation]],
        start: Position,
        target: Position,
        *,
        minimum_z: float | None = None,
        rack_position: Position | None = None,
    ) -> Position:
        async with self._track_movement("vertical rack travel"):
            return await self._submit_vertical_and_confirm(
                navigation, observe, start, target, minimum_z=minimum_z, rack_position=rack_position
            )

    async def _submit_vertical_and_confirm(
        self,
        navigation: RackNavigation,
        observe: Callable[[], Awaitable[JogObservation]],
        start: Position,
        target: Position,
        *,
        minimum_z: float | None = None,
        rack_position: Position | None = None,
    ) -> Position:
        self._motion_checkpoint()
        if self._mode == "live" and navigation.submit_vertical is not None:
            await navigation.submit_vertical(target.z - start.z, navigation.z_speed)
        elif self._mode == "simulation" and self._simulated_executor is not None:
            await self._simulated_executor(OperationPlan(target=target))
        else:
            raise ControlError(
                ControlErrorCode.CONTROL_DISABLED, "P1 vertical rack travel is unavailable."
            )
        position, _ = await self._confirm_motion(
            target, observe, tolerance=navigation.tolerance, minimum_z=minimum_z
        )
        if rack_position is not None and not self._matches_xy(
            position, rack_position, navigation.tolerance
        ):
            raise ControlError(
                ControlErrorCode.UNKNOWN_OUTCOME,
                "P1 finished outside the selected rack XY tolerance.",
            )
        return position

    async def _travel_segment(
        self, navigation: RackNavigation, start: Position, target: Position, speed: float
    ) -> None:
        self._motion_checkpoint()
        if self._mode == "live" and navigation.submit is not None:
            await navigation.submit(
                Position(x=target.x - start.x, y=target.y - start.y, z=target.z - start.z),
                speed,
            )
        elif self._mode == "simulation" and self._simulated_executor is not None:
            await self._simulated_executor(OperationPlan(target=target))
        else:
            raise ControlError(
                ControlErrorCode.CONTROL_DISABLED, "P1 rack navigation is unavailable."
            )

    async def capture_rack_toolhead(self) -> RackToolheadCapture:
        async with self.reserve_rack_operation():
            if self.fault_code == ControlErrorCode.UNKNOWN_OUTCOME:
                raise ControlError(
                    ControlErrorCode.UNKNOWN_OUTCOME,
                    "P1 requires operator reconciliation before rack capture.",
                )
            if self._mode == "simulation":
                observation = HomingObservation(await self._device.status(), stationary=True)
            else:
                control = self._homing_control
                if control is not None and control.inhibit is not None:
                    control.inhibit.require_clear(action="rack capture")
                if self._teaching_observation is None:
                    raise ControlError(
                        ControlErrorCode.INVALID_TELEMETRY, "P1 teaching telemetry is unavailable."
                    )
                observation = await self._teaching_observation()
            status = observation.telemetry
            validate_ready_telemetry(
                status, fresh=self._is_fresh(status, self._clock()), mode=self._mode
            )
            if status.job_state not in {"standby", "complete", "cancelled", "error"}:
                raise ControlError(
                    ControlErrorCode.INVALID_STATE, "P1 must have no active or paused job."
                )
            if not AXES.issubset(status.homed_axes):
                raise ControlError(
                    ControlErrorCode.INVALID_STATE,
                    "P1 must have X, Y and Z homed for rack capture.",
                )
            if observation.stationary is not True:
                raise ControlError(
                    ControlErrorCode.INVALID_STATE, "P1 must be stationary for rack capture."
                )
            if status.position is None:
                raise ControlError(
                    ControlErrorCode.INVALID_TELEMETRY, "P1 toolhead coordinates are unavailable."
                )
            return RackToolheadCapture(
                mode=self._mode,
                coordinate_frame=(
                    "klipper_machine" if self._mode == "live" else "simulated_machine"
                ),
                coordinates=status.position,
                homed_axes=status.homed_axes,
                captured_at=status.observed_at,
                job_state=status.job_state,
            )

    def _require_homing_authorization(self, axes: HomingAxes) -> HomingControl:
        if self._check_tip_motion is not None:
            self._check_tip_motion()
        if self.fault_code == ControlErrorCode.UNKNOWN_OUTCOME:
            raise ControlError(
                ControlErrorCode.UNKNOWN_OUTCOME,
                "P1 requires operator reconciliation before homing.",
            )
        if self.state in {MachineState.FAULT, MachineState.STOPPED}:
            raise ControlError(
                ControlErrorCode.INVALID_STATE, f"P1 cannot home while {self.state.value}."
            )

        control = self._homing_control
        if control is None:
            raise ControlError(ControlErrorCode.CONTROL_DISABLED, "P1 homing is disabled.")
        if self._mode == "simulation":
            require_simulation_authorization(self._mode, authorized=self._simulation_authorized)
        else:
            if not control.live_authorized:
                raise ControlError(
                    ControlErrorCode.CONTROL_DISABLED,
                    "Physical control is disabled by the backend (MACHINE_CONTROL_ENABLED).",
                )
            if control.inhibit is None:
                raise ControlError(
                    ControlErrorCode.INHIBIT_UNAVAILABLE,
                    "P1 homing inhibit storage is unavailable.",
                )
            control.inhibit.require_clear()
            if axes not in control.validated_requests:
                raise ControlError(
                    ControlErrorCode.UNVALIDATED_HARDWARE,
                    "The requested physical homing procedure has not been validated.",
                )
            if control.physical_safety is None and not control.manual_safety_check:
                raise ControlError(
                    ControlErrorCode.UNSAFE_CONDITIONS,
                    "The backend has no physical safety integration for live homing.",
                )
        return control

    async def _read_homing(self) -> HomingObservation:
        if self._homing_control is not None and self._homing_control.observe is not None:
            return await self._homing_control.observe()
        return HomingObservation(await self._device.status(), stationary=self._mode == "simulation")

    def _validate_homing(
        self, axes: HomingAxes, observation: HomingObservation, control: HomingControl
    ) -> None:
        status = observation.telemetry
        validate_telemetry(status, fresh=self._is_fresh(status, self._clock()), mode=self._mode)
        if observation.stationary is not True:
            raise ControlError(
                ControlErrorCode.INVALID_STATE, "P1 stationary state is unconfirmed."
            )
        if self._mode == "live" and control.physical_safety is not None:
            try:
                confirmed = control.physical_safety(axes, status)
            except Exception:  # noqa: BLE001
                confirmed = None
                logger.warning("P1 physical safety evidence unavailable")
            require_physical_safety(confirmed)

    async def control_status(self) -> ControlStatus:
        availability: dict[HomingAxes, HomingAvailability] = {}
        candidates: list[HomingAxes] = []
        for axes in HomingAxes:
            try:
                self._require_operation_slot()
                self._require_homing_authorization(axes)
                candidates.append(axes)
            except ControlError as exc:
                availability[axes] = HomingAvailability(allowed=False, reason=str(exc))

        if candidates:
            observation = await self._read_homing()
            # A POST can reserve the controller while this diagnostic read is in flight.
            if not self._operation_lock.locked():
                self._observe(observation.telemetry)
            for axes in candidates:
                try:
                    self._require_operation_slot()
                    control = self._require_homing_authorization(axes)
                    self._validate_homing(axes, observation, control)
                except ControlError as exc:
                    availability[axes] = HomingAvailability(allowed=False, reason=str(exc))
                else:
                    availability[axes] = HomingAvailability(allowed=True)

        return ControlStatus(
            machine_control_enabled=(
                self._mode == "live"
                and self._homing_control is not None
                and self._homing_control.live_authorized
            ),
            operator_confirmation_required=(
                self._mode == "live"
                and self._homing_control is not None
                and self._homing_control.manual_safety_check
            ),
            operation_in_progress=self._operation_lock.locked(),
            homing=availability,
        )

    def operation(self, operation_id: UUID) -> HomingOperation:
        if operation_id not in self._operations:
            raise ControlError(ControlErrorCode.OPERATION_NOT_FOUND, "P1 operation was not found.")
        return self._operations[operation_id]

    async def start_homing(
        self, axes: HomingAxes, *, idempotency_key: str | None, operator_confirmed: bool = False
    ) -> HomingAccepted:
        if idempotency_key is not None and idempotency_key in self._idempotency:
            previous = self.operation(self._idempotency[idempotency_key])
            if previous.axes != axes:
                raise ControlError(
                    ControlErrorCode.IDEMPOTENCY_CONFLICT,
                    "This idempotency key was used for a different homing request.",
                )
            return HomingAccepted(operation_id=previous.operation_id, axes=axes)

        self._require_operation_slot()
        await self._operation_lock.acquire()
        handed_off = False
        try:
            control = self._require_homing_authorization(axes)
            if self._mode == "live" and control.manual_safety_check and not operator_confirmed:
                raise ControlError(
                    ControlErrorCode.UNSAFE_CONDITIONS,
                    "Confirm the in-person safety check for this homing request.",
                )
            observation = await self._read_homing()
            self._observe(observation.telemetry)
            self._validate_homing(axes, observation, control)
            operation_id = uuid4()
            self._operations[operation_id] = HomingOperation(
                operation_id=operation_id,
                axes=axes,
                status=OperationStatus.ACCEPTED,
                accepted_at=self._clock(),
                message="Homing request accepted",
            )
            if idempotency_key is not None:
                self._idempotency[idempotency_key] = operation_id
            self._homing_task = asyncio.create_task(
                self._run_homing(operation_id, axes, observation)
            )
            handed_off = True
            return HomingAccepted(operation_id=operation_id, axes=axes)
        finally:
            if not handed_off:
                self._operation_lock.release()

    async def _run_homing(
        self, operation_id: UUID, axes: HomingAxes, before: HomingObservation
    ) -> None:
        dispatched = False
        try:
            control = self._require_homing_authorization(axes)
            self._validate_homing(axes, before, control)
            inhibit = control.inhibit if self._mode == "live" else None
            if inhibit is not None:
                inhibit.arm(operation_id)
            self._tracker.transition(MachineState.HOMING)
            self._operations[operation_id] = self.operation(operation_id).model_copy(
                update={
                    "status": OperationStatus.RUNNING,
                    "started_at": self._clock(),
                    "message": "Homing in progress",
                }
            )
            dispatched = True
            async with asyncio.timeout(control.timeout):
                await control.submit(axes)
                after = await self._await_homing_telemetry(self._clock())
                if not axes.expected_axes.issubset(after.homed_axes):
                    raise ControlError(
                        ControlErrorCode.HOMING_FAILED,
                        "P1 telemetry did not report the expected homed axes.",
                    )
            self._tracker.transition(observed_state(after, fresh=True))
            if inhibit is not None:
                inhibit.clear_after_completion()
            self._finish_homing(operation_id, OperationStatus.COMPLETED, "Homing completed")
        except TimeoutError:
            self._finish_homing_error(
                operation_id, dispatched, ControlErrorCode.HOMING_TIMEOUT, "P1 homing timed out."
            )
        except ControlError as exc:
            self._finish_homing_error(operation_id, dispatched, exc.code, str(exc))
        except asyncio.CancelledError:
            self._finish_homing_error(
                operation_id,
                dispatched,
                ControlErrorCode.UNKNOWN_OUTCOME,
                "P1 homing was cancelled.",
            )
            raise
        except Exception:  # noqa: BLE001
            self._finish_homing_error(
                operation_id,
                dispatched,
                ControlErrorCode.UNKNOWN_OUTCOME,
                "P1 homing was interrupted.",
            )
        finally:
            self._operation_lock.release()

    async def _await_homing_telemetry(self, acknowledged_at: datetime) -> DeviceStatus:
        while True:
            observation = await self._read_homing()
            status = observation.telemetry
            validate_telemetry(status, fresh=self._is_fresh(status, self._clock()), mode=self._mode)
            if status.observed_at < acknowledged_at:
                raise ControlError(
                    ControlErrorCode.STALE_TELEMETRY,
                    "P1 telemetry predates the homing acknowledgement.",
                )
            if observation.stationary is True:
                return status
            if observation.stationary is None:
                raise ControlError(
                    ControlErrorCode.INVALID_STATE, "P1 stationary state is unconfirmed."
                )
            await asyncio.sleep(0.15)

    def _finish_homing_error(
        self, operation_id: UUID, dispatched: bool, code: ControlErrorCode, message: str
    ) -> None:
        outcome = OperationStatus.FAILED
        if dispatched:
            if code == ControlErrorCode.HOMING_FAILED:
                self._tracker.transition(MachineState.FAULT)
                self._fault_code = code
                message = f"{message} Reconcile P1 before retrying."
            else:
                self._record_unknown_outcome()
                outcome = OperationStatus.UNKNOWN
                message = f"{message} Outcome unknown. Reconcile P1 before retrying."
        logger.warning("P1 homing %s: %s (%s)", operation_id, outcome.value, code.value)
        self._finish_homing(operation_id, outcome, message, error_code=code)

    def _finish_homing(
        self,
        operation_id: UUID,
        status: OperationStatus,
        message: str,
        *,
        error_code: ControlErrorCode | None = None,
    ) -> None:
        self._operations[operation_id] = self.operation(operation_id).model_copy(
            update={
                "status": status,
                "finished_at": self._clock(),
                "message": message,
                "error_code": error_code,
            }
        )

    async def close(self) -> None:
        if self._homing_task is not None and not self._homing_task.done():
            self._homing_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._homing_task

    async def execute(self, command: Command) -> MachineState:
        try:
            return await self._execute(command)
        except ControlError as exc:
            logger.warning("P1 operation rejected or failed: %s", exc.code.value)
            raise

    async def _execute(self, command: Command) -> MachineState:
        require_simulation_authorization(self._mode, authorized=self._simulation_authorized)
        self._require_operation_slot()

        async with self._operation_lock:
            if isinstance(command, Stop):
                self._tracker.transition(MachineState.STOPPED)
                return self.state

            executor = self._simulated_executor
            if executor is None:
                raise ControlError(ControlErrorCode.CONTROL_DISABLED, "No simulator is configured.")

            status = await self._device.status()
            fresh = self._observe(status)
            plan = validate_operation(
                command, status, state=self.state, fresh=fresh, evidence=self._evidence
            )
            started_at = self._clock()
            if not self._is_fresh(status, started_at):
                self._tracker.observe(status, fresh=False)
                validate_telemetry(status, fresh=False)

            self._tracker.transition(MachineState.HOMING if plan.homing_axes else MachineState.BUSY)
            try:
                await executor(plan)
                after = await self._device.status()
                validate_telemetry(after, fresh=self._is_fresh(after, self._clock()))
                if (
                    after.observed_at < started_at
                    or not plan.homing_axes.issubset(after.homed_axes)
                    or (plan.target is not None and plan.target != after.position)
                ):
                    raise ControlError(
                        ControlErrorCode.UNKNOWN_OUTCOME, "P1 telemetry did not confirm the result."
                    )
                self._tracker.transition(observed_state(after, fresh=True))
            except asyncio.CancelledError:
                self._record_unknown_outcome()
                logger.warning("P1 operation cancelled: %s", ControlErrorCode.UNKNOWN_OUTCOME.value)
                raise
            # Any failure after dispatch leaves the outcome unconfirmed.
            except Exception:  # noqa: BLE001
                self._record_unknown_outcome()
                raise ControlError(
                    ControlErrorCode.UNKNOWN_OUTCOME, "P1 operation completion is unconfirmed."
                ) from None
            return self.state


class SimulatedExecutor:
    def __init__(self, device: SimulatedDevice) -> None:
        self._device = device

    async def __call__(self, plan: OperationPlan) -> None:
        self._device.apply_simulated_operation(position=plan.target, homed_axes=plan.homing_axes)

    async def home(self, axes: HomingAxes) -> None:
        await asyncio.sleep(0.2)
        await self(OperationPlan(homing_axes=axes.expected_axes))
