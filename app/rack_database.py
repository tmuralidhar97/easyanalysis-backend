from typing import cast

from pydantic import ValidationError
from sqlalchemy import CheckConstraint, ForeignKey, Table, delete, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import (
    Mapped,
    Session,
    mapped_column,
    relationship,
    sessionmaker,
)

from app.database import Base
from app.devices.errors import ControlError, ControlErrorCode
from app.devices.racks import RackStore, default_racks
from app.devices.status import Position
from app.schemas.racks import RackConfiguration, RackReferences, RackTeachingMode


class RackRow(Base):
    __tablename__ = "p1_racks"
    __table_args__ = (
        CheckConstraint("row_count > 0 AND column_count > 0", name="ck_rack_dimensions"),
        CheckConstraint("revision >= 1", name="ck_rack_revision"),
        CheckConstraint("reference_mode IN ('live', 'simulation')", name="ck_rack_reference_mode"),
    )

    rack_id: Mapped[str] = mapped_column(primary_key=True)
    name: Mapped[str]
    rack_type: Mapped[str]
    rows: Mapped[int] = mapped_column("row_count")
    columns: Mapped[int] = mapped_column("column_count")
    revision: Mapped[int]
    taught: Mapped[bool]
    physically_verified: Mapped[bool]
    reference_mode: Mapped[str | None]
    display_order: Mapped[int] = mapped_column(unique=True)
    references: Mapped[list["RackReferenceRow"]] = relationship(
        lazy="selectin", cascade="all, delete-orphan", passive_deletes=True
    )

    def as_configuration(self) -> RackConfiguration:
        return RackConfiguration.model_validate(
            {
                "rack_id": self.rack_id,
                "name": self.name,
                "rack_type": self.rack_type,
                "rows": self.rows,
                "columns": self.columns,
                "revision": self.revision,
                "taught": self.taught,
                "physically_verified": self.physically_verified,
                "reference_mode": self.reference_mode,
                "references": {
                    point.position_id: {"x": point.x, "y": point.y, "z": point.z}
                    for point in self.references
                },
            }
        )


class RackReferenceRow(Base):
    __tablename__ = "p1_rack_references"
    __table_args__ = (
        CheckConstraint("position_id IN ('a1', 'a2', 'b1')", name="ck_rack_reference_position"),
    )

    rack_id: Mapped[str] = mapped_column(
        ForeignKey("p1_racks.rack_id", ondelete="CASCADE"), primary_key=True
    )
    position_id: Mapped[str] = mapped_column(primary_key=True)
    x: Mapped[float]
    y: Mapped[float]
    z: Mapped[float]


def _reference_rows(rack_id: str, references: RackReferences) -> list[RackReferenceRow]:
    return [
        RackReferenceRow(rack_id=rack_id, position_id=label, x=point.x, y=point.y, z=point.z)
        for label, point in references
        if isinstance(point, Position)
    ]


def add_racks(session: Session, racks: list[RackConfiguration]) -> None:
    session.add_all(
        RackRow(
            **rack.model_dump(exclude={"references"}),
            display_order=index,
            references=_reference_rows(rack.rack_id, rack.references),
        )
        for index, rack in enumerate(racks)
    )


def read_racks(session: Session) -> list[RackConfiguration]:
    rows = session.scalars(select(RackRow).order_by(RackRow.display_order))
    return [row.as_configuration() for row in rows]


class SQLiteRackStorage:
    def __init__(self, sessions: sessionmaker[Session]) -> None:
        self._sessions = sessions

    def list(self) -> list[RackConfiguration]:
        try:
            with self._sessions() as session:
                return read_racks(session)
        except (SQLAlchemyError, ValidationError):
            raise ControlError(
                ControlErrorCode.RACK_STORAGE_UNAVAILABLE, "Could not read P1 rack configuration."
            ) from None

    def get(self, rack_id: str) -> RackConfiguration | None:
        try:
            with self._sessions() as session:
                row = session.get(RackRow, rack_id)
                return row.as_configuration() if row is not None else None
        except (SQLAlchemyError, ValidationError):
            raise ControlError(
                ControlErrorCode.RACK_STORAGE_UNAVAILABLE, "Could not read P1 rack configuration."
            ) from None

    def save(self, previous: RackConfiguration, updated: RackConfiguration) -> None:
        racks = cast(Table, RackRow.__table__)
        try:
            with self._sessions.begin() as session:
                result = session.connection().execute(
                    racks.update()
                    .where(
                        racks.c.rack_id == previous.rack_id, racks.c.revision == previous.revision
                    )
                    .values(
                        name=updated.name,
                        rack_type=updated.rack_type,
                        row_count=updated.rows,
                        column_count=updated.columns,
                        revision=updated.revision,
                        taught=updated.taught,
                        physically_verified=updated.physically_verified,
                        reference_mode=updated.reference_mode,
                    )
                )
                if result.rowcount != 1:
                    raise ControlError(
                        ControlErrorCode.RACK_REVISION_CONFLICT,
                        "The rack changed. Reload it and retry.",
                    )
                if updated.references != previous.references:
                    session.execute(
                        delete(RackReferenceRow).where(RackReferenceRow.rack_id == updated.rack_id)
                    )
                    session.add_all(_reference_rows(updated.rack_id, updated.references))
        except (SQLAlchemyError, OverflowError):
            raise ControlError(
                ControlErrorCode.RACK_STORAGE_UNAVAILABLE, "Could not save P1 rack configuration."
            ) from None


def create_rack_store(sessions: sessionmaker[Session], *, mode: RackTeachingMode) -> RackStore:
    try:
        with sessions.begin() as session:
            if session.scalar(select(RackRow.rack_id).limit(1)) is None:
                add_racks(session, default_racks())
    except SQLAlchemyError as exc:
        raise RuntimeError(
            "Could not open the rack database. Check DATABASE_URL and run python -m alembic upgrade head."
        ) from exc
    return RackStore(SQLiteRackStorage(sessions), mode=mode)
