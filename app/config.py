from pathlib import Path
from typing import Literal

from pydantic import Field, HttpUrl, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.devices.commands import HomingAxes


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    device_mode: Literal["simulation", "live"] = "simulation"
    simulation_commands_enabled: bool = False
    machine_control_enabled: bool = False
    manual_jog_enabled: bool = False
    p1_low_clearance_maintenance_enabled: bool = False
    manual_jog_xy_speed_mm_s: float | None = Field(default=None, ge=0.1, le=100)
    manual_jog_z_speed_mm_s: float | None = Field(default=None, ge=0.1, le=10)
    rack_navigation_enabled: bool = False
    rack_navigation_safe_z_mm: float | None = Field(default=None, allow_inf_nan=False)
    rack_navigation_xy_speed_mm_s: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    rack_navigation_z_speed_mm_s: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    rack_navigation_tolerance_mm: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    p1_tip_transfer_enabled: bool = False
    p1_tip_return_z_offset_mm: float = Field(default=0, allow_inf_nan=False)
    p1_sample_working_height_verified_revision: int | None = Field(default=None, ge=1)
    p1_cuvette_working_height_verified_revision: int | None = Field(default=None, ge=1)
    p1_simulated_working_tip_attached: bool = False
    homing_manual_safety_check: bool = False
    homing_validated_axes: str = ""
    homing_timeout_seconds: float = Field(default=120, gt=0, allow_inf_nan=False)
    homing_inhibit_file: Path = Path(".p1-homing-unresolved")
    database_url: str = "sqlite:///./data/easyanalysis.db"
    telemetry_max_age_seconds: float = Field(default=3, gt=0, le=30)
    moonraker_url: HttpUrl = HttpUrl("http://127.0.0.1:7125")
    moonraker_timeout: float = Field(default=3, gt=0, le=30)
    moonraker_api_key: SecretStr = SecretStr("")

    @field_validator("database_url")
    @classmethod
    def normalize_database_url(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("DATABASE_URL must be a local SQLite URL.")
        return value

    @field_validator("homing_validated_axes")
    @classmethod
    def check_homing_axes(cls, value: str) -> str:
        return (
            ",".join(HomingAxes(part.strip()).value for part in value.split(","))
            if value.strip()
            else ""
        )

    @property
    def validated_homing_requests(self) -> frozenset[HomingAxes]:
        return frozenset(HomingAxes(part) for part in self.homing_validated_axes.split(",") if part)
