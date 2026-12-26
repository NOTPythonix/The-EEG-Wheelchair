# ----- Code from OpenChamber (Hy4.1 flash) -----
from enum import Enum
from sklearn.cluster import KMeans
import numpy as np


class Command(Enum):
    stop = "stop"
    forward = "forward"
    backward = "backward"
    left = "left"
    right = "right"
    toggle = "toggle"


def _gap_types(gaps, separation=2.5):
    """Label gaps short/long if two log-gap clusters are separated by >= separation."""
    n = len(gaps)
    X = np.log(np.asarray(gaps, dtype=float).reshape(-1, 1))
    model = KMeans(n_clusters=2, n_init=10, random_state=0).fit(X)
    lo, hi = np.sort(model.cluster_centers_.ravel())
    if np.exp(hi - lo) < separation:
        return ["short"] * n
    short_cluster = int(np.argmin(model.cluster_centers_.ravel()))
    return ["short" if label == short_cluster else "long" for label in model.labels_]


# timestamps is a list, where each event is milliseconds since start of window
def timestamps_to_command(timestamps, commands_map, command_length, command_gap,
                          separation=2.0):
    # == Step 1: Split into commands (using command_gap) ==
    commands = []
    last_command_index = 0
    for i in range(len(timestamps) - 1):
        if timestamps[i + 1] - timestamps[i] > command_gap:
            commands.append(timestamps[last_command_index:i + 1])
            last_command_index = i + 1
    commands.append(timestamps[last_command_index:])

    # == Step 2: Grab the latest command ==
    latest_command = commands[-1]
    # == Step 3: Count number of dots ==
    num_dots = len(latest_command)
    if num_dots != command_length:
        return Command.stop

    # == Step 4: See gap between each dot ==
    gaps = [latest_command[i + 1] - latest_command[i] for i in range(num_dots - 1)]
    # == Step 5: Identify the short vs long gap(s) by cluster separation ==
    gap_types = _gap_types(gaps, separation)
    # == Step 6: Convert to dot form ==
    dot_form = "."
    for gap_type in gap_types:
        dot_form += " ." if gap_type == "short" else "   ."
    # == Step 7: Identify the command ==
    return commands_map.get(dot_form, Command.stop)


if __name__ == "__main__":
    import time

    commands_map = {
        ". . . . .":   Command.toggle,
        ". . . .   .": Command.forward,
        ". . .   . .": Command.left,
        ". .   . . .": Command.right,
        ".   . . . .": Command.backward,
    }
    command_length = 5
    command_gap = 1500  # ms; above the long gap (~730-985 ms), below the pause between commands

    print("Keyboard test (cluster separation): SPACE = dot, q = quit")
    print("short gap ~200 ms, long gap ~730-985 ms, command_gap = %d ms" % command_gap)
    try:
        import msvcrt
        read_key = msvcrt.getwch
    except ImportError:
        import sys
        read_key = lambda: sys.stdin.read(1)

    start = time.perf_counter()
    timestamps = []
    while True:
        key = read_key()
        if key in ("q", "Q", "\x03"):
            break
        if key != " ":
            continue
        t_ms = (time.perf_counter() - start) * 1000.0
        timestamps.append(t_ms)
        gap = t_ms - timestamps[-2] if len(timestamps) > 1 else 0.0
        cmd = timestamps_to_command(timestamps, commands_map, command_length, command_gap)
        print("  %2d  t=%8.1f ms  gap=%6.1f ms  -> %s" % (len(timestamps), t_ms, gap, cmd))
# ----- -----
