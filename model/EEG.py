#!/usr/bin/env python3
"""ALLEY EEG training launcher and dual-mode console relay.

Project layout:
    EEG.py
    train.py
    collect_data.py
    collect_data_3class.py
    live_run.py                 # existing standard classifier
    live_run_3class.py          # existing three-class classifier
    eeg_console/live_run.py     # console receiver for standard mode
    eeg_console/live_run_3class.py  # console receiver for 3-class mode

The classifier scripts are the user's existing model code. This module runs
one classifier and forwards its stdout to the matching console receiver.
It deliberately does NOT send predictions to wheelchair movement controls.
"""
from __future__ import annotations

import argparse
import json
import os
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
LIVE_MODES = {
    "standard": {
        "classifier": "live_run.py",
        "console": Path("eeg_console") / "live_run.py",
    },
    "3class": {
        "classifier": "live_run_3class.py",
        "console": Path("eeg_console") / "live_run_3class.py",
    },
}

_runtime: "EEGPipeline | None" = None
_runtime_lock = threading.RLock()


class EEGPipeline:
    """Run one existing classifier and relay its output to a matching display."""

    def __init__(self, mode: str) -> None:
        if mode not in LIVE_MODES:
            raise ValueError(f"Unknown EEG mode {mode!r}; choose 'standard' or '3class'.")
        self.mode = mode
        self.classifier_name = str(LIVE_MODES[mode]["classifier"])
        self.classifier_path = BASE_DIR / self.classifier_name
        self.console_path = BASE_DIR / LIVE_MODES[mode]["console"]
        self.console_process: subprocess.Popen[str] | None = None
        self.classifier_process: subprocess.Popen[str] | None = None
        self.reader_thread: threading.Thread | None = None
        self.write_lock = threading.RLock()
        self.stopping = threading.Event()

    def start(self) -> None:
        missing = [p for p in (self.classifier_path, self.console_path) if not p.is_file()]
        if missing:
            expected = ", ".join(str(p.relative_to(BASE_DIR)) for p in missing)
            raise FileNotFoundError(
                f"Missing {self.mode} EEG pipeline file(s): {expected}. "
                f"Keep the existing classifier and the matching eeg_console receiver beside/in {BASE_DIR}."
            )

        self.console_process = subprocess.Popen(
            [sys.executable, "-u", str(self.console_path)],
            cwd=str(BASE_DIR),
            stdin=subprocess.PIPE,
            stdout=None,
            stderr=None,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
        try:
            self.classifier_process = subprocess.Popen(
                [sys.executable, "-u", str(self.classifier_path)],
                cwd=str(BASE_DIR),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
        except Exception:
            self._stop_console()
            raise

        self.reader_thread = threading.Thread(
            target=self._relay_output,
            name=f"eeg-{self.mode}-relay",
            daemon=True,
        )
        self.reader_thread.start()
        print(
            f"[EEG] Started {self.classifier_name} -> EEG.py -> "
            f"{self.console_path.relative_to(BASE_DIR)} ({self.mode} mode).",
            flush=True,
        )
        print("[EEG] Console monitoring only: predictions are NOT sent to wheelchair movement controls.", flush=True)

    def _send_record(self, record: dict[str, Any]) -> None:
        payload = json.dumps(record, ensure_ascii=False, separators=(",", ":"), default=str)
        with self.write_lock:
            proc = self.console_process
            if proc is None or proc.stdin is None or proc.poll() is not None:
                print(f"[EEG] Console receiver unavailable; data: {payload}", flush=True)
                return
            try:
                proc.stdin.write(payload + "\n")
                proc.stdin.flush()
            except (BrokenPipeError, OSError) as exc:
                print(f"[EEG] Could not forward classifier output: {exc}", flush=True)

    def _relay_output(self) -> None:
        proc = self.classifier_process
        if proc is None or proc.stdout is None:
            return
        for raw_line in proc.stdout:
            if self.stopping.is_set():
                break
            line = raw_line.rstrip("\r\n")
            if not line:
                continue
            try:
                parsed = json.loads(line)
                if isinstance(parsed, dict):
                    record: dict[str, Any] = dict(parsed)
                    record.setdefault("source", self.classifier_name)
                    record.setdefault("mode", self.mode)
                else:
                    record = {"source": self.classifier_name, "mode": self.mode, "type": "data", "value": parsed}
            except json.JSONDecodeError:
                record = {"source": self.classifier_name, "mode": self.mode, "type": "stdout", "message": line}
            self._send_record(record)

        code = proc.wait()
        self._send_record({
            "source": self.classifier_name,
            "mode": self.mode,
            "type": "process_exit",
            "return_code": code,
        })
        if not self.stopping.is_set():
            print(f"[EEG] {self.classifier_name} exited with code {code}.", flush=True)

    def _stop_console(self) -> None:
        proc = self.console_process
        if proc is None:
            return
        with self.write_lock:
            try:
                if proc.stdin and not proc.stdin.closed:
                    proc.stdin.close()
            except OSError:
                pass
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2)
        self.console_process = None

    def stop(self) -> None:
        self.stopping.set()
        proc = self.classifier_process
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2)
        if self.reader_thread and self.reader_thread.is_alive():
            self.reader_thread.join(timeout=2)
        self._stop_console()
        self.classifier_process = None
        print(f"[EEG] {self.mode} live pipeline stopped.", flush=True)


def start(command_callback: Callable[[str], None] | None = None, mode: str | None = None) -> None:
    """Entry point imported by ALLEY_Wheelchair.py.

    The callback is intentionally not used: this integration only displays
    classifier predictions. Set ALLEY_EEG_MODE=standard or 3class to choose
    the mode when starting ALLEY; default is 3class.
    """
    del command_callback  # explicitly keep the integration monitor-only
    global _runtime
    chosen_mode = mode or os.environ.get("ALLEY_EEG_MODE", "3class").strip().lower()
    with _runtime_lock:
        if _runtime is not None:
            print("[EEG] Pipeline is already running.", flush=True)
            return
        pipeline = EEGPipeline(chosen_mode)
        pipeline.start()
        _runtime = pipeline


def stop() -> None:
    global _runtime
    with _runtime_lock:
        pipeline = _runtime
        _runtime = None
    if pipeline is not None:
        pipeline.stop()


def run_script(action: str) -> int:
    script_name = SCRIPT_MAP[action]
    path = BASE_DIR / script_name
    if not path.is_file():
        print(f"[EEG] ERROR: {script_name} was not found in {BASE_DIR}", file=sys.stderr)
        return 2
    print(f"[EEG] Running {script_name} ...", flush=True)
    result = subprocess.run([sys.executable, "-u", str(path)], cwd=str(BASE_DIR), check=False)
    print(f"[EEG] {script_name} finished with exit code {result.returncode}.", flush=True)
    return int(result.returncode)


def run_live_standalone(mode: str) -> int:
    pipeline = EEGPipeline(mode)
    pipeline.start()
    try:
        while True:
            time.sleep(0.2)
            proc = pipeline.classifier_process
            if proc is not None and proc.poll() is not None:
                return int(proc.returncode or 0)
    except KeyboardInterrupt:
        return 130
    finally:
        pipeline.stop()


def show_status() -> int:
    names = [*SCRIPT_MAP.values(), "live_run.py", "live_run_3class.py",
             "eeg_console/live_run.py", "eeg_console/live_run_3class.py"]
    missing = False
    print(f"EEG project directory: {BASE_DIR}")
    for name in names:
        exists = (BASE_DIR / name).is_file()
        print(f"{'[OK]' if exists else '[MISSING]'} {name}")
        missing = missing or not exists
    return 1 if missing else 0


def main() -> int:
    parser = argparse.ArgumentParser(description="ALLEY EEG collection, training, and live console pipeline")
    parser.add_argument(
        "action",
        choices=("collect", "collect-3class", "train", "live", "live-3class", "status"),
    )
    args = parser.parse_args()
    if args.action == "status":
        return show_status()
    if args.action in ("live", "live-3class"):
        return run_live_standalone("standard" if args.action == "live" else "3class")
    return run_script(args.action)


if __name__ == "__main__":
    raise SystemExit(main())
