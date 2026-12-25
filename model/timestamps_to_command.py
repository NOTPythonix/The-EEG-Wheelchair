from enum import Enum
from scipy.stats import kstest
from sklearn.cluster import KMeans
import numpy as np
class Command(Enum):
    stop = "stop"
    forward = "forward"
    backward = "backward"
    left = "left"
    right = "right"
    toggle = "toggle"

# timestamps is a list, where each event is milliseconds since start of window
def timestamps_to_command(timestamps, commands_map, command_length, command_gap):
    # note: Hy4.1 flash discovered the function breaks if command_length is set to 3
    if command_length == 3:
        exit()
    # == Step 1: Split into commands (using command_gap) ==
    commands = []
    # walk the difference between consecutive timestamps
    last_command_index = 0
    for i in range(len(timestamps) - 1):
        command = []
        gap = timestamps[i + 1] - timestamps[i]
        if gap > command_gap:
            command = timestamps[last_command_index:i + 1]
            commands.append(command)
            last_command_index = i + 1
    commands.append(timestamps[last_command_index:])  # add the last command

    # == Step 2: Grab the latest command ==
    latest_command = commands[-1]
    # == Step 3: Count number of dots ==
    num_dots = len(latest_command)
    # == Step 3a: If not enough, treat as stop and skip ==
    if num_dots < command_length:
        return Command.stop
    # == Step 3b: If too long, treat as stop and skip (already identified as command on the previous call of this function, now immediate stop needed) ==
    if num_dots > command_length:
        return Command.stop
    # == Step 4: See gap between each dot ==
    gaps = [latest_command[i + 1] - latest_command[i] for i in range(len(latest_command) - 1)]
    # == Step 5: Identify the short vs long gap (if there) ==
    gap_types = []
    low_gap = min(gaps)
    high_gap = max(gaps)
    result = kstest(gaps, "uniform", args=(low_gap, high_gap - low_gap))
    if result.pvalue < 0.15:
        # gaps not uniform, kmeans to identify short vs long gap
        # ----- Code from GitHub Copilot (GPT 6 Luna) -----
        # Log scale makes the clustering respond to relative (percentage) gaps.
        X = np.log(np.asarray(gaps, dtype=float).reshape(-1, 1))
        model = KMeans(n_clusters=2, n_init=10, random_state=0)
        labels = model.fit_predict(X)

        short_cluster = int(np.argmin(model.cluster_centers_.ravel()))
        gap_types = [
            "short" if label == short_cluster else "long"
            for label in labels
        ]
    else:
        gap_types = ["short"] * len(gaps)
    # ----- -----
    # == Step 6: Convert to dot form ==
    dot_form = "."
    for i, gap_type in enumerate(gap_types):
        if gap_type == "short":
            dot_form += " ."
        else:
            dot_form += "   ."
    # == Step 7: Identify the command (using commands_map) ==
    return commands_map[dot_form]

# ----- Code from OpenChamber (Hy4.1 flash) -----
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

    print("Keyboard test: SPACE = dot, q = quit")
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