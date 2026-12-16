import os
import re
from contextlib import suppress
from dataclasses import dataclass
from math import hypot, isfinite
from pathlib import Path
from tempfile import NamedTemporaryFile

from pydantic import TypeAdapter

from app.devices.errors import ControlError, ControlErrorCode
from app.devices.status import AXES, Position
from app.schemas.racks import (
    RackConfiguration,
    RackPosition,
    RackReferences,
    RackReferenceSubmission,
    RackSettings,
    RackTeachingMode,
    RackToolheadCapture,
)

Vector = tuple[float, float, float]
_ZERO: Vector = (0.0, 0.0, 0.0)
_POSITION_ID = re.compile(r"([A-Z]+)([1-9][0-9]*)", re.ASCII | re.IGNORECASE)
_RACK_FILE = TypeAdapter(list[RackConfiguration])


def _row_label(row: int) -> str:
    label = ""
    row += 1
    while row:
        row, letter = divmod(row - 1, 26)
        label = chr(ord("A") + letter) + label
    return label


def _indices(position_id: str, rack: RackConfiguration) -> tuple[int, int]:
    match = _POSITION_ID.fullmatch(position_id)
    if match is not None:
        label, number = match.groups()
        row = 0
        for letter in label.upper():
            row = row * 26 + ord(letter) - ord("A") + 1
            if row > rack.rows:
                break
        if row <= rack.rows and len(number) <= len(str(rack.columns)):
            column = int(number)
            if column <= rack.columns:
                return row - 1, column - 1
    raise ControlError(ControlErrorCode.INVALID_COMMAND, "Position ID is invalid for this P1 rack.")


def _vector(origin: Position, reference: Position | None, label: str) -> Vector:
    if reference is None:
        raise ControlError(ControlErrorCode.INVALID_COMMAND, f"Reference {label} is required.")
    vector = reference.x - origin.x, reference.y - origin.y, reference.z - origin.z
    if vector == _ZERO or not all(isfinite(value) for value in vector):
        raise ControlError(
            ControlErrorCode.INVALID_COMMAND,
            f"Reference {label} must define a finite, nonzero step.",
        )
    return vector


def _scaled(vector: Vector) -> Vector:
    x, y, z = vector
    scale = max(abs(x), abs(y), abs(z))
    return x / scale, y / scale, z / scale


@dataclass(frozen=True)
class RackGeometry:
    references: RackReferences
    origin: Position
    column_vector: Vector
    row_vector: Vector

    @classmethod
    def from_references(cls, rack: RackConfiguration, references: RackReferences) -> "RackGeometry":
        origin = references.a1
        if origin is None:
            raise ControlError(ControlErrorCode.INVALID_COMMAND, "Reference A1 is required.")
        column_vector = _vector(origin, references.a2, "A2") if rack.columns > 1 else _ZERO
        row_vector = _vector(origin, references.b1, "B1") if rack.rows > 1 else _ZERO
        if rack.columns > 1 and rack.rows > 1:
            cx, cy, cz = _scaled(column_vector)
            rx, ry, rz = _scaled(row_vector)
            if hypot(cy * rz - cz * ry, cz * rx - cx * rz, cx * ry - cy * rx) <= 1e-12:
                raise ControlError(
                    ControlErrorCode.INVALID_COMMAND,
                    "The A2 and B1 reference vectors must be linearly independent.",
                )
        return cls(references, origin, column_vector, row_vector)

    def coordinates(self, row: int, column: int) -> Position:
        if (row, column) == (0, 0):
            return self.origin
        if (row, column) == (0, 1) and self.references.a2 is not None:
            return self.references.a2
        if (row, column) == (1, 0) and self.references.b1 is not None:
            return self.references.b1
        cx, cy, cz = self.column_vector
        rx, ry, rz = self.row_vector
        try:
            x = self.origin.x + column * cx + row * rx
            y = self.origin.y + column * cy + row * ry
            z = self.origin.z + column * cz + row * rz
        except OverflowError:
            raise ControlError(
                ControlErrorCode.INVALID_COMMAND, "Calculated rack coordinates are out of range."
            ) from None
        if not (isfinite(x) and isfinite(y) and isfinite(z)):
            raise ControlError(
                ControlErrorCode.INVALID_COMMAND, "Calculated rack coordinates are out of range."
            )
        return Position(x=x, y=y, z=z)


class RackPositionCalculator:
    @staticmethod
    def _geometry(rack: RackConfiguration) -> RackGeometry:
        if not rack.taught:
            raise ControlError(
                ControlErrorCode.RACK_UNTAUGHT,
                "Save references to teach the current P1 rack revision.",
            )
        return RackGeometry.from_references(rack, rack.references)

    @staticmethod
    def _position(
        rack: RackConfiguration, geometry: RackGeometry, row: int, column: int
    ) -> RackPosition:
        return RackPosition(
            rack_id=rack.rack_id,
            revision=rack.revision,
            position_id=f"{_row_label(row)}{column + 1}",
            coordinates=geometry.coordinates(row, column),
        )

    def calculate(self, rack: RackConfiguration, position_id: str) -> RackPosition:
        row, column = _indices(position_id, rack)
        return self._position(rack, self._geometry(rack), row, column)

    def calculate_all(self, rack: RackConfiguration) -> list[RackPosition]:
        geometry = self._geometry(rack)
        return [
            self._position(rack, geometry, row, column)
            for row in range(rack.rows)
            for column in range(rack.columns)
        ]


def default_racks() -> list[RackConfiguration]:
    return [
        RackConfiguration(
            rack_id=rack_id, name=name, rack_type=rack_type, rows=rows, columns=columns
        )
        for rack_id, name, rack_type, rows, columns in (
            ("TU", "Pipette tip rack", "pipette_tip", 4, 6),
            ("U", "Original sample rack", "original_sample", 2, 6),
            ("Q", "Cuvette rack", "cuvette", 4, 5),
        )
    ]


class RackStore:
    """Local P1 rack configuration for the backend's single controller process."""

    def __init__(self, path: Path, *, mode: RackTeachingMode = "live") -> None:
        self._path = path.absolute()
        self._mode = mode
        self._racks = {rack.rack_id: rack for rack in default_racks()}
        try:
            data = self._path.read_bytes()
        except FileNotFoundError:
            return
        racks = _RACK_FILE.validate_json(data)
        if len({rack.rack_id for rack in racks}) != len(racks):
            raise ValueError(f"Duplicate rack IDs in {self._path}")
        self._racks.update((rack.rack_id, rack) for rack in racks)

    def list(self) -> list[RackConfiguration]:
        return [self._for_mode(rack) for rack in self._racks.values()]

    def get(self, rack_id: str) -> RackConfiguration:
        return self._for_mode(self._get(rack_id))

    def _for_mode(self, rack: RackConfiguration) -> RackConfiguration:
        if self._mode == "live" and rack.reference_mode == "simulation":
            return rack.model_copy(
                update={
                    "references": RackReferences(),
                    "taught": False,
                    "physically_verified": False,
                }
            )
        return rack

    def _get(self, rack_id: str) -> RackConfiguration:
        try:
            return self._racks[rack_id]
        except KeyError:
            raise ControlError(ControlErrorCode.RACK_NOT_FOUND, "P1 rack was not found.") from None

    def update(self, rack_id: str, settings: RackSettings) -> RackConfiguration:
        rack = self._get(rack_id)
        changes = settings.model_dump()
        if all(getattr(rack, key) == value for key, value in changes.items()):
            return self._for_mode(rack)
        if (rack.rows, rack.columns) != (settings.rows, settings.columns):
            changes.update(taught=False, physically_verified=False)
        return self._for_mode(self._save(rack, changes))

    def save_submission(
        self, rack_id: str, submission: RackReferenceSubmission
    ) -> RackConfiguration:
        references: dict[str, Position | None] = {}
        for label, point in (("a1", submission.a1), ("a2", submission.a2), ("b1", submission.b1)):
            if isinstance(point, RackToolheadCapture):
                frame = "klipper_machine" if self._mode == "live" else "simulated_machine"
                if point.mode != self._mode or point.coordinate_frame != frame:
                    raise ControlError(
                        ControlErrorCode.INVALID_COMMAND,
                        f"Reference {label.upper()} capture mode or coordinate frame does not match P1.",
                    )
                if set(point.homed_axes) != AXES:
                    raise ControlError(
                        ControlErrorCode.INVALID_COMMAND,
                        f"Reference {label.upper()} capture must report X, Y and Z homed.",
                    )
                references[label] = point.coordinates
            elif (
                point is not None
                and self._mode == "live"
                and not submission.manual_machine_coordinates
            ):
                raise ControlError(
                    ControlErrorCode.INVALID_COMMAND,
                    "Submit the complete live capture, or explicitly confirm manual machine "
                    "coordinates with manual_machine_coordinates.",
                )
            else:
                references[label] = point
        return self.save_references(rack_id, RackReferences(**references))

    def save_references(self, rack_id: str, references: RackReferences) -> RackConfiguration:
        rack = self._get(rack_id)
        geometry = RackGeometry.from_references(rack, references)
        for row, column in (
            (0, rack.columns - 1),
            (rack.rows - 1, 0),
            (rack.rows - 1, rack.columns - 1),
        ):
            geometry.coordinates(row, column)
        if rack.taught and rack.references == references and rack.reference_mode == self._mode:
            return rack
        return self._save(
            rack,
            {
                "references": references,
                "taught": True,
                "physically_verified": False,
                "reference_mode": self._mode,
            },
        )

    def _save(self, rack: RackConfiguration, changes: dict[str, object]) -> RackConfiguration:
        updated = rack.model_copy(update={**changes, "revision": rack.revision + 1})
        racks = {**self._racks, rack.rack_id: updated}
        temporary_path = None
        try:
            with NamedTemporaryFile(dir=self._path.parent, delete=False) as temporary:
                temporary_path = Path(temporary.name)
                temporary.write(_RACK_FILE.dump_json(list(racks.values()), indent=2))
                temporary.flush()
                os.fsync(temporary.fileno())
            temporary_path.replace(self._path)
        except OSError:
            raise ControlError(
                ControlErrorCode.RACK_STORAGE_UNAVAILABLE, "Could not save P1 rack configuration."
            ) from None
        finally:
            if temporary_path is not None:
                with suppress(OSError):
                    temporary_path.unlink(missing_ok=True)
        self._racks = racks
        return updated
