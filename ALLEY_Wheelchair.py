"""ALLEY Mobility Jetson command bridge with configurable MCP4725 profiles.

Two-axis joystick emulation (keyboard/dashboard -> MCP4725 -> wheelchair):
  MCP1 drives the Y axis (throttle):  forward / backward
  MCP2 drives the X axis (steering):  left / right
  Both lines rest at 2.5 V when nothing is held (STOP / key released).

One shared movement setpoint sets how far the commanded axis deflects from
neutral. It starts at 1.0 V, so W/S/A/D each deflect their own axis by 1.0 V
by default (forward 1.5 V, backward 3.5 V, left 1.5 V, right 3.5 V on a 5 V
DAC). E raises the setpoint and Q lowers it by the current increment, which
starts at 0.1 V, and R cycles that increment between 0.1 V, 1.0 V and 0.01 V.
The setpoint runs from 0.0 V to 5.0 V, so the whole WASD group gets stronger
or weaker together.

Only the axis being commanded leaves neutral, so W/S never deflect the
steering line and A/D never deflect the throttle line. The axis assignment,
neutral, default setpoint and step size are calibration constants near the top
of this file (MCP1_AXIS, MCP2_AXIS, AXIS_NEUTRAL, DEFAULT_MOVEMENT_VOLTAGE,
VOLTAGE_STEPS); they are checked for consistency at startup, and you should
still verify them against the measured joystick harness before connecting the
chair controller.

Selectable output ceiling:
  3.3 V mode: any setpoint above 3.3 V is capped at 3.3 V.
  5.0 V mode: setpoints are capped at 5.0 V.
The actual MCP4725 VDD is a separate hardware value supplied with --dac-vdd;
no requested output can exceed the configured physical DAC VDD. With the
default 1.0 V deflection the side above neutral asks for 3.5 V, so it reads
3.3 V in the default profile until the ceiling is raised; the side below
neutral (1.5 V) is unaffected.

IMPORTANT: DAC outputs are disabled unless --enable-dac is supplied and a
human confirms startup. Before connecting to a wheelchair controller, verify
both joystick-neutral inputs, DAC supply, I2C voltage levels, output mapping,
and a separate physical emergency-power disconnect. This is bench/control
integration software, not a safety-rated wheelchair controller.

Browser keyup sends STOP immediately. The Jetson terminal's basic text input
does not report key-release events, so terminal WASD relies on the watchdog
and returns to STOP after the configured timeout once key-repeat input ceases.
"""
from __future__ import annotations

import argparse
import asyncio
import fcntl
import hmac
import ipaddress
import json
import math
import os
import select
import signal
import socket
import sys
import threading
import time
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit
from pathlib import Path
from typing import Any

try:
    from websockets.asyncio.server import serve
except ImportError:  # Compatibility with older Ubuntu/Jetson websockets packages.
    from websockets import serve  # type: ignore

try:
    import termios
    import tty
except ImportError:
    termios = None  # type: ignore
    tty = None  # type: ignore

BASE_DIR = Path(__file__).resolve().parent
HTTP_HOST = "0.0.0.0"
HTTP_PORT = 8010  # Dashboard page origin; must match index.html's "PORT 8010" label.
WEBSOCKET_PORT = 8011  # Must match index.html's default WebSocket port field.
WATCHDOG_SECONDS = 0.85

# Non-interactive way to give the arming acknowledgment (see --confirm-arm).
ARM_CONFIRM_PHRASE = "VERIFIED-2P5V-NEUTRAL-AND-SECURED"
ARM_CONFIRM_ENV = "ALLEY_CONFIRM_ARM"
ALLOWED_DIRECTIONS = {"forward", "backward", "left", "right", "stop"}
TERMINAL_KEYS = {
    "w": "forward",
    "a": "left",
    "s": "backward",
    "d": "right",
    " ": "stop",
    "x": "stop",
}

# MCP4725 fast-write interface. These are defaults only; verify bus and
# addresses with the boards connected and the wheelchair control harness isolated.
I2C_SLAVE = 0x0703

# --- Joystick emulation map -------------------------------------------------
# One MCP4725 per joystick axis. Every axis rests at AXIS_NEUTRAL; a direction
# deflects only its own axis by the shared movement setpoint, either below
# neutral (-1) or above it (+1). Calibrate AXIS_NEUTRAL, the default setpoint
# and the step against the chair's joystick harness before wiring the
# controller.
AXIS_NEUTRAL = 2.5
AXES = ("x", "y")
DEFAULT_MOVEMENT_VOLTAGE = 1.0  # default deflection for every key, in volts
VOLTAGE_STEPS = (0.1, 1.0, 0.01)  # increments E/Q apply; R cycles through them
voltage_step = VOLTAGE_STEPS[0]
MOVEMENT_VOLTAGE_MIN = 0.0
MOVEMENT_VOLTAGE_MAX = 5.0
movement_voltage = DEFAULT_MOVEMENT_VOLTAGE
DIRECTION_AXIS: dict[str, tuple[str, float]] = {
    "forward": ("y", -1.0),
    "backward": ("y", 1.0),
    "left": ("x", -1.0),
    "right": ("x", 1.0),
}
VOLTAGE_UP_KEY = "e"
VOLTAGE_DOWN_KEY = "q"
VOLTAGE_STEP_KEY = "r"
CYCLE_STEP = object()  # terminal queue marker: the R key was pressed
# Which MCP4725 drives which axis. Swap the two values if the harness is wired
# the other way around; nothing else needs to change.
MCP1_AXIS = "y"  # MCP1 (0x60): throttle line, forward/backward
MCP2_AXIS = "x"  # MCP2 (0x61): steering line, left/right


def validate_axis_map() -> None:
    """Reject an inconsistent calibration table at startup, never mid-drive."""
    if {MCP1_AXIS, MCP2_AXIS} != set(AXES):
        raise RuntimeError(
            "MCP1_AXIS/MCP2_AXIS must name the two axes "
            f"({', '.join(sorted(AXES))}); "
            f"got MCP1={MCP1_AXIS!r}, MCP2={MCP2_AXIS!r}"
        )
    missing = {"forward", "backward", "left", "right"} - set(DIRECTION_AXIS)
    if missing:
        raise RuntimeError(f"DIRECTION_AXIS has no entry for: {', '.join(sorted(missing))}")
    for direction, (axis, sign) in DIRECTION_AXIS.items():
        if axis not in AXES:
            raise RuntimeError(f"DIRECTION_AXIS[{direction!r}] names an unknown axis: {axis!r}")
        if sign not in (-1.0, 1.0):
            raise RuntimeError(f"DIRECTION_AXIS[{direction!r}] sign must be -1 or 1: {sign}")
    if not MOVEMENT_VOLTAGE_MIN <= DEFAULT_MOVEMENT_VOLTAGE <= MOVEMENT_VOLTAGE_MAX:
        raise RuntimeError(
            f"DEFAULT_MOVEMENT_VOLTAGE must be {MOVEMENT_VOLTAGE_MIN}..{MOVEMENT_VOLTAGE_MAX} V; "
            f"got {DEFAULT_MOVEMENT_VOLTAGE}"
        )
    if not VOLTAGE_STEPS or any(step <= 0 for step in VOLTAGE_STEPS):
        raise RuntimeError(
            f"VOLTAGE_STEPS must be a non-empty tuple of positive steps; got {VOLTAGE_STEPS}"
        )


validate_axis_map()

VOLTAGE_MODES = {"3.3", "5.0"}
current_voltage_mode = "3.3"
configured_dac_vdd = 5.0

clients: set[Any] = set()
BRIDGE_TOKEN = ""
ALLOWED_NETWORKS: list[ipaddress._BaseNetwork] = []
current_direction = "stop"
current_source = "startup"
last_command_at = time.monotonic()
sequence_number = 0
shutdown_event = threading.Event()
dac_pair: "MCP4725Pair | None" = None


def json_message(message_type: str, **fields: Any) -> str:
    return json.dumps({"type": message_type, **fields}, separators=(",", ":"))


def address_is_allowed(address: str) -> bool:
    try:
        peer_ip = ipaddress.ip_address(str(address).split("%")[0])
    except ValueError:
        return False
    return peer_ip.is_loopback or any(peer_ip in network for network in ALLOWED_NETWORKS)


class LANOnlyDashboardHandler(SimpleHTTPRequestHandler):
    """Serve only the dashboard to devices on the configured local subnet."""

    def do_GET(self) -> None:
        peer = self.client_address[0]
        if not address_is_allowed(peer):
            self.send_error(403, "Same-LAN clients only")
            return
        requested_path = urlsplit(self.path).path
        if requested_path in ("/", "/index.html"):
            try:
                page = (BASE_DIR / "index.html").read_bytes()
            except OSError:
                self.send_error(500, "Dashboard file unavailable")
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(page)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(page)
        elif requested_path == "/health":
            payload = json_message(
                "health", service="alley-wheelchair", status="ok",
                websocket_port=WEBSOCKET_PORT,
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(payload)
        else:
            self.send_error(404, "Not found")

    def log_message(self, fmt: str, *args: Any) -> None:
        print(f"[HTTP] {self.client_address[0]} - {fmt % args}", flush=True)


class MCP4725Pair:
    """Writes volatile DAC values to two MCP4725s over Linux I2C."""

    def __init__(self, bus_number: int, address1: int, address2: int, vdd: float) -> None:
        if address1 == address2:
            raise ValueError("MCP4725 boards must have different I2C addresses")
        if not (0x03 <= address1 <= 0x77 and 0x03 <= address2 <= 0x77):
            raise ValueError("I2C addresses must be valid 7-bit addresses")
        if vdd <= 0:
            raise ValueError("DAC VDD must be greater than zero")
        self.bus_number = bus_number
        self.address1 = address1
        self.address2 = address2
        self.vdd = vdd
        self.path = f"/dev/i2c-{bus_number}"
        self.fd = os.open(self.path, os.O_RDWR)

    def _write_voltage(self, address: int, volts: float) -> None:
        if volts < 0 or volts > self.vdd:
            raise ValueError(f"Requested {volts:.3f} V is outside DAC VDD range 0..{self.vdd:.3f} V")
        # MCP4725 fast-mode write: byte1 = C2 C1 PD1 PD0 D11..D8, byte2 = D7..D0.
        # C2/C1 must be 0,0 for this command and PD1/PD0 are 0,0 for normal
        # output, so byte1 is just the top data nibble. ORing in a command bit
        # (e.g. 0x40) selects the 3-byte "write DAC register" command instead,
        # and the device discards this 2-byte frame without updating VOUT.
        code = max(0, min(4095, round((volts / self.vdd) * 4095)))
        first = (code >> 8) & 0x0F
        second = code & 0xFF
        fcntl.ioctl(self.fd, I2C_SLAVE, address)
        written = os.write(self.fd, bytes((first, second)))
        if written != 2:
            raise OSError(f"Short I2C write to MCP4725 0x{address:02X}")

    def write_pair(self, volts1: float, volts2: float) -> None:
        # Both values are validated before either device is updated.
        for value in (volts1, volts2):
            if value < 0 or value > self.vdd:
                raise ValueError(f"Requested voltage outside DAC VDD range 0..{self.vdd:.3f} V")
        self._write_voltage(self.address1, volts1)
        self._write_voltage(self.address2, volts2)

    def close(self) -> None:
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None  # type: ignore[assignment]


def hardware_status() -> str:
    return "enabled" if dac_pair is not None else "disabled"


def effective_voltage_cap() -> float:
    """Selected mode cap, limited again by the measured/configured DAC VDD."""
    return min(float(current_voltage_mode), configured_dac_vdd)


def get_voltage_pair(direction: str) -> tuple[float, float]:
    """Return the (MCP1, MCP2) volts for one direction.

    The commanded axis is deflected from neutral by the shared movement
    setpoint; the other axis stays at AXIS_NEUTRAL, so the two joystick lines
    stay independent. Unknown directions and STOP rest at neutral on both axes.
    """
    axis_volts: dict[str, float] = {axis: AXIS_NEUTRAL for axis in AXES}
    axis_and_sign = DIRECTION_AXIS.get(direction)
    if axis_and_sign is not None:
        axis, sign = axis_and_sign
        axis_volts[axis] = AXIS_NEUTRAL + (sign * movement_voltage)
    cap = effective_voltage_cap()
    return (
        max(0.0, min(axis_volts[MCP1_AXIS], cap)),
        max(0.0, min(axis_volts[MCP2_AXIS], cap)),
    )


def public_voltage_map() -> dict[str, list[float]]:
    return {name: list(get_voltage_pair(name)) for name in sorted(ALLOWED_DIRECTIONS)}


def describe_voltage_map() -> str:
    """Render the map for console output, so the printed values cannot go stale."""
    order = ("forward", "backward", "left", "right", "stop")
    parts = []
    for direction in order:
        volts1, volts2 = get_voltage_pair(direction)
        label = "RELEASE/STOP" if direction == "stop" else direction.upper()
        parts.append(f"{label} {volts1:.2f}/{volts2:.2f} V")
    return " | ".join(parts)


def apply_dac_direction(direction: str) -> None:
    """Apply the current mode's pair only when DAC output is explicitly armed."""
    if dac_pair is None:
        return
    pair = get_voltage_pair(direction)
    try:
        dac_pair.write_pair(*pair)
        print(
            f"[DAC] {direction.upper()} ({current_voltage_mode} V mode) -> "
            f"MCP1={pair[0]:.3f} V, MCP2={pair[1]:.3f} V",
            flush=True,
        )
    except Exception as exc:
        print(f"[DAC ERROR] {exc}; attempting 2.5/2.5 V STOP", flush=True)
        try:
            dac_pair.write_pair(*get_voltage_pair("stop"))
        except Exception as stop_exc:
            print(f"[DAC CRITICAL] STOP write also failed: {stop_exc}", flush=True)
        raise


async def broadcast(message: str) -> None:
    if not clients:
        return
    stale: list[Any] = []
    for client in list(clients):
        try:
            await client.send(message)
        except Exception:
            stale.append(client)
    for client in stale:
        clients.discard(client)


async def change_movement_voltage(delta: float, source: str) -> None:
    """Step the shared movement setpoint by delta volts and re-apply it.

    E asks for one step up and Q one step down, using the increment R selects.
    """
    global movement_voltage
    previous = movement_voltage
    movement_voltage = min(
        MOVEMENT_VOLTAGE_MAX,
        max(MOVEMENT_VOLTAGE_MIN, round(movement_voltage + delta, 3)),
    )
    try:
        apply_dac_direction(current_direction)
    except Exception as exc:
        movement_voltage = previous
        print(f"[VOLT ERROR] {exc}; setpoint unchanged at {previous:.1f} V", flush=True)
        return
    print(
        f"[VOLT] Movement setpoint {previous:.2f} -> {movement_voltage:.2f} V ({source}): "
        f"{describe_voltage_map()}",
        flush=True,
    )
    await broadcast(json_message(
        "voltage_state", movement_voltage=movement_voltage,
        voltage_step=voltage_step, voltage_map=public_voltage_map(), source=source,
    ))


def cycle_voltage_step() -> float:
    """Advance R to the next entry in VOLTAGE_STEPS and return it."""
    global voltage_step
    index = VOLTAGE_STEPS.index(voltage_step)
    voltage_step = VOLTAGE_STEPS[(index + 1) % len(VOLTAGE_STEPS)]
    return voltage_step


async def change_voltage_step(source: str) -> None:
    """Cycle the E/Q increment and tell every dashboard about it."""
    step = cycle_voltage_step()
    print(f"[VOLT] Increment is now {step:g} V ({source})", flush=True)
    await broadcast(json_message(
        "voltage_step_state", voltage_step=step,
        movement_voltage=movement_voltage, source=source,
    ))


def set_state(direction: str, source: str) -> bool:
    """Update command state; write DAC only when explicitly armed."""
    global current_direction, current_source, last_command_at
    changed = direction != current_direction or source != current_source
    current_direction = direction
    current_source = source
    last_command_at = time.monotonic()
    if changed:
        apply_dac_direction(direction)
    return changed


async def websocket_handler(websocket: Any, path: str | None = None) -> None:
    global current_voltage_mode
    peer = "unknown"
    authenticated = False
    try:
        remote = getattr(websocket, "remote_address", None)
        if remote:
            peer = str(remote[0])
            try:
                peer_ip = ipaddress.ip_address(str(remote[0]).split("%")[0])
            except ValueError:
                await websocket.close(code=1008, reason="Invalid client address")
                return
            in_allowed_lan = peer_ip.is_loopback or any(peer_ip in network for network in ALLOWED_NETWORKS)
            if not in_allowed_lan:
                print(f"[SECURITY] Rejected client outside configured Jetson LAN subnets: {peer}", flush=True)
                await websocket.close(code=1008, reason="Same-LAN clients only")
                return

        # The browser sends the shared, per-install token only after the
        # WebSocket is established. No movement commands are accepted first.
        await websocket.send(json_message("auth_required", method="shared_token"))
        try:
            raw_auth = await asyncio.wait_for(websocket.recv(), timeout=10)
            auth_data = json.loads(raw_auth) if isinstance(raw_auth, str) else {}
        except (asyncio.TimeoutError, json.JSONDecodeError, Exception) as exc:
            print(f"[SECURITY] Authentication handshake failed from {peer}: {exc.__class__.__name__}", flush=True)
            await websocket.close(code=1008, reason="Authentication required")
            return

        supplied_token = auth_data.get("token", "") if isinstance(auth_data, dict) and auth_data.get("type") == "auth" else ""
        if not isinstance(supplied_token, str) or not hmac.compare_digest(supplied_token, BRIDGE_TOKEN):
            print(f"[SECURITY] Rejected invalid dashboard token from {peer}", flush=True)
            try:
                await websocket.send(json_message("auth_error", message="Invalid local bridge token"))
            finally:
                await websocket.close(code=1008, reason="Invalid token")
            return

        authenticated = True
        clients.add(websocket)
        await websocket.send(json_message("auth_ok", message="Authenticated over local LAN"))
        await websocket.send(json_message(
            "hello",
            direction=current_direction,
            source=current_source,
            hardware_output=hardware_status(),
            watchdog_seconds=WATCHDOG_SECONDS,
            terminal_keys=bool(sys.stdin.isatty()),
            message="Jetson bridge connected; DAC output " + hardware_status(),
            voltage_mode=current_voltage_mode,
            movement_voltage=movement_voltage,
            voltage_step=voltage_step,
            voltage_cap=effective_voltage_cap(),
            dac_vdd=configured_dac_vdd,
            voltage_map=public_voltage_map(),
        ))
        print(f"[LINK] Authenticated dashboard connected from {peer}", flush=True)

        async for raw in websocket:
            if not isinstance(raw, str) or len(raw) > 4096:
                await websocket.send(json_message("error", message="Invalid or oversized message"))
                continue
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                await websocket.send(json_message("error", message="Message was not valid JSON"))
                continue
            if not isinstance(data, dict):
                await websocket.send(json_message("error", message="Message must be a JSON object"))
                continue
            if data.get("type") == "voltage_mode":
                requested_mode = str(data.get("mode", ""))
                if requested_mode not in VOLTAGE_MODES:
                    await websocket.send(json_message("error", message="Voltage mode must be 3.3 or 5.0"))
                    continue
                if current_direction != "stop":
                    await websocket.send(json_message("error", message="Release the movement key and STOP before changing voltage mode"))
                    continue
                current_voltage_mode = requested_mode
                try:
                    apply_dac_direction("stop")
                except Exception as exc:
                    await websocket.send(json_message("error", message=f"Mode changed but STOP write failed: {exc}"))
                    continue
                mode_message = json_message(
                    "mode_state", voltage_mode=current_voltage_mode,
                    voltage_cap=effective_voltage_cap(), dac_vdd=configured_dac_vdd,
                    voltage_map=public_voltage_map(),
                )
                await broadcast(mode_message)
                await websocket.send(json_message(
                    "mode_ack", voltage_mode=current_voltage_mode,
                    voltage_cap=effective_voltage_cap(),
                    hardware_output=hardware_status(),
                ))
                print(f"[MODE] Output ceiling changed to {current_voltage_mode} V (effective cap {effective_voltage_cap():.2f} V)", flush=True)
                continue

            if data.get("type") == "voltage":
                requested = data.get("direction")
                if requested == "up":
                    delta = voltage_step
                elif requested == "down":
                    delta = -voltage_step
                else:
                    try:
                        delta = float(data.get("delta"))
                    except (TypeError, ValueError):
                        await websocket.send(json_message("error", message="Voltage delta must be a number"))
                        continue
                if not math.isfinite(delta) or abs(delta) > voltage_step + 1e-9:
                    await websocket.send(json_message(
                        "error", message=f"Voltage delta must be within +/-{voltage_step:g} V",
                    ))
                    continue
                await change_movement_voltage(delta, "browser")
                await websocket.send(json_message(
                    "voltage_ack", movement_voltage=movement_voltage, voltage_step=voltage_step,
                    voltage_map=public_voltage_map(), hardware_output=hardware_status(),
                ))
                continue

            if data.get("type") == "voltage_step":
                await change_voltage_step("browser")
                await websocket.send(json_message(
                    "voltage_step_ack", voltage_step=voltage_step,
                    movement_voltage=movement_voltage, hardware_output=hardware_status(),
                ))
                continue

            if data.get("type") != "command":
                await websocket.send(json_message("error", message="Unsupported message type"))
                continue
            direction = data.get("direction")
            if direction not in ALLOWED_DIRECTIONS:
                await websocket.send(json_message("error", message="Direction not allowed"))
                continue
            source = str(data.get("source", "browser"))[:40]
            seq = data.get("seq")
            changed = set_state(direction, source)
            if changed:
                print(f"[RX] {source}: {direction.upper()} (sequence={seq})", flush=True)
                await broadcast(json_message(
                    "state", direction=current_direction, source=current_source,
                    origin="browser", hardware_output=hardware_status(),
                ))
            await websocket.send(json_message(
                "ack", seq=seq, direction=direction, source=source,
                received=True, hardware_output=hardware_status(),
            ))
    except Exception as exc:
        print(f"[LINK] Client {peer} disconnected: {exc.__class__.__name__}", flush=True)
    finally:
        clients.discard(websocket)
        if authenticated and current_source.startswith("browser") and current_direction != "stop":
            try:
                set_state("stop", "connection_lost")
            except Exception:
                pass
            await broadcast(json_message(
                "state", direction="stop", source="connection_lost",
                origin="watchdog", hardware_output=hardware_status(),
            ))
            print("[SAFE STOP] Browser link closed; STOP requested", flush=True)


async def watchdog_loop() -> None:
    while not shutdown_event.is_set():
        await asyncio.sleep(0.10)
        if current_direction != "stop" and time.monotonic() - last_command_at > WATCHDOG_SECONDS:
            try:
                set_state("stop", "watchdog_timeout")
            except Exception:
                pass
            print("[SAFE STOP] No fresh command; STOP requested", flush=True)
            await broadcast(json_message(
                "state", direction="stop", source="watchdog_timeout",
                origin="watchdog", hardware_output=hardware_status(),
            ))


async def terminal_input_loop(queue: "asyncio.Queue[Any]") -> None:
    while not shutdown_event.is_set():
        event = await queue.get()
        if event is CYCLE_STEP:
            await change_voltage_step("terminal")
            continue
        if isinstance(event, float):
            await change_movement_voltage(event, "terminal")
            continue
        direction = event
        try:
            changed = set_state(direction, "terminal")
        except Exception:
            changed = False
        if changed:
            print(f"[TX] terminal keyboard: {direction.upper()}", flush=True)
            await broadcast(json_message(
                "terminal_command", direction=direction, source="terminal",
                hardware_output=hardware_status(),
            ))


async def eeg_input_loop(queue: asyncio.Queue[str]) -> None:
    """Process validated commands published by the optional EEG.py module.

    EEG commands are subject to the same watchdog as browser/terminal input.
    The EEG module must keep publishing a fresh recognized direction while it
    remains active; loss of fresh input causes a STOP request.
    """
    while not shutdown_event.is_set():
        try:
            direction = await asyncio.wait_for(queue.get(), timeout=0.10)
        except asyncio.TimeoutError:
            continue
        try:
            changed = set_state(direction, "eeg")
        except Exception as exc:
            print(f"[EEG] Command rejected by controller: {exc}", flush=True)
            continue
        if changed:
            print(f"[RX] EEG: {direction.upper()}", flush=True)
            await broadcast(json_message(
                "state", direction=current_direction, source="eeg",
                origin="eeg", hardware_output=hardware_status(),
            ))


def terminal_keyboard_reader(loop: asyncio.AbstractEventLoop, queue: asyncio.Queue[str]) -> None:
    if not sys.stdin.isatty() or termios is None or tty is None:
        print("[TERM] Terminal keyboard input unavailable (stdin is not a TTY).", flush=True)
        return
    fd = sys.stdin.fileno()
    old_settings = termios.tcgetattr(fd)
    try:
        tty.setcbreak(fd)
        new_settings = termios.tcgetattr(fd)
        new_settings[3] &= ~termios.ECHO
        termios.tcsetattr(fd, termios.TCSADRAIN, new_settings)
        print(
            f"[TERM] Keyboard ready: W/A/S/D; E = +{voltage_step:g} V, Q = -{voltage_step:g} V; "
            f"SPACE or X = STOP; R = increment ({voltage_step:g} V); Ctrl+C exits.",
            flush=True,
        )
        while not shutdown_event.is_set():
            ready, _, _ = select.select([fd], [], [], 0.10)
            if not ready:
                continue
            char = os.read(fd, 1).decode("utf-8", errors="ignore").lower()
            if char == VOLTAGE_UP_KEY:
                loop.call_soon_threadsafe(queue.put_nowait, voltage_step)
            elif char == VOLTAGE_DOWN_KEY:
                loop.call_soon_threadsafe(queue.put_nowait, -voltage_step)
            elif char == VOLTAGE_STEP_KEY:
                loop.call_soon_threadsafe(queue.put_nowait, CYCLE_STEP)
            elif char in TERMINAL_KEYS:
                loop.call_soon_threadsafe(queue.put_nowait, TERMINAL_KEYS[char])
    except (OSError, ValueError) as exc:
        print(f"[TERM] Keyboard reader stopped: {exc}", flush=True)
    finally:
        try:
            termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)
        except Exception:
            pass


def get_local_ip() -> str:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("192.0.2.1", 80))
        return sock.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        sock.close()


def arm_dac_if_requested(args: argparse.Namespace) -> None:
    global dac_pair
    if not args.enable_dac:
        print("[DAC] Hardware output is DISABLED (default).", flush=True)
        return
    acknowledged = bool(getattr(args, "confirm_arm", False)) or os.environ.get(
        ARM_CONFIRM_ENV, ""
    ).strip().lower() in ("1", "true", "yes")
    if not acknowledged and not sys.stdin.isatty():
        raise RuntimeError(
            "Refusing to arm DAC output without an interactive terminal; pass --confirm-arm "
            f"or set {ARM_CONFIRM_ENV}=1 to acknowledge the arming checks non-interactively"
        )
    print("\n*** PHYSICAL WHEELCHAIR DAC OUTPUT ARMING ***")
    print(f"Configured release/STOP request is {AXIS_NEUTRAL:.1f} V on BOTH axes; this is NOT verified neutral.")
    print(
        f"Axis map (MCP1={MCP1_AXIS.upper()}, MCP2={MCP2_AXIS.upper()}): "
        f"{describe_voltage_map()}",
        flush=True,
    )
    print(f"Selected mode: {current_voltage_mode} V | effective output cap: {effective_voltage_cap():.2f} V")
    print(f"Movement setpoint: {movement_voltage:.2f} V | E = +{voltage_step:g} V, Q = -{voltage_step:g} V, R = next increment")
    print("Verify the wheelchair joystick neutral voltage before connecting the controller harness.")
    print("Use a stable, load-rated stand, keep wheels clear, and have a physical power disconnect ready.")
    print("Never rely on this software watchdog as the only emergency stop.")
    if acknowledged:
        print(
            f"[DAC] Arming acknowledged non-interactively (--confirm-arm / {ARM_CONFIRM_ENV}).",
            flush=True,
        )
    else:
        confirmation = input(f"Type {ARM_CONFIRM_PHRASE} to continue: ").strip()
        if confirmation != ARM_CONFIRM_PHRASE:
            raise RuntimeError("DAC arming cancelled")
    dac_pair = MCP4725Pair(args.i2c_bus, args.mcp1_address, args.mcp2_address, args.dac_vdd)
    # Apply requested stop only after explicit arming confirmation.
    apply_dac_direction("stop")
    print(f"[DAC] Armed on I2C bus {args.i2c_bus}, addresses 0x{args.mcp1_address:02X}/0x{args.mcp2_address:02X}, VDD={args.dac_vdd:.2f} V", flush=True)


async def run(args: argparse.Namespace) -> None:
    global clients, current_voltage_mode, configured_dac_vdd, BRIDGE_TOKEN, ALLOWED_NETWORKS
    current_voltage_mode = args.voltage_mode
    configured_dac_vdd = args.dac_vdd

    token_path = Path(args.token_file)
    if not token_path.is_file():
        raise RuntimeError(f"Bridge token file not found: {token_path}. Run install-local-jetson.sh first.")
    BRIDGE_TOKEN = token_path.read_text(encoding="utf-8").strip()
    if len(BRIDGE_TOKEN) < 32:
        raise RuntimeError("Bridge token must contain at least 32 characters; regenerate the token file.")
    if not args.allowed_subnet:
        raise RuntimeError("No allowed LAN subnet configured. Re-run the installer or provide --allowed-subnet CIDR.")
    try:
        ALLOWED_NETWORKS = [ipaddress.ip_network(item, strict=False) for item in args.allowed_subnet]
    except ValueError as exc:
        raise RuntimeError(f"Invalid --allowed-subnet value: {exc}") from exc

    handler = partial(LANOnlyDashboardHandler, directory=str(BASE_DIR))
    # Bind the web server before arming any DAC. A port conflict must never
    # leave physical outputs armed without the command interface running.
    httpd = ThreadingHTTPServer((args.http_host, args.http_port), handler)
    httpd.daemon_threads = True
    try:
        arm_dac_if_requested(args)
    except Exception:
        httpd.server_close()
        raise
    http_thread = threading.Thread(target=httpd.serve_forever, name="dashboard-http", daemon=True)
    http_thread.start()

    loop = asyncio.get_running_loop()
    keyboard_queue: "asyncio.Queue[Any]" = asyncio.Queue()
    if not args.no_terminal_keys and sys.stdin.isatty():
        keyboard_thread = threading.Thread(
            target=terminal_keyboard_reader,
            args=(loop, keyboard_queue),
            name="terminal-keyboard", daemon=True,
        )
        keyboard_thread.start()
    else:
        print("[TERM] Terminal WASD disabled; use browser controls instead.", flush=True)

    # EEG input is opt-in and is independent of DAC arming. The default EEG.py
    # is only a placeholder; it cannot issue commands until user code is added.
    eeg_module = None
    eeg_queue: asyncio.Queue[str] | None = None
    if args.enable_eeg:
        try:
            import EEG as eeg_module  # EEG.py must be beside this controller file.
        except Exception as exc:
            httpd.shutdown()
            httpd.server_close()
            raise RuntimeError(f"Could not load EEG.py: {exc}") from exc

        eeg_queue = asyncio.Queue()
        def eeg_callback(direction: str) -> None:
            if not isinstance(direction, str):
                print("[EEG] Ignored non-text command", flush=True)
                return
            normalized = direction.strip().lower()
            if normalized not in ALLOWED_DIRECTIONS:
                print(f"[EEG] Ignored invalid command: {normalized!r}", flush=True)
                return
            loop.call_soon_threadsafe(eeg_queue.put_nowait, normalized)

        try:
            eeg_module.start(eeg_callback)
        except Exception as exc:
            httpd.shutdown()
            httpd.server_close()
            raise RuntimeError(f"EEG.py failed to start: {exc}") from exc
        print("[EEG] Optional EEG input enabled. Headset decoding is not included yet; edit EEG.py.", flush=True)
        print("[EEG] DAC output status remains: " + hardware_status().upper(), flush=True)
    else:
        print("[EEG] Disabled. Start with --enable-eeg when you are ready to test EEG.py.", flush=True)

    local_host = socket.gethostname().split(".")[0]
    local_ip = get_local_ip()
    print("\nALLEY MOBILITY — Jetson local dashboard + command bridge", flush=True)
    print(f"Dashboard URL: http://{local_host}.local:{args.http_port}/", flush=True)
    print(f"Dashboard IP:  http://{local_ip}:{args.http_port}/", flush=True)
    print(f"WebSocket:     ws://{local_host}.local:{args.ws_port}", flush=True)
    print("Allowed LAN subnet(s): " + ", ".join(str(network) for network in ALLOWED_NETWORKS), flush=True)
    print(f"HTTP dashboard: {args.http_host}:{args.http_port} | WebSocket: 0.0.0.0:{args.ws_port}", flush=True)
    print(f"Network commands: TOKEN REQUIRED | SAME-LAN ONLY | MCP4725 output: {hardware_status().upper()}", flush=True)
    print(f"Voltage mode: {current_voltage_mode} V (effective cap {effective_voltage_cap():.2f} V)", flush=True)
    print(f"Movement setpoint: {movement_voltage:.2f} V deflection | E = +{voltage_step:g} V, Q = -{voltage_step:g} V | R cycles 0.1/1.0/0.01 V", flush=True)
    print(f"Axis map (MCP1={MCP1_AXIS.upper()}, MCP2={MCP2_AXIS.upper()}): {describe_voltage_map()}", flush=True)
    print("Use a trusted private Wi-Fi network. Do not port-forward either service.\n", flush=True)

    try:
        async with serve(
            websocket_handler, "0.0.0.0", args.ws_port,
            ping_interval=20, ping_timeout=20, max_size=4096,
        ):
            tasks = [asyncio.create_task(watchdog_loop())]
            if not args.no_terminal_keys and sys.stdin.isatty():
                tasks.append(asyncio.create_task(terminal_input_loop(keyboard_queue)))
            if args.enable_eeg and eeg_queue is not None:
                tasks.append(asyncio.create_task(eeg_input_loop(eeg_queue)))
            await asyncio.gather(*tasks)
    finally:
        shutdown_event.set()
        if eeg_module is not None:
            try:
                eeg_module.stop()
            except Exception as exc:
                print(f"[EEG] Error while stopping EEG module: {exc}", flush=True)
        try:
            if dac_pair is not None:
                set_state("stop", "shutdown")
        except Exception as exc:
            print(f"[DAC CRITICAL] Could not issue shutdown STOP: {exc}", flush=True)
        httpd.shutdown()
        httpd.server_close()
        if dac_pair is not None:
            dac_pair.close()
            print("[DAC] I2C connection closed", flush=True)
        print("\n[STOP] Bridge stopped.", flush=True)


def parse_address(value: str) -> int:
    try:
        return int(value, 0)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("Address must be decimal or hex, e.g. 0x60") from exc


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="ALLEY Mobility Jetson command bridge")
    parser.add_argument("--http-host", default=HTTP_HOST, help="HTTP bind address (default: 0.0.0.0)")
    parser.add_argument("--http-port", type=int, default=HTTP_PORT)
    parser.add_argument("--ws-port", type=int, default=WEBSOCKET_PORT)
    parser.add_argument("--no-terminal-keys", action="store_true")
    parser.add_argument("--enable-eeg", action="store_true", help="Load optional EEG.py input module (headset decoder must be implemented separately)")
    parser.add_argument("--token-file", default="/etc/alley-wheelchair/bridge.token", help="Private shared-token file required by dashboards")
    parser.add_argument("--allowed-subnet", action="append", default=[], help="Allowed client LAN subnet in CIDR form; may be repeated")
    parser.add_argument("--enable-dac", action="store_true", help="Arm MCP4725 output after interactive confirmation")
    parser.add_argument(
        "--confirm-arm", action="store_true",
        help=f"Skip the typed arming prompt (same acknowledgment; or set {ARM_CONFIRM_ENV}=1)",
    )
    parser.add_argument("--i2c-bus", type=int, default=1, help="I2C bus number (default: 1; verify before use)")
    parser.add_argument("--mcp1-address", type=parse_address, default=0x60, help="MCP1 7-bit I2C address (default: 0x60)")
    parser.add_argument("--mcp2-address", type=parse_address, default=0x61, help="MCP2 7-bit I2C address (default: 0x61)")
    parser.add_argument("--dac-vdd", type=float, default=5.0, help="Measured physical MCP4725 VDD in volts (default: 5.0)")
    parser.add_argument("--voltage-mode", choices=("3.3", "5.0"), default="3.3", help="Selected max output profile (default: 3.3 V)")
    args = parser.parse_args()
    if not (1 <= args.http_port <= 65535 and 1 <= args.ws_port <= 65535):
        parser.error("Ports must be between 1 and 65535")
    if args.http_port == args.ws_port:
        parser.error("HTTP and WebSocket ports must be different")
    if args.i2c_bus < 0:
        parser.error("I2C bus must be nonnegative")
    if args.mcp1_address == args.mcp2_address:
        parser.error("MCP1 and MCP2 addresses must be different")
    if args.dac_vdd < 3.0:
        parser.error("--dac-vdd must be at least 3.0 V for the configured 3.0 V movement setpoint")
    return args


if __name__ == "__main__":
    try:
        asyncio.run(run(parse_args()))
    except KeyboardInterrupt:
        shutdown_event.set()
        print("\nStopped by user.", flush=True)
    except Exception as exc:
        print(f"\n[FATAL] {exc}", file=sys.stderr, flush=True)
        sys.exit(1)
