import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager, suppress
from uuid import UUID, uuid4

from sqlalchemy import JSON
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Mapped, Session, mapped_column, sessionmaker

from app.database import Base, open_database
from app.devices.controller import MachineController
from app.devices.errors import ControlError, ControlErrorCode, MotionStopRequested
from app.devices.racks import RackPositionCalculator, RackStore
from app.devices.status import now
from app.rack_database import add_racks, create_rack_store
from app.schemas.automation import (
    AutomationPositions,
    AutomationStatus,
    AutomationStep,
    StartAutomation,
)
from app.schemas.homing import ErrorDetail
from app.schemas.navigation import (
    LowerToPositionRequest,
    MoveAboveRequest,
    RaiseToSafeHeightRequest,
)
from app.schemas.racks import RackTeachingMode
from app.schemas.tips import TipAttachmentState, TipTransferConfirmation
from app.tip_inventory import TipInventoryRow
from app.tip_transfer import TipAttachmentRow, TipTransfer

logger = logging.getLogger(__name__)


class AutomationJournal(Base):
    __tablename__ = "p1_automation_journal"

    mode: Mapped[str] = mapped_column(primary_key=True)
    snapshot: Mapped[dict[str, object]] = mapped_column(JSON)


def _conflict(message: str) -> ControlError:
    return ControlError(ControlErrorCode.AUTOMATION_CONFLICT, message)


async def _simulate_eject() -> None:
    pass


class P1Automation:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        controller: MachineController,
        racks: RackStore,
        calculator: RackPositionCalculator,
        transfer: TipTransfer,
        *,
        mode: RackTeachingMode,
        return_z_offset_mm: float,
    ) -> None:
        self._sessions = sessions
        self._controller = controller
        self._racks = racks
        self._calculator = calculator
        self._live_transfer = transfer
        self._mode = mode
        self._return_z_offset_mm = return_z_offset_mm
        self._task: asyncio.Task[None] | None = None
        self._decision: asyncio.Future[TipTransferConfirmation | None] | None = None
        self._status: AutomationStatus | None = None
        self._stop_requested = False

    @contextmanager
    def _transaction(self) -> Iterator[Session]:
        try:
            with self._sessions.begin() as session:
                yield session
        except SQLAlchemyError as exc:
            raise ControlError(
                ControlErrorCode.AUTOMATION_STORAGE_UNAVAILABLE,
                "Could not access the P1 automation journal.",
            ) from exc

    def recover_interrupted(self) -> None:
        with self._transaction() as session:
            record = session.get(AutomationJournal, self._mode)
            if record is None:
                return
            self._status = AutomationStatus.model_validate(record.snapshot)
        if self._status.state == "running":
            self._update(
                state="unresolved",
                error=ErrorDetail(
                    code=ControlErrorCode.UNKNOWN_OUTCOME,
                    message="P1 automation was interrupted. Inspect P1 and use the existing recovery controls.",
                ),
                motion_may_be_active=self._status.motion_may_be_active and self._mode == "live",
            )

    def _save(self, status: AutomationStatus) -> AutomationStatus:
        with self._transaction() as session:
            session.merge(
                AutomationJournal(mode=self._mode, snapshot=status.model_dump(mode="json"))
            )
        self._status = status
        return status

    def _update(self, **changes: object) -> AutomationStatus:
        assert self._status is not None
        status = self._status.model_copy(update=changes)
        status.waiting_for_confirmation = (
            status.state == "running"
            and not status.stop_requested
            and status.confirmation_operation_id is not None
        )
        return self._save(status)

    def status(self) -> AutomationStatus | None:
        return self._status

    async def start(self, request: StartAutomation) -> AutomationStatus:
        if not request.operator_confirmed:
            raise ControlError(
                ControlErrorCode.UNSAFE_CONDITIONS, "Confirm clearance for the entire P1 dry run."
            )
        if self._task is not None and not self._task.done():
            raise _conflict("A P1 automation run already owns the machine.")
        ready: asyncio.Future[AutomationStatus] = asyncio.get_running_loop().create_future()
        self._stop_requested = False
        self._task = asyncio.create_task(self._run(request, ready))
        return await asyncio.shield(ready)

    def _active(self, run_id: UUID) -> AutomationStatus:
        status = self._status
        if status is None or status.run_id != run_id or status.state != "running":
            raise _conflict("Reload the current P1 automation run.")
        return status

    def confirm(self, run_id: UUID, request: TipTransferConfirmation) -> AutomationStatus:
        status = self._active(run_id)
        if (
            self._stop_requested
            or status.confirmation_operation_id != request.operation_id
            or self._decision is None
            or self._decision.done()
        ):
            raise _conflict("Reload the P1 automation confirmation.")
        self._decision.set_result(request)
        return status

    def stop(self, run_id: UUID) -> AutomationStatus:
        self._active(run_id)
        self._stop_requested = True
        if self._decision is not None and not self._decision.done():
            self._decision.set_result(None)
        return self._update(stop_requested=True)

    async def close(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task

    def _checkpoint(self) -> None:
        if self._stop_requested:
            raise MotionStopRequested()

    @contextmanager
    def _transfer_for_run(self, position_id: str) -> Iterator[TipTransfer]:
        if self._mode == "live":
            yield self._live_transfer
            return
        # Simulation starts with one synthetic available tip. Its transaction never uses live rows.
        with open_database("sqlite://") as sessions:
            with sessions.begin() as session:
                Base.metadata.create_all(session.connection())
                add_racks(session, self._racks.list())
            with sessions.begin() as session:
                updated_at = now().replace(tzinfo=None)
                session.add(TipAttachmentRow(id=1, status="empty", updated_at=updated_at))
                session.add(
                    TipInventoryRow(
                        rack_id="TU",
                        position_id=position_id,
                        status="available",
                        updated_at=updated_at,
                    )
                )
            yield TipTransfer(
                sessions,
                self._controller,
                create_rack_store(sessions, mode="simulation"),
                self._calculator,
                mode="simulation",
                enabled=True,
                return_z_offset_mm=self._return_z_offset_mm,
                eject=_simulate_eject,
                isolated_simulation=True,
            )

    async def _run(self, request: StartAutomation, ready: asyncio.Future[AutomationStatus]) -> None:
        transfer: TipTransfer | None = None

        def check_attachment() -> None:
            assert transfer is not None
            transfer.require_confirmed_attachment()

        try:
            async with self._controller.reserve_automation(self._checkpoint, check_attachment):
                selections = {
                    "TU": (request.tu.position_id, request.tu.expected_revision),
                    "U": (request.u.position_id, request.u.expected_revision),
                    "Q": (request.q.position_id, request.q.expected_revision),
                }
                canonical = await self._controller.preflight_dry_run(
                    self._racks,
                    self._calculator,
                    selections,
                    return_z_offset_mm=self._return_z_offset_mm,
                )
                with self._transfer_for_run(canonical["TU"]) as transfer:
                    transfer.validate_pickup(canonical["TU"], request.tu.expected_revision)
                    positions = AutomationPositions(
                        tu=request.tu.model_copy(update={"position_id": canonical["TU"]}),
                        u=request.u.model_copy(update={"position_id": canonical["U"]}),
                        q=request.q.model_copy(update={"position_id": canonical["Q"]}),
                    )
                    ready.set_result(
                        self._save(
                            AutomationStatus(
                                run_id=uuid4(),
                                mode=self._mode,
                                positions=positions,
                            )
                        )
                    )
                    try:
                        await self._execute(transfer, positions)
                        self._update(state="completed", current_step=None)
                    except MotionStopRequested:
                        if transfer.state().status == "unresolved":
                            self._update(
                                state="unresolved",
                                motion_may_be_active=False,
                                error=ErrorDetail(
                                    code=ControlErrorCode.TIP_ATTACHMENT_CONFLICT,
                                    message="Stopped during a tip transfer. Inspect and reconcile the tip.",
                                ),
                            )
                        else:
                            self._update(state="stopped", motion_may_be_active=False)
                    except ControlError as exc:
                        uncertain_motion = exc.code == ControlErrorCode.UNKNOWN_OUTCOME
                        unresolved = uncertain_motion or transfer.state().status in {
                            "moving",
                            "unresolved",
                        }
                        self._update(
                            state="unresolved" if unresolved else "failed",
                            motion_may_be_active=uncertain_motion,
                            error=ErrorDetail(code=exc.code, message=str(exc)),
                        )
        except asyncio.CancelledError:
            if not ready.done():
                ready.cancel()
            else:
                self._record_interruption("P1 automation was interrupted during shutdown.")
            raise
        except Exception as exc:
            if not ready.done():
                ready.set_exception(exc)
            else:
                logger.exception("Could not complete the P1 automation run")
                self._record_interruption("P1 automation could not record a confirmed outcome.")

    def _record_interruption(self, message: str) -> None:
        try:
            self._update(
                state="unresolved",
                error=ErrorDetail(code=ControlErrorCode.UNKNOWN_OUTCOME, message=message),
            )
        except ControlError:
            logger.exception("Could not persist the interrupted P1 automation run")
            assert self._status is not None
            self._status = self._status.model_copy(
                update={
                    "state": "unresolved",
                    "waiting_for_confirmation": False,
                    "error": ErrorDetail(code=ControlErrorCode.UNKNOWN_OUTCOME, message=message),
                }
            )

    def _complete(self, step: AutomationStep) -> None:
        assert self._status is not None
        self._update(
            completed_steps=[*self._status.completed_steps, step],
            motion_may_be_active=False,
            confirmation_operation_id=None,
        )

    async def _motion[T](self, step: AutomationStep, execute: Callable[[], Awaitable[T]]) -> T:
        self._checkpoint()
        self._update(current_step=step, motion_may_be_active=True)
        result = await execute()
        self._complete(step)
        return result

    async def _confirm(
        self, transfer: TipTransfer, step: AutomationStep, tip: TipAttachmentState
    ) -> None:
        self._checkpoint()
        assert tip.operation_id is not None
        self._decision = asyncio.get_running_loop().create_future()
        try:
            self._update(current_step=step, confirmation_operation_id=tip.operation_id)
            decision = await self._decision
            self._checkpoint()
            assert decision is not None
            await transfer.confirm(decision)
            if not decision.successful:
                raise ControlError(
                    ControlErrorCode.TIP_ATTACHMENT_CONFLICT,
                    "The operator could not confirm the physical tip outcome.",
                )
            self._complete(step)
        finally:
            self._decision = None

    def _skip(self, step: AutomationStep) -> None:
        self._checkpoint()
        assert self._status is not None
        self._update(current_step=step, skipped_steps=[*self._status.skipped_steps, step])

    async def _execute(self, transfer: TipTransfer, positions: AutomationPositions) -> None:
        tip_request = MoveAboveRequest(
            expected_revision=positions.tu.expected_revision, operator_confirmed=True
        )
        tip = await self._motion(
            "pickup", lambda: transfer.pick_up_tip(positions.tu.position_id, tip_request)
        )
        await self._confirm(transfer, "confirm_attachment", tip)
        raise_request = RaiseToSafeHeightRequest(operator_confirmed=True)
        await self._motion(
            "retract_after_pickup", lambda: self._controller.raise_to_safe_height(raise_request)
        )
        await self._motion(
            "approach_sample",
            lambda: self._controller.move_to_sample(
                self._racks,
                self._calculator,
                positions.u.position_id,
                LowerToPositionRequest(
                    expected_revision=positions.u.expected_revision, operator_confirmed=True
                ),
            ),
        )
        self._skip("aspiration")
        await self._motion(
            "retract_after_sample", lambda: self._controller.raise_to_safe_height(raise_request)
        )
        await self._motion(
            "approach_cuvette",
            lambda: self._controller.move_to_cuvette(
                self._racks,
                self._calculator,
                positions.q.position_id,
                LowerToPositionRequest(
                    expected_revision=positions.q.expected_revision, operator_confirmed=True
                ),
            ),
        )
        self._skip("dispensing")
        await self._motion(
            "retract_after_cuvette", lambda: self._controller.raise_to_safe_height(raise_request)
        )
        tip = await self._motion("return_tip", lambda: transfer.return_tip(tip_request))
        await self._confirm(transfer, "confirm_return", tip)
