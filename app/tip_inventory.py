from datetime import UTC, datetime

from sqlalchemy import CheckConstraint, ForeignKey, String, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Mapped, Session, lazyload, mapped_column, sessionmaker

from app.database import Base
from app.devices.errors import ControlError, ControlErrorCode
from app.devices.racks import rack_position_id, rack_position_indices
from app.devices.status import now
from app.rack_database import RackRow
from app.schemas.tips import (
    TipInventoryPosition,
    TipInventorySnapshot,
    TipInventoryUpdate,
    TipStatus,
)


class TipInventoryRow(Base):
    __tablename__ = "p1_tip_inventory"
    __table_args__ = (
        CheckConstraint(
            "status IN ('available', 'in_use', 'used', 'empty', 'unknown')",
            name="ck_tip_inventory_status",
        ),
    )

    rack_id: Mapped[str] = mapped_column(
        ForeignKey("p1_racks.rack_id", ondelete="RESTRICT"), primary_key=True
    )
    position_id: Mapped[str] = mapped_column(primary_key=True)
    status: Mapped[TipStatus] = mapped_column(String)
    updated_at: Mapped[datetime]

    def as_position(self) -> TipInventoryPosition:
        # SQLite stores a naive datetime. All inventory timestamps are written in UTC.
        return TipInventoryPosition(
            rack_id=self.rack_id,
            position_id=self.position_id,
            status=self.status,
            updated_at=self.updated_at.replace(tzinfo=UTC),
        )


class TipInventory:
    def __init__(self, sessions: sessionmaker[Session]) -> None:
        self._sessions = sessions

    @staticmethod
    def _rack(session: Session, rack_id: str) -> RackRow:
        rack = session.get(RackRow, rack_id, options=[lazyload(RackRow.references)])
        if rack is None:
            raise ControlError(ControlErrorCode.RACK_NOT_FOUND, "P1 rack was not found.")
        if rack.rack_type != "pipette_tip":
            raise ControlError(
                ControlErrorCode.INVALID_COMMAND, "Tip inventory requires a P1 pipette tip rack."
            )
        return rack

    def list(self, rack_id: str) -> TipInventorySnapshot:
        try:
            with self._sessions() as session:
                rack = self._rack(session, rack_id)
                records = session.scalars(
                    select(TipInventoryRow)
                    .where(TipInventoryRow.rack_id == rack_id)
                    .order_by(TipInventoryRow.position_id)
                )
                recorded = {record.position_id: record.as_position() for record in records}
                positions = []
                for row in range(rack.rows):
                    for column in range(rack.columns):
                        position_id = rack_position_id(row, column)
                        position = recorded.pop(position_id, None)
                        positions.append(
                            position
                            or TipInventoryPosition(
                                rack_id=rack_id,
                                position_id=position_id,
                                status="unknown",
                                updated_at=None,
                            )
                        )
                return TipInventorySnapshot(
                    rack_id=rack_id,
                    rack_revision=rack.revision,
                    positions=positions,
                    out_of_bounds=list(recorded.values()),
                )
        except SQLAlchemyError:
            raise ControlError(
                ControlErrorCode.TIP_INVENTORY_UNAVAILABLE, "Could not read P1 tip inventory."
            ) from None

    def update(
        self, rack_id: str, position_id: str, update: TipInventoryUpdate
    ) -> TipInventoryPosition:
        if not update.operator_confirmed:
            raise ControlError(
                ControlErrorCode.INVALID_COMMAND, "Confirm the physical tip inventory change."
            )
        try:
            with self._sessions.begin() as session:
                rack = self._rack(session, rack_id)
                if rack.revision != update.expected_revision:
                    raise ControlError(
                        ControlErrorCode.RACK_REVISION_CONFLICT,
                        "The rack changed. Reload the tip inventory and retry.",
                    )
                row, column = rack_position_indices(
                    position_id, rows=rack.rows, columns=rack.columns
                )
                position_id = rack_position_id(row, column)
                record = session.get(TipInventoryRow, (rack_id, position_id))
                if record is not None and record.status == "in_use":
                    raise ControlError(
                        ControlErrorCode.TIP_INVENTORY_CONFLICT,
                        "A tip that is in use cannot be loaded, replaced, or removed.",
                    )
                if record is not None and record.status == "used" and update.action == "load":
                    raise ControlError(
                        ControlErrorCode.TIP_INVENTORY_CONFLICT,
                        "Confirm replacement to make a used tip position available.",
                    )
                status: TipStatus = "empty" if update.action == "remove" else "available"
                updated_at = now().replace(tzinfo=None)
                if record is None:
                    record = TipInventoryRow(
                        rack_id=rack_id,
                        position_id=position_id,
                        status=status,
                        updated_at=updated_at,
                    )
                    session.add(record)
                else:
                    record.status = status
                    record.updated_at = updated_at
                return record.as_position()
        except SQLAlchemyError:
            raise ControlError(
                ControlErrorCode.TIP_INVENTORY_UNAVAILABLE, "Could not save P1 tip inventory."
            ) from None
