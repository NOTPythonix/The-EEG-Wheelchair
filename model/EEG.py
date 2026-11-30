#!/usr/bin/env python3
"""ALLEY EEG pipeline launcher and stdout-to-live.py relay.

Expected project layout (all files in the same directory):
    EEG.py
    live.py
    train.py
    collect_data.py
    collect_data_3class.py
    live_run_3class.py

Training/collection scripts are run explicitly with this module's CLI. When
ALLEY_Wheelchair.py imports this module and calls start(), this module launches
live_run_3class.py and forwards every output line to live.py over stdin.

IMPORTANT: This integration is console-monitor-only. It intentionally does
not call the wheelchair command callback or send movement commands to the DAC.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

BASE_DIR = Path(__file__).resolve().parent
SCRIPT_MAP = {
    "collect": "collect_data.py",
    "collect-3class": "collect_data_3class.py",
    "train": "train.py",
}
LIVE_RUN_SCRIPT = "live_run_3class.py"
LIVE_DISPLAY_SCRIPT = "live.py"

_process_lock = threading.RLock()
_runtime: "EEGPipeline | None" = None
_controller_callback: Callable[[str], None] | None = None  # retained for API compatibility; never invoked


class EEGPipeline:
    """Run the three-class inference script and relay its output to live.py."""

    def __init__(self) -> None:
        self.live_process: subprocess.Popen[str] | None = None
        self.inference_process: subprocess.Popen[str] | None = None
        self.reader_thread: threading.Thread | None = None
        self.lock = threading.RLock()
        self.stopping = threading.Event()

    def start(self) -> None:
        live_path = BASE_DIR / LIVE_DISPLAY_SCRIPT
        inference_path = BASE_DIR / LIVE_RUN_SCRIPT
        missing = [str(p.name) for p in (live_path, inference_path) if not p.is_file()]
        if missing:
            raise FileNotFoundError(
                "Missing required EEG pipeline file(s): " + ", ".join(missing)
                + f". Put them beside EEG.py in {BASE_DIR}."
            )

        # The collection/training files are not run on every wheelchair startup.
        # They create the dataset/model before live_run_3class.py is started.
        for name in (*SCRIPT_MAP.values(),):
            if not (BASE_DIR / name).is_file():
                print(f"[EEG] Training tool not found yet: {name}", flush=True)

        self.live_process = subprocess.Popen(
            [sys.executable, "-u", str(live_path)],
            cwd=str(BASE_DIR),
            stdin=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
        try:
            self.inference_process = subprocess.Popen(
                [sys.executable, "-u", str(inference_path)],
                cwd=str(BASE_DIR),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
        except Exception:
            self._stop_live_process()
            raise

        self.reader_thread = threading.Thread(
            target=self._relay_output,
            name="eeg-live-relay",
            daemon=True,
        )
        self.reader_thread.start()
        print("[EEG] Started live_run_3class.py -> EEG.py -> live.py", flush=True)
        print("[EEG] Mode: console monitoring only; no wheelchair movement commands are sent.", flush=True)

    def _send_record(self, record: dict[str, Any]) -> None:
        payload = json.dumps(record, ensure_ascii=False, separators=(",", ":"), default=str)
        with self.lock:
            process = self.live_process
            if process is None or process.stdin is None or process.poll() is not None:
                print("[EEG] live.py is not available; received data: " + payload, flush=True)
                return
            try:
                process.stdin.write(payload + "\n")
                process.stdin.flush()
            except (BrokenPipeError, OSError) as exc:
                print(f"[EEG] Could not forward data to live.py: {exc}", flush=True)

    def _relay_output(self) -> None:
        process = self.inference_process
        if process is None or process.stdout is None:
            return
        for raw_line in process.stdout:
            if self.stopping.is_set():
                break
            line = raw_line.rstrip("\r\n")
            if not line:
                continue
            try:
                parsed = json.loads(line)
                if isinstance(parsed, dict):
                    record = {"source": LIVE_RUN_SCRIPT, **parsed}
                else:
                    record = {"source": LIVE_RUN_SCRIPT, "type": "data", "value": parsed}
            except json.JSONDecodeError:
                # Preserve non-JSON status/prediction output instead of dropping it.
                record = {"source": LIVE_RUN_SCRIPT, "type": "stdout", "message": line}
            self._send_record(record)

        code = process.wait()
        self._send_record({
            "source": LIVE_RUN_SCRIPT,
            "type": "process_exit",
            "return_code": code,
            "message": "The live EEG classifier has stopped.",
        })
        if not self.stopping.is_set():
            print(f"[EEG] {LIVE_RUN_SCRIPT} exited (code={code}).", flush=True)

    def _stop_live_process(self) -> None:
        process = self.live_process
        if process is None:
            return
        with self.lock:
            try:
                if process.stdin and not process.stdin.closed:
                    process.stdin.close()
            except OSError:
                pass
        try:
            process.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            process.terminate()
            try:
                process.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=2.0)
        self.live_process = None

    def stop(self) -> None:
        self.stopping.set()
        process = self.inference_process
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=2.0)
        if self.reader_thread and self.reader_thread.is_alive():
            self.reader_thread.join(timeout=2.0)
        self._stop_live_process()
        self.inference_process = None
        print("[EEG] Live pipeline stopped.", flush=True)


def start(command_callback: Callable[[str], None] | None = None) -> None:
    """Entry point used by ALLEY_Wheelchair.py when --enable-eeg is supplied.

    command_callback is accepted for backward compatibility with the earlier
    EEG template, but is intentionally never called in console-monitor mode.
    """
    global _runtime, _controller_callback
    if _runtime is not None:
        print("[EEG] Pipeline is already running.", flush=True)
        return
    if command_callback is not None and not callable(command_callback):
        raise TypeError("command_callback must be callable")
    _controller_callback = command_callback
    pipeline = EEGPipeline()
    pipeline.start()
    _runtime = pipeline


def stop() -> None:
    """Stop the classifier and display subprocesses."""
    global _runtime, _controller_callback
    pipeline = _runtime
    _runtime = None
    _controller_callback = None
    if pipeline is not None:
        pipeline.stop()


def run_training_script(action: str) -> int:
    """Run one existing collection/training script interactively."""
    script_name = SCRIPT_MAP[action]
    script_path = BASE_DIR / script_name
    if not script_path.is_file():
        print(f"[EEG] ERROR: {script_name} was not found in {BASE_DIR}", file=sys.stderr)
        return 2
    print(f"[EEG] Running {script_name} ...", flush=True)
    result = subprocess.run(
        [sys.executable, "-u", str(script_path)],
        cwd=str(BASE_DIR),
        check=False,
    )
    print(f"[EEG] {script_name} finished with exit code {result.returncode}.", flush=True)
    return int(result.returncode)


def show_status() -> int:
    names = [*SCRIPT_MAP.values(), LIVE_RUN_SCRIPT, LIVE_DISPLAY_SCRIPT]
    missing = False
    print(f"EEG project directory: {BASE_DIR}")
    for name in names:
        exists = (BASE_DIR / name).is_file()
        print(f"{'[OK]' if exists else '[MISSING]'} {name}")
        missing = missing or not exists
    return 1 if missing else 0


def run_live_standalone() -> int:
    """Start the same output relay without launching the wheelchair bridge."""
    pipeline = EEGPipeline()
    pipeline.start()
    try:
        while True:
            time.sleep(0.25)
            process = pipeline.inference_process
            if process is not None and process.poll() is not None:
                return int(process.returncode or 0)
    except KeyboardInterrupt:
        return 130
    finally:
        pipeline.stop()


def main() -> int:
    parser = argparse.ArgumentParser(
        description="ALLEY EEG collection/training launcher and live console relay"
    )
    parser.add_argument(
        "action",
        choices=("collect", "collect-3class", "train", "live", "status"),
        help=(
            "collect runs collect_data.py; collect-3class runs collect_data_3class.py; "
            "train runs train.py; live runs live_run_3class.py and relays its output to live.py"
        ),
    )
    args = parser.parse_args()
    if args.action == "status":
        return show_status()
    if args.action == "live":
        return run_live_standalone()
    return run_training_script(args.action)


if __name__ == "__main__":
    raise SystemExit(main())
