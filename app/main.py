from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import timedelta
from functools import partial
from typing import Annotated
from uuid import UUID

import httpx
from fastapi import FastAPI, Header, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.config import Settings
from app.devices.controller import MachineController, SimulatedExecutor
from app.devices.errors import ControlError, ControlErrorCode
from app.devices.homing import HomingControl, HomingInhibit, PhysicalSafetyCheck
from app.devices.jog import JogControl
from app.devices.moonraker import MoonrakerDevice
from app.devices.navigation import RackNavigation
from app.devices.racks import RackPositionCalculator, RackStore
from app.devices.status import Device, DeviceStatus, SimulatedDevice
from app.schemas.homing import (
    ControlErrorResponse,
    ControlStatus,
    ErrorDetail,
    HomeRequest,
    HomingAccepted,
    HomingOperation,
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
    MoveToPositionRequest,
    MoveToPositionResult,
    RaiseToSafeHeightRequest,
    VerticalMovePreview,
    VerticalMoveResult,
)
from app.schemas.racks import (
    RackConfiguration,
    RackPosition,
    RackReferenceSubmission,
    RackSettings,
    RackToolheadCapture,
)

_P1_RACKS = "/api/v1/devices/p1/racks"
_ERROR_STATUS = {
    ControlErrorCode.INVALID_COMMAND: 422,
    ControlErrorCode.OPERATION_NOT_FOUND: 404,
    ControlErrorCode.CONTROL_DISABLED: 403,
    ControlErrorCode.UNVALIDATED_HARDWARE: 403,
    ControlErrorCode.UNSAFE_CONDITIONS: 403,
    ControlErrorCode.DISCONNECTED: 503,
    ControlErrorCode.FIRMWARE_NOT_READY: 503,
    ControlErrorCode.STALE_TELEMETRY: 503,
    ControlErrorCode.INVALID_TELEMETRY: 503,
    ControlErrorCode.MOONRAKER_COMMUNICATION: 503,
    ControlErrorCode.INHIBIT_UNAVAILABLE: 503,
    ControlErrorCode.RACK_NOT_FOUND: 404,
    ControlErrorCode.RACK_STORAGE_UNAVAILABLE: 503,
}


def create_app(
    settings: Settings | None = None, *, physical_safety: PhysicalSafetyCheck | None = None
) -> FastAPI:
    config = settings or Settings()
    max_telemetry_age = timedelta(seconds=config.telemetry_max_age_seconds)
    rack_positions = RackPositionCalculator()
    safe_z = config.rack_navigation_safe_z_mm
    xy_speed = config.rack_navigation_xy_speed_mm_s
    z_speed = config.rack_navigation_z_speed_mm_s
    tolerance = config.rack_navigation_tolerance_mm
    navigation = None
    if (
        config.rack_navigation_enabled
        and safe_z is not None
        and xy_speed is not None
        and z_speed is not None
        and tolerance is not None
    ):
        navigation = RackNavigation(safe_z, xy_speed, z_speed, tolerance)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        app.state.racks = RackStore(config.p1_rack_config_file, mode=config.device_mode)
        if config.device_mode == "simulation":
            device = SimulatedDevice()
            app.state.device = device
            executor = SimulatedExecutor(device)
            controller = MachineController(
                device,
                mode="simulation",
                simulation_authorized=config.simulation_commands_enabled,
                max_telemetry_age=max_telemetry_age,
                simulated_executor=executor,
                homing_control=HomingControl(executor.home, config.homing_timeout_seconds),
                rack_navigation=navigation,
            )
            app.state.controller = controller
            try:
                yield
            finally:
                await controller.close()
        else:
            key = config.moonraker_api_key.get_secret_value()
            headers = {"X-Api-Key": key} if key else {}
            async with httpx.AsyncClient(
                base_url=str(config.moonraker_url),
                timeout=config.moonraker_timeout,
                headers=headers,
                trust_env=False,
            ) as client:
                live_device = MoonrakerDevice(client)
                app.state.device = live_device
                jog_control = None
                if (
                    config.manual_jog_enabled
                    and config.manual_jog_xy_speed_mm_s is not None
                    and config.manual_jog_z_speed_mm_s is not None
                ):
                    jog_control = JogControl(
                        live_device.jog_status,
                        live_device.jog,
                        config.manual_jog_xy_speed_mm_s,
                        config.manual_jog_z_speed_mm_s,
                    )
                controller = MachineController(
                    live_device,
                    mode="live",
                    max_telemetry_age=max_telemetry_age,
                    teaching_observation=live_device.rack_teaching_status,
                    jog_control=jog_control,
                    rack_navigation=(
                        replace(
                            navigation,
                            observe=live_device.navigation_status,
                            submit=live_device.navigate_relative,
                            submit_vertical=live_device.navigate_vertical,
                        )
                        if navigation is not None
                        else None
                    ),
                    homing_control=HomingControl(
                        partial(live_device.home, timeout=config.homing_timeout_seconds),
                        config.homing_timeout_seconds,
                        live_authorized=config.machine_control_enabled,
                        validated_requests=config.validated_homing_requests,
                        physical_safety=physical_safety,
                        inhibit=HomingInhibit(config.homing_inhibit_file),
                        observe=live_device.homing_status,
                        manual_safety_check=config.homing_manual_safety_check,
                    ),
                )
                app.state.controller = controller
                try:
                    yield
                finally:
                    await controller.close()

    app = FastAPI(title="EasyAnalysis API", version="0.1.0", lifespan=lifespan)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
        allow_methods=["GET", "POST", "PUT"],
        allow_headers=["Accept", "Content-Type", "Idempotency-Key"],
        expose_headers=["Location"],
    )

    @app.exception_handler(ControlError)
    async def control_error(request: Request, exc: ControlError) -> JSONResponse:
        error = ControlErrorResponse(detail=ErrorDetail(code=exc.code, message=str(exc)))
        return JSONResponse(
            status_code=_ERROR_STATUS.get(exc.code, 409), content=error.model_dump(mode="json")
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        if any(error["loc"] == ("header", "idempotency-key") for error in exc.errors()):
            message = "Idempotency-Key must contain 1 to 128 characters."
        elif request.method == "PUT":
            error = exc.errors()[0]
            field = ".".join(map(str, error["loc"][1:])) or "body"
            message = f"Invalid P1 rack payload at {field}. {error['msg']}."
        elif request.method == "POST":
            if request.url.path.endswith("/move-above"):
                message = (
                    "Send expected_revision and a boolean operator_confirmed for rack navigation."
                )
            elif request.url.path.endswith("/lower"):
                message = "Send expected_revision and a boolean operator_confirmed for lowering."
            elif request.url.path.endswith("/raise-to-safe-height"):
                message = "Send a boolean operator_confirmed to raise to safe height."
            elif request.url.path.endswith("/move-to"):
                message = (
                    "Send expected_revision, operator_confirmed, and optional from_position_id."
                )
            elif request.url.path == "/api/v1/devices/p1/jog":
                message = (
                    "Invalid jog request. Send axis (x, y, or z), direction "
                    "(negative or positive), step_mm (0.1, 1, or 10), and an Idempotency-Key."
                )
            else:
                message = (
                    "Invalid homing request. Send axes (all, x, y, or z) and, "
                    "if applicable, a boolean operator_confirmed."
                )
        else:
            message = "Invalid operation ID."
        return await control_error(request, ControlError(ControlErrorCode.INVALID_COMMAND, message))

    @app.get("/api/v1/health")
    async def health() -> dict[str, str]:
        return {"status": "ok", "mode": config.device_mode}

    @app.get("/api/v1/devices/p1/status", response_model=DeviceStatus)
    async def status(request: Request, response: Response) -> DeviceStatus:
        response.headers["Cache-Control"] = "no-store"
        device: Device = request.app.state.device
        return await device.status()

    @app.post(
        "/api/v1/devices/p1/home",
        status_code=202,
        responses={code: {"model": ControlErrorResponse} for code in (403, 409, 422, 503)},
    )
    async def home(
        body: HomeRequest,
        request: Request,
        response: Response,
        idempotency_key: Annotated[str | None, Header(min_length=1, max_length=128)] = None,
    ) -> HomingAccepted:
        controller: MachineController = request.app.state.controller
        accepted = await controller.start_homing(
            body.axes, idempotency_key=idempotency_key, operator_confirmed=body.operator_confirmed
        )
        response.headers["Location"] = f"/api/v1/devices/p1/operations/{accepted.operation_id}"
        response.headers["Cache-Control"] = "no-store"
        return accepted

    @app.get(
        "/api/v1/devices/p1/operations/{operation_id}",
        responses={code: {"model": ControlErrorResponse} for code in (404, 422)},
    )
    async def operation(
        operation_id: UUID, request: Request, response: Response
    ) -> HomingOperation:
        response.headers["Cache-Control"] = "no-store"
        controller: MachineController = request.app.state.controller
        return controller.operation(operation_id)

    @app.get("/api/v1/devices/p1/control-status")
    async def control_status(request: Request, response: Response) -> ControlStatus:
        response.headers["Cache-Control"] = "no-store"
        controller: MachineController = request.app.state.controller
        return await controller.control_status()

    @app.get("/api/v1/devices/p1/jog-status")
    async def jog_status(request: Request, response: Response) -> JogAvailability:
        response.headers["Cache-Control"] = "no-store"
        controller: MachineController = request.app.state.controller
        return await controller.jog_availability()

    @app.post(
        "/api/v1/devices/p1/jog",
        responses={code: {"model": ControlErrorResponse} for code in (403, 409, 422, 503)},
    )
    async def jog(
        body: JogRequest,
        request: Request,
        response: Response,
        idempotency_key: Annotated[str, Header(min_length=1, max_length=128)],
    ) -> JogResult:
        response.headers["Cache-Control"] = "no-store"
        controller: MachineController = request.app.state.controller
        return await controller.jog(body, idempotency_key=idempotency_key)

    @app.get(
        "/api/v1/devices/p1/toolhead-position",
        responses={code: {"model": ControlErrorResponse} for code in (409, 503)},
    )
    async def capture_toolhead(request: Request, response: Response) -> RackToolheadCapture:
        response.headers["Cache-Control"] = "no-store"
        controller: MachineController = request.app.state.controller
        return await controller.capture_rack_toolhead()

    @app.get(_P1_RACKS)
    async def list_racks(request: Request, response: Response) -> list[RackConfiguration]:
        response.headers["Cache-Control"] = "no-store"
        store: RackStore = request.app.state.racks
        return store.list()

    @app.get(f"{_P1_RACKS}/{{rack_id}}")
    async def get_rack(rack_id: str, request: Request, response: Response) -> RackConfiguration:
        response.headers["Cache-Control"] = "no-store"
        store: RackStore = request.app.state.racks
        return store.get(rack_id)

    @app.put(f"{_P1_RACKS}/{{rack_id}}")
    async def update_rack(rack_id: str, body: RackSettings, request: Request) -> RackConfiguration:
        store: RackStore = request.app.state.racks
        controller: MachineController = request.app.state.controller
        async with controller.reserve_rack_operation():
            return store.update(rack_id, body)

    @app.put(f"{_P1_RACKS}/{{rack_id}}/references")
    async def save_rack_references(
        rack_id: str, body: RackReferenceSubmission, request: Request
    ) -> RackConfiguration:
        store: RackStore = request.app.state.racks
        controller: MachineController = request.app.state.controller
        async with controller.reserve_rack_operation():
            return store.save_submission(rack_id, body)

    @app.get(f"{_P1_RACKS}/{{rack_id}}/positions")
    async def list_rack_positions(
        rack_id: str, request: Request, response: Response
    ) -> list[RackPosition]:
        response.headers["Cache-Control"] = "no-store"
        store: RackStore = request.app.state.racks
        return rack_positions.calculate_all(store.get(rack_id))

    @app.get(f"{_P1_RACKS}/{{rack_id}}/positions/{{position_id}}")
    async def get_rack_position(
        rack_id: str, position_id: str, request: Request, response: Response
    ) -> RackPosition:
        response.headers["Cache-Control"] = "no-store"
        store: RackStore = request.app.state.racks
        return rack_positions.calculate(store.get(rack_id), position_id)

    @app.get(
        f"{_P1_RACKS}/{{rack_id}}/positions/{{position_id}}/move-above",
        responses={code: {"model": ControlErrorResponse} for code in (404, 422)},
    )
    async def preview_move_above_rack_position(
        rack_id: str, position_id: str, request: Request, response: Response
    ) -> MoveAbovePreview:
        response.headers["Cache-Control"] = "no-store"
        store: RackStore = request.app.state.racks
        controller: MachineController = request.app.state.controller
        return await controller.preview_move_above(
            store, rack_positions, rack_id, position_id, safe_z_mm=config.rack_navigation_safe_z_mm
        )

    @app.post(
        f"{_P1_RACKS}/{{rack_id}}/positions/{{position_id}}/move-above",
        responses={code: {"model": ControlErrorResponse} for code in (403, 404, 409, 422, 503)},
    )
    async def move_above_rack_position(
        rack_id: str, position_id: str, body: MoveAboveRequest, request: Request, response: Response
    ) -> MoveAboveResult:
        response.headers["Cache-Control"] = "no-store"
        store: RackStore = request.app.state.racks
        controller: MachineController = request.app.state.controller
        return await controller.move_above(store, rack_positions, rack_id, position_id, body)

    @app.get(
        f"{_P1_RACKS}/{{rack_id}}/positions/{{position_id}}/lower",
        responses={code: {"model": ControlErrorResponse} for code in (404, 422)},
    )
    async def preview_lower_to_rack_position(
        rack_id: str, position_id: str, request: Request, response: Response
    ) -> LowerToPositionPreview:
        response.headers["Cache-Control"] = "no-store"
        store: RackStore = request.app.state.racks
        controller: MachineController = request.app.state.controller
        return await controller.preview_lower_to_position(
            store, rack_positions, rack_id, position_id, safe_z_mm=config.rack_navigation_safe_z_mm
        )

    @app.post(
        f"{_P1_RACKS}/{{rack_id}}/positions/{{position_id}}/lower",
        responses={code: {"model": ControlErrorResponse} for code in (403, 404, 409, 422, 503)},
    )
    async def lower_to_rack_position(
        rack_id: str,
        position_id: str,
        body: LowerToPositionRequest,
        request: Request,
        response: Response,
    ) -> LowerToPositionResult:
        response.headers["Cache-Control"] = "no-store"
        store: RackStore = request.app.state.racks
        controller: MachineController = request.app.state.controller
        return await controller.lower_to_position(store, rack_positions, rack_id, position_id, body)

    @app.get("/api/v1/devices/p1/raise-to-safe-height")
    async def preview_raise_to_safe_height(
        request: Request, response: Response
    ) -> VerticalMovePreview:
        response.headers["Cache-Control"] = "no-store"
        controller: MachineController = request.app.state.controller
        return await controller.preview_raise_to_safe_height(
            safe_z_mm=config.rack_navigation_safe_z_mm
        )

    @app.post(
        "/api/v1/devices/p1/raise-to-safe-height",
        responses={code: {"model": ControlErrorResponse} for code in (403, 409, 422, 503)},
    )
    async def raise_to_safe_height(
        body: RaiseToSafeHeightRequest, request: Request, response: Response
    ) -> VerticalMoveResult:
        response.headers["Cache-Control"] = "no-store"
        controller: MachineController = request.app.state.controller
        return await controller.raise_to_safe_height(body)

    @app.get(
        f"{_P1_RACKS}/{{rack_id}}/positions/{{position_id}}/move-to",
        responses={code: {"model": ControlErrorResponse} for code in (404, 422)},
    )
    async def preview_move_to_rack_position(
        rack_id: str,
        position_id: str,
        request: Request,
        response: Response,
        from_position_id: str | None = None,
    ) -> MoveToPositionPreview:
        response.headers["Cache-Control"] = "no-store"
        store: RackStore = request.app.state.racks
        controller: MachineController = request.app.state.controller
        return await controller.preview_move_to_position(
            store,
            rack_positions,
            rack_id,
            position_id,
            from_position_id=from_position_id,
            safe_z_mm=config.rack_navigation_safe_z_mm,
        )

    @app.post(
        f"{_P1_RACKS}/{{rack_id}}/positions/{{position_id}}/move-to",
        responses={code: {"model": ControlErrorResponse} for code in (403, 404, 409, 422, 503)},
    )
    async def move_to_rack_position(
        rack_id: str,
        position_id: str,
        body: MoveToPositionRequest,
        request: Request,
        response: Response,
    ) -> MoveToPositionResult:
        response.headers["Cache-Control"] = "no-store"
        store: RackStore = request.app.state.racks
        controller: MachineController = request.app.state.controller
        return await controller.move_to_position(store, rack_positions, rack_id, position_id, body)

    return app


app = create_app()
