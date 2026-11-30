#!/usr/bin/env python3
"""Console receiver for the standard (non-3-class) EEG live pipeline."""
from __future__ import annotations
import json
import sys
from datetime import datetime
from typing import Any


def display(record: Any) -> None:
    stamp = datetime.now().astimezone().strftime("%H:%M:%S")
    if not isinstance(record, dict):
        print(f"[{stamp}] [LIVE] {record}", flush=True)
        return
    kind = record.get("type", "data")
    if kind == "stdout":
        print(f"[{stamp}] [LIVE] {record.get('message', '')}", flush=True)
        return
    if kind == "process_exit":
        print(f"[{stamp}] [LIVE] classifier stopped (return_code={record.get('return_code')})", flush=True)
        return
    label = next((record[k] for k in ("prediction", "class", "label", "intent") if k in record), None)
    confidence = next((record[k] for k in ("confidence", "probability", "score") if k in record), None)
    if label is not None:
        line = f"[{stamp}] [LIVE] prediction={label}"
        if confidence is not None:
            line += f" confidence={confidence}"
        print(line, flush=True)
    print("    data=" + json.dumps(record, ensure_ascii=False, default=str), flush=True)


def main() -> int:
    print("[LIVE] Standard console receiver ready; waiting for classifier output...", flush=True)
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            display(json.loads(line))
        except json.JSONDecodeError:
            print(f"[LIVE] {line}", flush=True)
    print("[LIVE] Standard input stream closed.", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
