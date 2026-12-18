import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from uuid import UUID, uuid4

from sqlalchemy import CheckConstraint, ForeignKeyConstraint, String, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Mapped, Session, mapped_column, sessionmaker

from app.database import Base
from app.devices.controller import MachineController
from app.devices.errors import ControlError, ControlErrorCode
from app.devices.racks import (
    RackPositionCalculator,
    RackStore,
    rack_position_id,
    rack_position_indices,
)
from app.devices.status import now
from app.rack_database import RackRow
from app.schemas.navigation import MoveAboveRequest
from app.schemas.racks import RackTeachingMode
from app.schemas.tips import (
    TipAttachmentState,
    TipAttachmentStatus,
    TipOperation,
    TipReconciliation,
    TipStatus,
    TipTransferConfirmation,
)
from app.tip_inventory import TipInventoryRow

logger = logging.getLogger(__name__)


class TipAttachmentRow(Base):
    __tablename__ = "p1_tip_attachment"
    __table_args__ = (
        CheckConstraint("id = 1", name="ck_tip_attachment_singleton"),
        CheckConstraint(
            "status IN ('empty', 'moving', 'awaiting_confirmation', 'attached', 'unresolved')",
            name="ck_tip_attachment_status",
        ),
        CheckConstraint("rack_id IS NULL OR rack_id = 'TU'", name="ck_tip_attachment_rack"),
        ForeignKeyConstraint(
            ["rack_id", "position_id"],
            ["p1_tip_inventory.rack_id", "p1_tip_inventory.position_id"],
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    status: Mapped[TipAttachmentStatus] = mapped_column(String)
    rack_id: Mapped[str | None]
    position_id: Mapped[str | None]
    rack_revision: Mapped[int | None]
    operation: Mapped[TipOperation | None] = mapped_column(String)
    operation_id: Mapped[UUID | None]
    updated_at: Mapped[datetime]

    def as_state(self, mode: RackTeachingMode) -> TipAttachmentState:
        return TipAttachmentState(
            mode=mode,
            status=self.status,
            position_id=self.position_id,
            rack_revision=self.rack_revision,
            operation=self.operation,
            operation_id=self.operation_id,
            updated_at=self.updated_at.replace(tzinfo=UTC),
        )


def _conflict(message: str) -> ControlError:
    return ControlError(ControlErrorCode.TIP_ATTACHMENT_CONFLICT, message)


class TipTransfer:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        controller: MachineController,
        racks: RackStore,
        calculator: RackPositionCalculator,
        *,
        mode: RackTeachingMode,
        enabled: bool,
        return_z_offset_mm: float,
        eject: Callable[[], Awaitable[None]] | None,
        isolated_simulation: bool = False,
    ) -> None:
        self._sessions = sessions
        self._controller = controller
        self._racks = racks
        self._calculator = calculator
        self._mode = mode
        self._enabled = enabled
        self._return_z_offset_mm = return_z_offset_mm
        self._eject = eject
        self._isolated_simulation = isolated_simulation

    @contextmanager
    def _transaction(self) -> Iterator[Session]:
        try:
            with self._sessions.begin() as session:
                yield session
        except SQLAlchemyError:
            raise ControlError(
                ControlErrorCode.TIP_INVENTORY_UNAVAILABLE,
                "Could not access P1 tip attachment state.",
            ) from None

    def state(self) -> TipAttachmentState:
        if self._mode == "live" or self._isolated_simulation:
            with self._transaction() as session:
                row = session.get(TipAttachmentRow, 1)
                if row is not None:
                    return row.as_state(self._mode)
        return TipAttachmentState(mode=self._mode, status="unknown")

    def require_slot_editable(self, rack_id: str, position_id: str | None = None) -> None:
        if rack_id != "TU":
            return
        with self._transaction() as session:
            row = session.get(TipAttachmentRow, 1)
            if (
                row is not None
                and row.position_id is not None
                and (position_id is None or row.position_id == position_id.upper())
            ):
                raise _conflict("The original tip slot is reserved until the tip is resolved.")

    def require_motion_clear(self) -> None:
        if self.state().status in {"moving", "awaiting_confirmation", "unresolved"}:
            raise _conflict("Confirm or reconcile the P1 tip transfer before moving P1.")

    def require_confirmed_attachment(self) -> None:
        with self._transaction() as session:
            row = session.get(TipAttachmentRow, 1)
            if (
                row is None
                or row.status != "attached"
                or row.position_id is None
                or row.rack_revision is None
            ):
                raise _conflict(
                    "Confirm a pipette is attached before approaching a working position."
                )
            self._require_transfer_ready(session, "return", row.position_id, row.rack_revision)

    @staticmethod
    def _set_inventory(session: Session, row: TipAttachmentRow, status: TipStatus) -> None:
        record = session.get(TipInventoryRow, ("TU", row.position_id))
        if record is None:
            raise _conflict("The reserved TU inventory record is missing.")
        changed_at = now().replace(tzinfo=None)
        record.status = status
        record.updated_at = changed_at
        row.updated_at = changed_at

    def _mark_unresolved(self, session: Session, row: TipAttachmentRow) -> TipAttachmentState:
        self._set_inventory(session, row, "unknown")
        row.status = "unresolved"
        return row.as_state(self._mode)

    def recover_interrupted(self) -> None:
        if self._mode == "live":
            with self._transaction() as session:
                row = session.get(TipAttachmentRow, 1)
                if row is not None and row.status == "moving":
                    self._mark_unresolved(session, row)

    def _require_live(self) -> None:
        if self._mode != "live" and not self._isolated_simulation:
            raise ControlError(
                ControlErrorCode.CONTROL_DISABLED,
                "Physical tip inventory is read-only in simulation.",
            )

    @staticmethod
    def _require_transfer_ready(
        session: Session, operation: TipOperation, position_id: str, revision: int
    ) -> TipAttachmentRow:
        row = session.get(TipAttachmentRow, 1)
        expected = "empty" if operation == "pickup" else "attached"
        if row is None or row.status != expected:
            raise _conflict(f"Tip {operation} requires a confirmed {expected} attachment state.")
        rack = session.get(RackRow, "TU")
        if (
            rack is None
            or rack.revision != revision
            or (operation == "return" and row.rack_revision != revision)
        ):
            raise ControlError(
                ControlErrorCode.RACK_REVISION_CONFLICT, "The TU rack revision has changed."
            )
        slot = session.get(TipInventoryRow, ("TU", position_id))
        expected_tip = "available" if operation == "pickup" else "in_use"
        if slot is None or slot.status != expected_tip:
            raise _conflict(f"TU {position_id} must have inventory status {expected_tip}.")
        if (
            operation == "pickup"
            and session.scalar(
                select(TipInventoryRow.position_id)
                .where(TipInventoryRow.rack_id == "TU", TipInventoryRow.status == "in_use")
                .limit(1)
            )
            is not None
        ):
            raise _conflict("TU has an in-use tip. Reconcile the attachment before pickup.")
        return row

    async def pick_up_tip(self, position_id: str, request: MoveAboveRequest) -> TipAttachmentState:
        return await self._transfer("pickup", request, position_id=position_id)

    async def return_tip(self, request: MoveAboveRequest) -> TipAttachmentState:
        return await self._transfer("return", request)

    def _require_enabled(self) -> None:
        self._require_live()
        if not self._enabled or self._eject is None:
            raise ControlError(
                ControlErrorCode.CONTROL_DISABLED,
                "P1 tip transfer requires P1_TIP_TRANSFER_ENABLED.",
            )

    def validate_pickup(self, position_id: str, revision: int) -> None:
        self._require_enabled()
        with self._transaction() as session:
            self._require_transfer_ready(session, "pickup", position_id, revision)

    async def _transfer(
        self, operation: TipOperation, request: MoveAboveRequest, *, position_id: str | None = None
    ) -> TipAttachmentState:
        self._require_enabled()
        async with self._controller.reserve_rack_operation():
            if position_id is None:
                position_id = self.state().position_id
                if position_id is None:
                    raise _conflict("A confirmed attached tip is required for return.")
            rack = self._racks.get("TU")
            indices = rack_position_indices(position_id, rows=rack.rows, columns=rack.columns)
            slot = rack_position_id(*indices)
            with self._transaction() as session:
                self._require_transfer_ready(session, operation, slot, request.expected_revision)

            operation_id = uuid4()
            intent_written = False

            def record_intent() -> UUID:
                nonlocal intent_written
                with self._transaction() as session:
                    row = self._require_transfer_ready(
                        session, operation, slot, request.expected_revision
                    )
                    row.status = "moving"
                    row.rack_id = "TU"
                    row.position_id = slot
                    row.rack_revision = request.expected_revision
                    row.operation = operation
                    row.operation_id = operation_id
                    row.updated_at = now().replace(tzinfo=None)
                intent_written = True
                return operation_id

            try:
                await self._controller.execute_tip_transfer(
                    self._racks,
                    self._calculator,
                    slot,
                    request,
                    record_intent=record_intent,
                    return_z_offset_mm=self._return_z_offset_mm if operation == "return" else 0,
                    eject=self._eject if operation == "return" else None,
                )
                with self._transaction() as session:
                    row = self._require_operation(session, operation_id, "moving")
                    row.status = "awaiting_confirmation"
                    row.updated_at = now().replace(tzinfo=None)
                    return row.as_state(self._mode)
            except (Exception, asyncio.CancelledError):
                if intent_written:
                    try:
                        with self._transaction() as session:
                            row = self._require_operation(session, operation_id, "moving")
                            self._mark_unresolved(session, row)
                    except ControlError:
                        logger.exception(
                            "Could not record unresolved P1 tip transfer %s", operation_id
                        )
                raise

    @staticmethod
    def _require_operation(
        session: Session, operation_id: UUID, status: TipAttachmentStatus
    ) -> TipAttachmentRow:
        row = session.get(TipAttachmentRow, 1)
        if row is None or row.operation_id != operation_id or row.status != status:
            raise _conflict("Reload the tip attachment state and confirm the current operation.")
        return row

    def _resolve(self, session: Session, row: TipAttachmentRow, outcome: str) -> TipAttachmentState:
        if row.position_id is not None:
            status: TipStatus = (
                "in_use"
                if outcome == "attached"
                else "used"
                if outcome == "returned"
                else "unknown"
            )
            self._set_inventory(session, row, status)
        row.status = "attached" if outcome == "attached" else "empty"
        if row.status == "empty":
            row.rack_id = None
            row.position_id = None
            row.rack_revision = None
        row.operation = None
        row.operation_id = None
        row.updated_at = now().replace(tzinfo=None)
        return row.as_state(self._mode)

    async def confirm(self, request: TipTransferConfirmation) -> TipAttachmentState:
        self._require_live()
        async with self._controller.reserve_rack_operation():
            with self._transaction() as session:
                row = self._require_operation(
                    session, request.operation_id, "awaiting_confirmation"
                )
                if not request.successful:
                    return self._mark_unresolved(session, row)
                outcome = "attached" if row.operation == "pickup" else "returned"
                return self._resolve(session, row, outcome)

    async def reconcile(self, request: TipReconciliation) -> TipAttachmentState:
        self._require_live()
        if not request.operator_confirmed:
            raise ControlError(
                ControlErrorCode.INVALID_COMMAND, "Confirm the observed physical tip state."
            )
        async with self._controller.reserve_rack_operation():
            state = self.state()
            if request.operation_id != state.operation_id or state.status not in {
                "unknown",
                "unresolved",
                "moving",
            }:
                raise _conflict("Reload the tip attachment state before reconciling.")
            if state.position_id is None and request.outcome != "empty":
                raise _conflict(
                    "An original TU slot is required to reconcile an attached or returned tip."
                )
            await self._controller.reconcile_tip_motion(request.operation_id)
            with self._transaction() as session:
                row = session.get(TipAttachmentRow, 1)
                if row is None:
                    row = TipAttachmentRow(id=1)
                    # Previously untracked in-use records cannot establish a physical attachment.
                    records = session.scalars(
                        select(TipInventoryRow).where(
                            TipInventoryRow.rack_id == "TU", TipInventoryRow.status == "in_use"
                        )
                    )
                    for record in records:
                        record.status = "unknown"
                        record.updated_at = now().replace(tzinfo=None)
                    session.add(row)
                return self._resolve(session, row, request.outcome)
