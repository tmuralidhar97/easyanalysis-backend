# EasyAnalysis backend

EasyAnalysis provides P1 telemetry, an asynchronous homing API, and rack configuration with relative coordinate calculation. Simulation is the default. Physical command authorization defaults to off, and the standard app has no source of verified physical safety evidence. The existing P1 status response always reports `motion_enabled: false`.

## Windows / PowerShell

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev]"
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
python -m alembic upgrade head
python -m pytest -q
python -m uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

Open http://127.0.0.1:8000/docs. For read-only physical telemetry, set `DEVICE_MODE=live` and `MOONRAKER_URL` in the local `.env`, then restart the backend. Keep `.env` out of version control.

To exercise the homing API without a printer, set these in your PowerShell session before starting Uvicorn.

```powershell
$env:DEVICE_MODE = "simulation"
$env:SIMULATION_COMMANDS_ENABLED = "true"
```

| Setting | Default | Effect |
| --- | --- | --- |
| `SIMULATION_COMMANDS_ENABLED` | `false` | Enables simulated homing. The simulator supports all four requests with synthetic telemetry. |
| `MACHINE_CONTROL_ENABLED` | `false` | Explicit physical command authorization. Live homing also requires procedure validation and a safety check. |
| `HOMING_MANUAL_SAFETY_CHECK` | `false` | Requires the operator to confirm an in-person safety check for each new live homing request. A configured software safety check still applies. |
| `HOMING_VALIDATED_AXES` | Empty | Comma-separated list of validated requests drawn from `all,x,y,z`. Each request requires its own entry after validation. |
| `HOMING_TIMEOUT_SECONDS` | `120` | Development timeout for the homing command and verification. Confirm the appropriate value on the installed system. |
| `TELEMETRY_MAX_AGE_SECONDS` | `3` | Maximum age of a homing telemetry sample, measured from the start of its collection. |
| `HOMING_INHIBIT_FILE` | `.p1-homing-unresolved` | Local marker for an unresolved live operation. Use a stable writable location for the same P1 across restarts. |
| `DATABASE_URL` | `sqlite:///./data/easyanalysis.db` | Local SQLite URL used by rack storage and Alembic. |
| `MANUAL_JOG_ENABLED` | `false` | Opts into live manual jogging after commissioning. Also requires `MACHINE_CONTROL_ENABLED` and both validated jog speeds. |
| `MANUAL_JOG_XY_SPEED_MM_S` / `MANUAL_JOG_Z_SPEED_MM_S` | Unset | Deployment-specific manual jog speeds. The backend accepts 0.1–100 mm/s for XY and 0.1–10 mm/s for Z. Validate the settings on the actual P1. |

If the dashboard reports that physical control is disabled, check `GET /api/v1/health` for the running mode and `GET /api/v1/devices/p1/control-status` for the reason for each homing request. Settings are read at startup, and PowerShell environment variables override `.env`. For a P1 deployment that uses an in-person safety procedure, enable `HOMING_MANUAL_SAFETY_CHECK` in `.env`, list only the requests already validated on the machine, and authorize live control. Keep the unauthenticated development API on loopback and use it from the P1 operator's computer.

## P1 homing API

**`POST /api/v1/devices/p1/home`** accepts `axes` with one of `"all"`, `"x"`, `"y"`, and `"z"`.

```json
{"axes": "all"}
```

When `operator_confirmation_required` is true in control status, include `"operator_confirmed": true` only after the operator has completed the in-person safety check for that specific request. Confirmation applies to one new operation. Replaying a known idempotency key retrieves the existing acceptance record.

HTTP 202 returns the acceptance record and a `Location` header for the operation URL. A client may supply an `Idempotency-Key` header of 1 to 128 characters. Replaying the same key and axes returns the same acceptance record within the process lifetime. Changing the axes with the same key returns HTTP 409. A request without a key can start a new operation after the previous one finishes.

```json
{
  "operation_id": "b27bca83-a7db-4bb9-89e0-5be247d18633",
  "device_id": "p1",
  "axes": "all",
  "status": "accepted",
  "message": "Homing request accepted"
}
```

**`GET /api/v1/devices/p1/operations/{operation_id}`** returns HTTP 200 with the current record. The operation ID is a UUID. Status is one of `accepted`, `running`, `completed`, `failed`, or `unknown`. Timestamps are UTC ISO 8601 strings. `started_at` remains null until dispatch starts, `finished_at` remains null until the operation ends, and `error_code` is null on success.

```json
{
  "operation_id": "b27bca83-a7db-4bb9-89e0-5be247d18633",
  "device_id": "p1",
  "axes": "all",
  "status": "completed",
  "accepted_at": "2026-11-30T08:00:00Z",
  "started_at": "2026-11-30T08:00:00Z",
  "finished_at": "2026-11-30T08:00:20Z",
  "message": "Homing completed",
  "error_code": null
}
```

**`GET /api/v1/devices/p1/control-status`** returns HTTP 200. `machine_control_enabled` reflects the physical authorization setting in live mode and is false in simulation. The frontend should use the per-request `allowed` flags for button availability. `reason` is null for an allowed request. Each POST performs its own safety checks.

```json
{
  "device_id": "p1",
  "machine_control_enabled": false,
  "operator_confirmation_required": false,
  "operation_in_progress": false,
  "homing": {
    "all": {"allowed": false, "reason": "Physical control is disabled by the backend (MACHINE_CONTROL_ENABLED)."},
    "x": {"allowed": false, "reason": "Physical control is disabled by the backend (MACHINE_CONTROL_ENABLED)."},
    "y": {"allowed": false, "reason": "Physical control is disabled by the backend (MACHINE_CONTROL_ENABLED)."},
    "z": {"allowed": false, "reason": "Physical control is disabled by the backend (MACHINE_CONTROL_ENABLED)."}
  }
}
```

Request errors use this JSON envelope.

```json
{"detail": {"code": "concurrent_operation", "message": "P1 is handling an operation."}}
```

| HTTP status | Error codes |
| --- | --- |
| 403 | `machine_control_disabled`, `unvalidated_hardware`, `unsafe_conditions` |
| 404 | `operation_not_found` |
| 409 | `concurrent_operation`, `invalid_machine_state`, `unknown_operation_outcome`, `idempotency_conflict` |
| 422 | `invalid_command` |
| 503 | `device_disconnected`, `firmware_not_ready`, `stale_telemetry`, `homing_inhibit_unavailable` |

Once a request is accepted, poll the operation URL for execution errors such as `homing_failed`, `homing_timeout`, or `moonraker_communication_failure`. HTTP 202 confirms admission only.

## Backend modules

| Module | Responsibility |
| --- | --- |
| `app/main.py`, `app/config.py`, `app/schemas/homing.py` | The API, device wiring, settings, and request and response contracts. |
| `app/devices/moonraker.py`, `status.py` | Moonraker telemetry and allowlisted homing submission, plus synthetic device state. |
| `app/devices/state.py` | Application states and legal transitions, using separate inputs for firmware state and command outcomes. |
| `app/devices/commands.py` | Typed inputs for homing, movement, syringe operations, pipette ejection, sample collection, and simulated stop. |
| `app/devices/safety.py` | Command admission checks and simulated targets. Checks cover telemetry, homing, physical safety evidence, travel limits, safe height, and path clearance. |
| `app/devices/controller.py`, `homing.py`, `errors.py` | Shared operation lock, homing lifecycle, inhibit marker, and structured error codes. Logs omit command payloads and secrets. |

## State and command handling

Fresh telemetry lets the controller distinguish `DISCONNECTED`, `NOT_READY`, `UNHOMED`, and `IDLE` on command admission. `IDLE` means the device reports standby, position, and all three axes homed. Authorization and safety evidence are separate requirements. A fresh firmware error or shutdown latches `FAULT`.

The controller reserves the operation before reading telemetry. Homing can start from `UNHOMED` or `IDLE` and enters `HOMING` at dispatch. The live adapter sends one allowlisted command for the selected request. Klipper runs its existing override. Home All and Home Z both require X, Y, and Z to be reported homed. Home X and Home Y require their respective axes.

Live completion requires Moonraker's successful script response, followed by fresh Klipper telemetry reporting the expected homed axes and an idle motion state. Telemetry polling can wait for motion to settle within the homing timeout. The backend submits each dispatched command once. A valid post-command observation with missing axes produces `failed`. A timeout, lost communication, or inconclusive post-command observation produces `unknown`. [Moonraker G-code API](https://moonraker.readthedocs.io/en/latest/external_api/printer/#run-a-gcode-command) · [Klipper status reference](https://www.klipper3d.org/Status_Reference.html#idle_timeout)

The backend writes the live inhibit before submission and removes it after confirmed completion. After a failed or unknown live dispatch, an operator must reconcile the actual P1 state to determine whether the firmware is still executing, whether motion has stopped, and whether recovery is needed. Use **Review P1 Operation** in Rack Setup when rack navigation reports an unresolved operation. The live GET `/api/v1/devices/p1/operation-recovery` returns the pending operation ID and a fresh stationary position. POST the same operation ID and `operator_confirmed: true` only after inspecting the machine. Recovery issues no motion and does not change physical verification or pipette attachment. Outstanding tip transfers still require their own reconciliation procedure. When the API is unavailable, the operator can stop the backend and clear the configured marker after documenting the reconciliation, then restart. An unknown simulated outcome latches a fault for the simulator's lifetime.

### Live deployment

Run one live backend on one host for each P1. Start it with one Uvicorn worker and reload disabled.

```powershell
python -m uvicorn app.main:app --workers 1 --host 127.0.0.1 --port 8000
```

Set `HOMING_INHIBIT_FILE` to an absolute path on a writable local volume and use that same path for every attempted launch targeting this P1. Keep the same SQLite database. The backend holds an OS file lock beside the marker for its entire live lifetime. A second live backend using that path fails startup. Leave the ownership file in place between runs. Its presence is separate from the recovery marker, and the OS releases its lock when the process exits.

The asyncio operation lock, operation history, and idempotency keys are scoped to one process. A different path, a separate machine, or direct Moonraker access bypasses the local ownership check. Keep live access to one control backend and stop competing controls such as Mainsail jogs or macros during a backend operation. The recovery marker survives a restart. The existing `/status` contract is unchanged.

## P1 manual jogging

`GET /api/v1/devices/p1/jog-status` reports `allowed`, `reason`, and `operator_confirmation_required`. `POST /api/v1/devices/p1/jog` accepts `axis` (`x`, `y`, or `z`), `direction` (`negative` or `positive`), `step_mm` (0.1, 1, or 10), and `operator_confirmed`. Supply an `Idempotency-Key` for each new request. A confirmed response includes the mode and the Klipper-reported machine position. Completed requests can be replayed by key during the same backend process without issuing another move.

To try the controls without hardware, run the backend with `DEVICE_MODE=simulation` and `SIMULATION_COMMANDS_ENABLED=true`, then use **Home all axes** and choose a jog step. For a live deployment, validate the relative axis behavior and both speeds with the installed tool, fixtures, and Klipper configuration before enabling jogging. Every live jog requires an in-person confirmation that the requested path is clear. Klipper axis limits bound coordinate travel. They do not model racks, samples, or other objects along that path. [Klipper toolhead status fields](https://www.klipper3d.org/Status_Reference.html#toolhead)

Jogging takes the same operation lock as homing and rack capture. A live jog requires ready firmware, three homed axes, stationary telemetry, and an inactive job. After dispatch, the backend confirms the expected position before clearing the existing operation inhibit marker. An unconfirmed live jog leaves the marker in place and requires operator reconciliation using the homing recovery procedure above. That check uses Klipper's reported position. External controllers remain outside the backend lock.

## P1 rack API

All paths below start with `/api/v1/devices/p1/racks`.

| Method | Path after the prefix | Result |
| --- | --- | --- |
| GET | (empty) | List rack configurations. |
| GET | `/{rack_id}` | Retrieve one configuration. |
| PUT | `/{rack_id}` | Replace `name`, `rack_type`, `rows`, and `columns`. |
| PUT | `/{rack_id}/references` | Save a complete reference set and mark it taught. |
| GET | `/{rack_id}/positions/{position_id}` | Calculate one position. |
| GET | `/{rack_id}/positions` | Calculate all positions in row-major order. |
| GET | `/{rack_id}/positions/{position_id}/move-above` | Preview navigation availability and the planned target using current telemetry. |
| POST | `/{rack_id}/positions/{position_id}/move-above` | Raise to clearance as needed and move to the position's XY. |
| GET | `/{rack_id}/positions/{position_id}/lower` | Preview lowering eligibility and the Z-only target. |
| POST | `/{rack_id}/positions/{position_id}/lower` | Lower straight down to the selected taught Z from a confirmed starting position. |

The defaults are TU (4 × 6 pipette tip rack), U (2 × 6 original sample rack), and Q (4 × 5 cuvette rack). Reference fields `a1`, `a2`, and `b1` start as null. Each supplied point has numeric `x`, `y`, and `z` in millimetres. Teaching requires A1 and one additional point per active direction. Supply A2 for multiple columns and B1 for multiple rows. Position IDs are case-insensitive, and labels continue with AA after Z.

The revision increments on each saved change. A dimension change retains the reference values and resets teaching and verification. Save the reference set again to teach the new dimensions. Saving changed references records a new teaching and resets physical verification. Calculated position responses include the rack revision and always report `physically_verified: false`.

Unknown racks return HTTP 404. Invalid payloads, geometry, and position IDs return HTTP 422. Untaught racks return HTTP 409 for valid position requests. Rack writes use local storage in both modes and can succeed while P1 is disconnected. They return HTTP 409 while the backend is handling a robot operation and HTTP 503 if rack storage is unavailable. External controllers remain outside the backend operation lock.

### Supervised move above a rack position

| Setting | Default | Purpose |
| --- | --- | --- |
| `RACK_NAVIGATION_ENABLED` | `false` | Enables rack navigation after validating the settings and motion behavior. Live mode also requires `MACHINE_CONTROL_ENABLED=true`. |
| `RACK_NAVIGATION_SAFE_Z_MM` | Unset | Machine Z clearance plane. It must be within the firmware's travel limits and above the selected rack point. |
| `RACK_NAVIGATION_XY_SPEED_MM_S` | Unset | Validated speed for XY traverse. |
| `RACK_NAVIGATION_Z_SPEED_MM_S` | Unset | Validated speed for the upward lift. |
| `RACK_NAVIGATION_TOLERANCE_MM` | Unset | Allowed absolute position error on each axis. The clearance plane is enforced independently of this tolerance. |

Send `{"expected_revision":2,"operator_confirmed":true}` with the current rack revision to the move-above route. The operator must confirm the complete vertical and horizontal path is clear. The server calculates XYZ from the saved reference points and rejects additional request fields. A successful response contains `rack_id`, `position_id`, `revision`, `mode`, the planned `target` at clearance, the reported final `position`, UTC `completed_at`, and `physically_verified: false`.

The read-only GET on the same path returns HTTP 200 with `allowed`, `reason`, `reason_code`, `safe_z_mm`, `current_position`, `target`, and `lift_required`, plus `rack_id`, `position_id`, `revision`, `mode`, and `physically_verified: false`. XYZ and the configured clearance are in machine millimetres. When ready, `target.z` is the larger of current Z and configured safe Z. When blocked, `current_position`, `target`, and `lift_required` are null, and `reason` and `reason_code` explain the blocker. `safe_z_mm` is null only when unset. An unknown rack returns HTTP 404. Fetch a fresh preview for the selected position, show the reported target before seeking clearance confirmation, and submit the preview's revision with the POST. The preview reserves no movement and the POST revalidates the machine and path.

The backend validates the rack point and the endpoints of both straight segments against Klipper's rectangular travel limits. Physical clearance around fixtures and the installed tool requires the operator's in-person check. If the current Z is above the configured plane, the traverse keeps that height. When a lift is needed, the backend verifies the reported lift position and minimum height before sending XY. The endpoint never commands a descent. An unconfirmed motion leaves the existing operation inhibit marker in place for reconciliation. External controllers remain outside the backend lock.

Live mode requires references saved as live machine coordinates. Reteach or explicitly save previously untagged machine coordinates before navigating. The backend derives relative moves from fresh machine-frame telemetry and restores the prior G-code state after each segment. G-code origin offsets are compatible. Rack travel requires an uncompensated coordinate frame and rejects an active bed mesh or thermal Z adjustment, configured bed tilt or skew correction, and observed disagreement between the machine and commanded positions. This feature does not modify Klipper compensation settings. [Klipper coordinate systems](https://www.klipper3d.org/Code_Overview.html#coordinate-systems) · [Klipper G-code state reference](https://www.klipper3d.org/G-Codes.html#save_gcode_state)

To verify in simulation, enable simulated commands and rack navigation, set all four numeric settings to simulation-only values, and teach TU using the example below. Pick a simulated clearance Z above the taught points, run simulated Home All, and POST move-above for TU D6 with the returned rack revision. Check that the result has X 1 and Y 58 at the configured clearance height, and that rack D6 still reports its taught-derived Z of 29 mm. Try a stale revision and confirm HTTP 409.

For live verification, first validate the height, speeds, tolerance, and clearance envelope on the installed P1 using your established commissioning procedure. Start the updated backend with those settings, ensure the machine is homed and stationary, and retrieve the rack revision and calculated position. With the full lift and traverse path clear, submit the request from `/docs` and compare the reported final position with the observed toolhead. Confirm that the toolhead remains above the rack and the rack verification flag remains false.

### Supervised vertical travel

- **Lower to Position** accepts `{"expected_revision":2,"operator_confirmed":true}` at `POST /api/v1/devices/p1/racks/TU/positions/A1/lower`. Use the selected rack's current revision. The backend requires P1 to be at or above the configured safe Z and within the configured XY tolerance of the selected position. It keeps the actual starting XY and moves to the saved rack Z.
- **Return to Safe Height** accepts `{"operator_confirmed":true}` at `POST /api/v1/devices/p1/raise-to-safe-height`. It raises only Z when below the configured plane. At or above that plane, it returns the observed position with `moved: false`.

The read-only GET on each path returns HTTP 200 with `allowed`, `reason`, `reason_code`, `mode`, `safe_z_mm`, `current_position`, `target`, `movement_required`, and `physically_verified: false`. Lowering also returns `rack_id`, `position_id`, and `revision`. Positions use machine XYZ in millimetres. When blocked, `current_position`, `target`, and `movement_required` are null. If P1 is ready and already at or above safe Z, the raise preview reports `allowed: true`, `movement_required: false`, and the current position as the target. Fetch a fresh preview for the selected operation, show the target before asking the operator to confirm clearance, and send the lower preview's `revision` as `expected_revision` in the POST. The preview sends no movement commands and the POST revalidates the operation.

Both operations require ready, homed, stationary telemetry and explicit confirmation of the vertical path. They share the navigation enablement, machine limits, operation lock and reconciliation marker. Use the existing `RACK_NAVIGATION_Z_SPEED_MM_S` setting and physically validate it before live use. A successful response includes the planned `target`, final reported `position`, `moved`, and `physically_verified: false`. Use Return to Safe Height before requesting another descent from clearance.

To verify in simulation, enable simulated commands and rack navigation and use the simulated rack setup above. Move Above the selected position, lower using the same rack revision, then raise to safe height. Confirm that only Z changes during the last two requests. Repeat the raise and confirm it returns `moved: false`.

### Move directly to a pipette position

Use the read-only `GET /api/v1/devices/p1/racks/{rack_id}/positions/{position_id}/move-to` to see eligibility, `travel_z_mm`, and the final machine XYZ `target`. The POST on that path requires `expected_revision` and `operator_confirmed: true` for the whole lift, traverse, and descent. With no source position, travel uses the configured safe Z and finishes at the taught Z.

For transfers within the same pipette tip rack, supply `from_position_id` as a GET query parameter and include the same value in the POST body. The backend checks that current XYZ matches that saved source. It then lifts to 10 mm above the higher of the current, taught source, and taught destination heights, traverses, and lowers to the destination. Confirm the local path is clear for the installed tools and fixtures. Use a fresh preview and a new confirmation after a failed or stale request. Each segment must finish and pass telemetry checks before the next segment begins.

### Supervised sample and cuvette approach

| Action | Use and checks |
| --- | --- |
| U and Q `approach`, `move-to`, or `lower` | Working-position movement. All three require the current rack revision, live teaching, verified working heights for that revision, a confirmed attached tip, and operator path clearance. |
| `move-above` | Supervised clearance travel. Requires current taught revision and operator path clearance. Maintains safe Z throughout horizontal travel. |
| `jog` | Supervised manual positioning. Checks telemetry, machine limits, the coordinate frame, and explicit path clearance. In normal live mode, horizontal and descending jogs require a configured safe Z and stay at or above it. Upward Z remains available within validated limits. |
| `raise-to-safe-height` | Supervised vertical retraction with path confirmation. |
| `operation-recovery` | Operator review and acknowledgement of uncertain motion. Issues no movement. |

For teaching that requires low-clearance jogging, stop the live backend and set `P1_LOW_CLEARANCE_MAINTENANCE_ENABLED=true` before restarting. Inspect each jog path in person, use the existing rack teaching capture, and retract the toolhead after teaching. U and Q working descents are disabled throughout this mode. Turn the setting off and restart before using those positions for work. If motion is uncertain, use the appropriate recovery procedure before jogging. The backend checks the reported position, machine limits, and the configured clearance plane. The operator checks clearance around the actual pipette, racks, and fixtures.

- `POST /api/v1/devices/p1/racks/U/positions/{position_id}/approach` approaches an original sample bottle.
- `POST /api/v1/devices/p1/racks/Q/positions/{position_id}/approach` approaches a destination cuvette.
- `POST /api/v1/devices/p1/raise-to-safe-height` retracts vertically with `{"operator_confirmed":true}`. When the toolhead is at or above safe Z it stays at the observed height.

Both approach endpoints accept `expected_revision` and `operator_confirmed: true` for the whole lift, traverse, and descent. They return the rack and position IDs, revision, mode, planned `target`, final reported `position`, travel Z, completion time, and `physically_verified: false`. Use the existing read-only `GET .../positions/{position_id}/move-to` for eligibility and target coordinates before asking for clearance. The generic `move-to` and `lower` paths apply the same working-height and attachment checks for U and Q. Move Above remains available for travel at clearance height.

Teach U and Q with the installed pipette at the desired working heights. Physically validate the calculated working positions for each rack with the validated container setup. In `.env`, set `P1_SAMPLE_WORKING_HEIGHT_VERIFIED_REVISION` for U and `P1_CUVETTE_WORKING_HEIGHT_VERIFIED_REVISION` for Q to the corresponding verified rack revisions, then restart. Leave a setting unset until its rack has been checked. A rack revision change requires verification again. Working Z comes from the rack's taught geometry. If the current taught coordinates describe a different plane, teach the working positions before enabling approach.

Live operation requires machine control, the existing rack navigation safe Z, XY and Z speeds, positioning tolerance, and a confirmed attached pipette from TU. In a separate simulation database, teach synthetic positions, configure their revisions, enable simulation commands and rack navigation, and set `P1_SIMULATED_WORKING_TIP_ATTACHED=true`. Simulation uses a synthetic attachment state for these approaches.

After a motion command is acknowledged, the backend retries transient telemetry reads within its confirmation deadline. It waits for fresh, stationary telemetry at the expected position before proceeding and sends each motion command once. An unconfirmed movement stops the sequence and leaves the operation inhibit in place. The error reports the failed check when available. Follow the existing P1 recovery procedure before trying another command. Successful approach and retraction leave tip inventory unchanged.

### Capture toolhead coordinates for teaching

`GET /api/v1/devices/p1/toolhead-position` returns a read-only sample in millimetres. A successful live response has this shape.

```json
{
  "device_id": "p1",
  "mode": "live",
  "coordinate_frame": "klipper_machine",
  "coordinates": {"x": 12.5, "y": 23, "z": 34},
  "homed_axes": ["x", "y", "z"],
  "captured_at": "2026-01-01T12:00:00Z",
  "firmware_state": "ready",
  "stationary": true,
  "job_state": "standby",
  "physically_verified": false
}
```

In live mode, the backend queries Klipper through Moonraker while holding the P1 operation lock. It requires fresh telemetry, ready firmware, all three axes homed, an inactive job, zero toolhead velocity, and settled motion. `coordinates` comes from Klipper's `toolhead.position` in the configured Cartesian machine frame. Changes to the G-code origin do not shift these coordinates. `captured_at` is the UTC start of the backend's telemetry read. The capture reflects Klipper's reported position. [Klipper coordinate systems](https://www.klipper3d.org/Code_Overview.html#coordinate-systems) · [Moonraker printer objects](https://moonraker.readthedocs.io/en/latest/printer_objects/#toolhead)

The endpoint returns HTTP 409 for an unhomed, moving, busy, or unreconciled P1 and HTTP 503 for disconnected, unready, stale, or invalid telemetry. Simulation requires simulated X, Y, and Z homing and labels captures with `mode: "simulation"` and `coordinate_frame: "simulated_machine"`. The operation lock covers backend-controlled operations. An external controller can start an operation independently after the telemetry sample.

Collect a capture for each required reference and send each complete response object as the value of the corresponding `a1`, `a2`, or `b1` field in the existing references PUT. The PUT checks mode and coordinate frame, then extracts XYZ for storage. For manually entered XYZ in live mode, include `"manual_machine_coordinates": true` only when you have independently established the coordinates in the Klipper machine frame. Live mode rejects simulated capture objects and treats rack references saved in simulation as untaught. Older stored references have `reference_mode: null` because their origin was not recorded.

To verify on a connected P1, open `/docs` with the machine already fully homed and stationary. Call the GET and compare its XYZ with the machine-frame toolhead readout. Confirm that retrieving the rack before and after the GET shows the same revision. Repeat at each required reference using your normal operator procedure, then submit all captures together using the references PUT. Verify that the revision increases and the resulting rack positions still report `physically_verified: false`.

### Verify in simulation

Start Uvicorn using a separate SQLite database for the check.

```powershell
$env:DEVICE_MODE = "simulation"
$simulationDatabase = Join-Path $env:TEMP ("p1-racks-" + [guid]::NewGuid() + ".db")
$env:DATABASE_URL = "sqlite:///" + ($simulationDatabase -replace '\\', '/')
python -m alembic upgrade head
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

1. Open `http://127.0.0.1:8000/docs` and list the racks. All references should be null on a fresh file.
2. Save the synthetic reference set below with `PUT /api/v1/devices/p1/racks/TU/references`.
3. Retrieve TU position D6. Expect `{"x":1,"y":58,"z":29}` under `coordinates` and `physically_verified: false`. Retrieve all TU positions and confirm the list has 24 entries.
4. Restart Uvicorn from the same PowerShell session and retrieve D6 again. Update TU with `{"name":"Pipette tip rack","rack_type":"pipette_tip","rows":3,"columns":6}`. The revision should increase, `taught` should become false, and a request for A1 should return HTTP 409 until you save the references again.
5. To verify the capture endpoint, call it before simulated homing and expect HTTP 409. With simulated commands enabled, complete a simulated Home All and retry. Expect `mode: "simulation"` and `coordinate_frame: "simulated_machine"`.

```json
{"a1":{"x":10,"y":20,"z":30},"a2":{"x":13,"y":24,"z":31},"b1":{"x":2,"y":26,"z":28}}
```

## Rack database

SQLite is the source of rack configuration, reference coordinates, teaching provenance, revisions, and verification status. The default database is `data/easyanalysis.db` relative to the backend working directory. Set `DATABASE_URL` in the environment or `.env` to select a different local SQLite file. The engine creates the parent directory as needed and enables foreign keys for every connection.

Run these commands from the backend directory with the virtual environment activated. For an existing installation, stop the backend and back up the database before upgrading.

```powershell
python -m pip install -e ".[dev]"
python -m alembic upgrade head
python -m alembic current
```

Revision `0002_drop_rack_import_receipt` drops only the retired import receipt table. On a fresh database, start the backend after the upgrade to initialize the default racks. Keep the original JSON snapshot offline as `.p1-racks.json.bak`. If it is stored in the backend directory, verify its fingerprint with `certutil -hashfile .p1-racks.json.bak SHA256`. The app reads and writes rack configuration in SQLite.

### P1 pipette tip inventory

Revision `0003_tip_inventory` adds inventory for racks with type `pipette_tip`. Run `python -m alembic upgrade head` before using the endpoints.

- `GET /api/v1/devices/p1/racks/{rack_id}/tip-inventory` returns the rack ID, `rack_revision`, its current `positions` in row order, and any recorded `out_of_bounds` positions. Each position includes `rack_id`, `position_id`, `status`, and `updated_at` in UTC. Positions with no inventory record show `unknown` with `updated_at: null`.
- `PUT /api/v1/devices/p1/racks/{rack_id}/tip-inventory/{position_id}` returns the updated position. Send the action, the current rack revision, and confirmation after physically completing the change.

```json
{"action": "load", "expected_revision": 1, "operator_confirmed": true}
```

`load` confirms an available tip, `replace` confirms a fresh tip, and `remove` records an empty position. A used position requires replacement before it can become available. An in-use position, an active backend machine operation, or an outdated rack revision returns HTTP 409. Inventory updates issue no motion commands.

Shrinking a rack retains previous inventory records and shows excluded records under `out_of_bounds`. Expanding the rack restores the last recorded state for those slots with its original timestamp. Slots with no record start as unknown. Simulation can view inventory and rejects inventory writes.

### Supervised P1 tip pickup and return

Run `python -m alembic upgrade head` before starting the backend. Revision `0004_tip_attachment` stores one P1 attachment or reserved TU slot. Use a single backend process for this P1 and keep the operation inhibit file in a stable location across restarts. External controllers remain outside the backend operation lock.

Set `P1_TIP_TRANSFER_ENABLED=true` only after physically validating TU's pickup and return path, the navigation speeds, and the `EJECT_PIPETTE` macro. It shares live machine authorization, valid live TU references, navigation safe Z, XY and Z speeds, and tolerance. Pickup uses taught Z. Set `P1_TIP_RETURN_Z_OFFSET_MM` only if a validated return height differs from taught Z. The offset is added to taught Z and defaults to zero. The ejector macro must actuate the ejector with the toolhead stationary and finish its actuation before the script acknowledges completion.

| Method and path (under `/api/v1/devices/p1`) | Request and result |
| --- | --- |
| `GET /tip-attachment` | Read the attachment's status, mode, original `position_id`, `rack_revision`, `operation`, `operation_id`, and last update time. |
| `POST /racks/TU/positions/{position_id}/pick-up-tip` | Send `expected_revision` and `operator_confirmed: true` after inspecting path clearance. Requires an available slot and a confirmed empty toolhead. Returns `awaiting_confirmation` after retracting. |
| `POST /return-tip` | Send the same fields. Return resolves the original slot from the confirmed attachment, ejects, then retracts. Returns `awaiting_confirmation`. |
| `POST /tip-attachment/confirm` | Send `operation_id` and `successful` after physically checking attachment or release and seating. Success records `in_use` on pickup and `used` on return. A failed check records `unresolved` and makes the slot `unknown`. |
| `POST /tip-attachment/reconcile` | Send `operator_confirmed: true`, `outcome` (`empty`, `attached`, or `returned`), and the outstanding `operation_id` when present. Inspect the machine and original slot first. An empty toolhead with uncertain slot contents leaves the slot `unknown`. |

On first use the attachment state is `unknown`. Inspect the stationary machine and reconcile it to `empty` before pickup. Once pickup and return have both been validated on the physical machine, confirm an available TU slot via the inventory API, run pickup, verify attachment, and confirm the result. Run return, verify seating at the same slot, and confirm the result. Inspect the resulting inventory in `/docs` or with the inventory GET.

If a transfer times out or is interrupted, inspect the attachment and the original slot before reconciling. The backend preserves the reservation, marks the affected inventory `unknown`, and requires reconciliation before further automatic transfer. The reconciliation endpoint checks that P1 is ready and stationary, clears only the inhibit belonging to that transfer, and issues no movement. If a different operation owns the inhibit, follow the existing reconciliation procedure for that operation.

### Supervised P1 automation dry run

Run `python -m alembic upgrade head` before starting the backend. Migration `0005_p1_automation_journal` records the latest run for each operating mode. It preserves the rack, reference, inventory, and attachment tables.

The backend validates TU, U, and Q before pickup. It then reserves P1 through pickup and attachment confirmation, sample approach and retraction, cuvette approach and retraction, and return and seating confirmation. Aspiration and dispensing appear in `skipped_steps`. A failure stops subsequent commands. An interrupted run is recorded as unresolved on restart and requires the existing recovery procedure before further motion when the motion or tip outcome is uncertain.

Live operation uses the existing controls, safe Z, approved U/Q working revisions, and `P1_TIP_TRANSFER_ENABLED`. Start with a confirmed empty toolhead and an available TU slot. Disable low-clearance maintenance before starting. Simulation uses simulated teaching and homing, the configured synthetic working revisions, and an isolated synthetic tip at the chosen TU slot. It uses the two confirmation stages without modifying live tip inventory or invoking Moonraker.

| Method and path (under `/api/v1/devices/p1`) | Contract |
| --- | --- |
| `POST /automation` | Accepts the three positions, revisions and operator clearance. Returns HTTP 202 after preflight or a validation error before motion. |
| `GET /automation` | Returns the current or most recent run in this mode, or null before the first run. Poll for step, completion, skipped steps, confirmation, and errors. |
| `POST /automation/{run_id}/confirm` | When `waiting_for_confirmation` is true, use `confirmation_operation_id` as `operation_id` and send `successful` after physically inspecting the outcome. Returns HTTP 202. |
| `POST /automation/{run_id}/stop` | Requests a stop before the next command. Returns HTTP 202 with `stop_requested` and `motion_may_be_active`. Keep polling until the worker reaches a terminal state. |

```json
{
  "tu": {"position_id": "A1", "expected_revision": 2},
  "u": {"position_id": "A2", "expected_revision": 2},
  "q": {"position_id": "B2", "expected_revision": 2},
  "operator_confirmed": true
}
```

The stop request does not interrupt a submitted Klipper command. `motion_may_be_active` means a movement stage is still executing or the backend has not established its outcome. An unconfirmed pickup or return stays available in the existing tip inspection and reconciliation workflow once the run releases the operation lock. During a run, send confirmations through the automation endpoint so the machine stays reserved. Start a new run explicitly after recovery.

### Back up and recover

Use the SQLite backup API to copy the database. Replace the source filename if you use a custom URL.

```powershell
@'
from contextlib import closing
from pathlib import Path
import sqlite3

backup = Path("data/easyanalysis.backup.db")
with backup.open("xb"):
    pass
with (
    closing(sqlite3.connect("file:data/easyanalysis.db?mode=ro", uri=True)) as source,
    closing(sqlite3.connect(backup)) as destination,
):
    source.backup(destination)
'@ | python -
```

To restore a database backup, stop the backend and copy the backup to a fresh filename. Setting the URL to the restored copy keeps the current database available for inspection.

```powershell
$restoredRackDatabase = "data/easyanalysis.restored.db"
if (Test-Path -LiteralPath $restoredRackDatabase) { throw "Choose a fresh restore filename." }
Copy-Item -LiteralPath "data/easyanalysis.backup.db" -Destination $restoredRackDatabase
$env:DATABASE_URL = "sqlite:///./$restoredRackDatabase"
python -m alembic upgrade head
```

Use that URL in `.env` before restarting. Keep regular SQLite backups to recover teaching and configuration changes made after cutover.

```powershell
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

## Checks

```powershell
.\.venv\Scripts\python.exe -m ruff check .
.\.venv\Scripts\python.exe -m ruff format --check .
.\.venv\Scripts\python.exe -m pytest -v
.\.venv\Scripts\python.exe -m mypy app
```

## Scope and limitations

Before authorizing live homing, confirm the active Klipper `homing_override` and validate each allowed request on the actual hardware. Validate X and Y sensorless homing, the approach to the inductive Z probe, clearance around the cooling stand, and the behavior of both Home All and Home Z from their documented starting conditions. Review the active Z homing direction, multiple probe offset definitions, and relative Z-minus-five movement as part of that validation. The firmware retains responsibility for the full sequence.

Live homing requires either the operator's per-request confirmation of a completed in-person safety check or an integration that supplies fresh, procedure-specific physical safety evidence to the controller. A deployment that provides both requires both. Independently validate physical emergency stops and interlocks. This local-development API has no user authentication. Liquid-handling HTTP endpoints are outside this implementation.

All tests use simulation or mocked Moonraker communication.
