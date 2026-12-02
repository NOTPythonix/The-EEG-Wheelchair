#!/usr/bin/env python3
"""Terminal WASD client for an already-running ALLEY wheelchair bridge.

This client does NOT write to the MCP4725 DACs directly and does NOT arm them.
It sends authenticated commands to the existing ALLEY WebSocket bridge.
Hold W/A/S/D to keep a direction refreshed; press SPACE or X for STOP.
The bridge watchdog should return to STOP when key-repeat updates cease.
"""
from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import os
import select
import sys
import termios
import tty
from typing import Any

try:
    import websockets
except ImportError as exc:  # pragma: no cover - depends on Jetson installation
    raise SystemExit(
        "Missing Python package 'websockets'. Install it with:\n"
        "  sudo apt install -y python3-websockets"
    ) from exc

KEY_TO_DIRECTION = {
    "w": "forward",
    "a": "left",
    "s": "backward",
    "d": "right",
    " ": "stop",
    "x": "stop",
}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Send terminal WASD commands to an existing ALLEY bridge."
    )
    parser.add_argument("--host", default="127.0.0.1", help="Bridge host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8011, help="Bridge WebSocket port (default: 8011)")
    parser.add_argument("--token-file", default="", help="Optional readable file containing the bridge token")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    return args


def get_token(token_file: str) -> str:
    token = os.environ.get("ALLEY_BRIDGE_TOKEN", "").strip()
    if not token and token_file:
        try:
            token = open(token_file, "r", encoding="utf-8").read().strip()
        except OSError as exc:
            print(f"[AUTH] Could not read token file: {exc}", file=sys.stderr)
    if not token:
        token = getpass.getpass("ALLEY bridge token (input hidden): ").strip()
    if not token:
        raise SystemExit("No bridge token supplied; exiting without sending commands.")
    return token


async def print_bridge_messages(ws: Any) -> None:
    last_direction = None
    try:
        async for raw in ws:
            try:
                message = json.loads(raw)
            except (TypeError, json.JSONDecodeError):
                continue
            msg_type = message.get("type")
            if msg_type == "state":
                direction = str(message.get("direction", "unknown")).upper()
                if direction != last_direction:
                    print(f"[BRIDGE] Current command: {direction}", flush=True)
                    last_direction = direction
            elif msg_type == "error":
                print(f"[BRIDGE ERROR] {message.get('message', 'Unknown error')}", flush=True)
            elif msg_type == "auth_error":
                print("[AUTH] Bridge rejected the token.", flush=True)
    except Exception as exc:
        print(f"[BRIDGE] Receive connection ended: {exc}", flush=True)


async def run(args: argparse.Namespace) -> None:
    if not sys.stdin.isatty():
        raise SystemExit("Run this script directly in an interactive terminal (not a pipe).")

    token = get_token(args.token_file)
    uri = f"ws://{args.host}:{args.port}"
    print(f"[CONNECT] Connecting to {uri} ...", flush=True)

    async with websockets.connect(uri, open_timeout=8, close_timeout=2) as ws:
        try:
            challenge = json.loads(await asyncio.wait_for(ws.recv(), timeout=8))
        except Exception as exc:
            raise SystemExit(f"Bridge did not provide an authentication prompt: {exc}") from exc
        if challenge.get("type") != "auth_required":
            raise SystemExit(f"Unexpected bridge response: {challenge}")

        await ws.send(json.dumps({"type": "auth", "token": token}))
        try:
            auth_reply = json.loads(await asyncio.wait_for(ws.recv(), timeout=8))
        except Exception as exc:
            raise SystemExit(f"Authentication response was not received: {exc}") from exc
        if auth_reply.get("type") != "auth_ok":
            raise SystemExit("Bridge authentication failed. Check the token and try again.")

        print("[CONNECTED] Authenticated with ALLEY bridge.", flush=True)
        print("Hold W/A/S/D to move. SPACE or X = STOP. Ctrl+C = STOP and exit.", flush=True)
        print("This client does not arm DAC output; the bridge controls whether hardware is enabled.", flush=True)

        receiver = asyncio.create_task(print_bridge_messages(ws))
        fd = sys.stdin.fileno()
        old_settings = termios.tcgetattr(fd)
        sequence = 0
        try:
            tty.setcbreak(fd)
            while True:
                ready, _, _ = select.select([fd], [], [], 0.10)
                if not ready:
                    await asyncio.sleep(0)
                    continue
                char = os.read(fd, 1).decode("utf-8", errors="ignore").lower()
                if char in ("\x03",):  # Ctrl+C if delivered as a character by the terminal
                    break
                direction = KEY_TO_DIRECTION.get(char)
                if direction is None:
                    continue
                sequence += 1
                command = {
                    "type": "command",
                    "direction": direction,
                    "source": "wasd-terminal",
                    "seq": sequence,
                }
                await ws.send(json.dumps(command, separators=(",", ":")))
                print(f"[TX] {direction.upper()}", flush=True)
        except KeyboardInterrupt:
            pass
        finally:
            try:
                termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)
            except Exception:
                pass
            try:
                sequence += 1
                await ws.send(json.dumps({
                    "type": "command",
                    "direction": "stop",
                    "source": "wasd-terminal-exit",
                    "seq": sequence,
                }))
                print("[TX] STOP (exit)", flush=True)
            except Exception:
                print("[WARN] Could not send final STOP; bridge watchdog should time out stale input.", flush=True)
            receiver.cancel()
            try:
                await receiver
            except asyncio.CancelledError:
                pass


def main() -> None:
    args = parse_args()
    try:
        asyncio.run(run(args))
    except KeyboardInterrupt:
        print("\n[EXIT] Stopped.", flush=True)
    except OSError as exc:
        print(f"[ERROR] Could not connect to the ALLEY bridge: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
