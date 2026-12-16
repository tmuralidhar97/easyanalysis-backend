from datetime import UTC, datetime

import pytest

from app.devices.safety import SafetyEvidence, Station, TravelLimits, ValidatedHardware
from app.devices.status import AXES, DeviceStatus, Position


@pytest.fixture
def observed_at() -> datetime:
    return datetime(2026, 1, 1, tzinfo=UTC)


@pytest.fixture
def telemetry(observed_at: datetime) -> DeviceStatus:
    return DeviceStatus(
        mode="simulation",
        connected=True,
        firmware_state="ready",
        homed_axes=sorted(AXES),
        position=Position(x=0, y=0, z=2),
        job_state="standby",
        observed_at=observed_at,
        detail="Synthetic test fixture.",
    )


@pytest.fixture
def evidence() -> SafetyEvidence:
    return SafetyEvidence(
        hardware=ValidatedHardware(
            limits=TravelLimits(
                minimum=Position(x=-5, y=-5, z=0),
                maximum=Position(x=5, y=5, z=5),
            ),
            safe_travel_height=2,
            homing_procedures=frozenset({AXES, frozenset({"z"})}),
            stations=(Station("fixture", Position(x=1, y=2, z=2)),),
        ),
        physical_conditions_safe=True,
        path_is_clear=lambda start, target: True,
    )
