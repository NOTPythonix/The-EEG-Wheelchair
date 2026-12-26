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
    test = "test"

# ----- Code from OpenChamber (Hy4.1 flash) -----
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
# ----- -----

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
    gap_types = _gap_types(gaps)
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
    import os
    import sys
    import time
    import shutil

    commands_map = {
        ". . . . .":   Command.toggle,
        ". . . .   .": Command.forward,
        ". . .   . .": Command.left,
        ". .   . . .": Command.right,
        ".   . . . .": Command.backward,
        ". . .   .   .": Command.test
    }
    command_length = 5
    command_gap = 1500  # ms; above the long gap (~730-985 ms), below the pause between commands

    # ----- Code from Freebuff (DeepSeek V4.1 Flash 1214) -----
    def _enable_vt():
        """Turn on ANSI escape codes on Windows 10+ consoles."""
        if os.name != "nt":
            return True
        try:
            import ctypes
            k32 = ctypes.windll.kernel32
            handle = k32.GetStdHandle(-11)  # stdout
            mode = ctypes.c_uint32()
            if not k32.GetConsoleMode(handle, ctypes.byref(mode)):
                return False
            return bool(k32.SetConsoleMode(handle, mode.value | 0x0004))
        except Exception:
            return False

    class _KeySource:
        """Non-blocking single-key reader: msvcrt on Windows, raw tty elsewhere."""

        def __init__(self):
            self._win = False
            self._fd = None
            self._old = None
            self._termios = None
            self._tty = False
            self._q = None
            self._tty = sys.stdin.isatty()
            if self._tty:
                try:
                    import msvcrt
                    self._getwch = msvcrt.getwch
                    self._kbhit = msvcrt.kbhit
                    self._win = True
                except ImportError:
                    import termios
                    import tty
                    self._termios = termios
                    self._fd = sys.stdin.fileno()
                    self._old = termios.tcgetattr(self._fd)
                    tty.setcbreak(self._fd)
            else:
                # piped stdin: read in a thread so poll() never blocks
                import queue
                import threading
                self._q = queue.Queue()

                def _pump():
                    try:
                        fd = sys.stdin.fileno()
                    except Exception:
                        fd = None
                    while True:
                        if fd is None:
                            ch = sys.stdin.read(1)
                        else:
                            data = os.read(fd, 1)
                            ch = data.decode(errors="ignore")
                        if not ch:
                            self._q.put("q")
                            return
                        self._q.put(ch)

                threading.Thread(target=_pump, daemon=True).start()

        def poll(self, timeout):
            """Wait up to timeout seconds for a key. Returns str or None."""
            if self._win:
                end = time.perf_counter() + timeout
                while True:
                    if self._kbhit():
                        ch = self._getwch()
                        if ch in ("\x00", "\xe0"):  # special key prefix
                            self._getwch()
                            continue
                        return ch
                    if time.perf_counter() >= end:
                        return None
                    time.sleep(0.01)
            if not self._tty:
                import queue
                try:
                    return self._q.get(timeout=timeout)
                except queue.Empty:
                    return None
            import select
            ready, _, _ = select.select([sys.stdin], [], [], timeout)
            if not ready:
                return None
            return sys.stdin.read(1)

        def close(self):
            if self._old is not None:
                self._termios.tcsetattr(self._fd, self._termios.TCSADRAIN, self._old)
                self._old = None

    def current_command(ts):
        """Same split rule as timestamps_to_command: gap > command_gap starts a new command."""
        start = 0
        for i in range(len(ts) - 1):
            if ts[i + 1] - ts[i] > command_gap:
                start = i + 1
        return ts[start:]

    vt = _enable_vt()
    interactive = sys.stdout.isatty()
    width = max(40, min(110, shutil.get_terminal_size((80, 24)).columns - 1))

    print("Keyboard test: SPACE = dot, q = quit")
    print("short gap ~200 ms, long gap ~730-985 ms, command_gap = %d ms" % command_gap)

    keys = _KeySource()
    start = time.perf_counter()
    timestamps = []
    last_cmd = None

    def status_text(now_ms):
        """Return (text, kind) for the live status bar."""
        if not timestamps:
            return ("READY  next command can start now", "ready")
        cur = current_command(timestamps)
        elapsed = now_ms - timestamps[-1]
        n = len(cur)
        if elapsed > command_gap:
            if n == command_length:
                tail = "  last: %s" % (last_cmd.value if isinstance(last_cmd, Command) else last_cmd)
            elif n > command_length:
                tail = "  last: stop (too many dots)"
            else:
                tail = "  (partial command discarded)"
            return ("READY  next command can start now" + tail, "ready")
        wait = (command_gap - elapsed) / 1000.0
        if n < command_length:
            return ("ADD DOT  %d/%d  next dot within %.2f s  (command still open)"
                    % (n, command_length, wait), "collect")
        if n > command_length:
            return ("SPOILED  %d dots -> stop; next command in %.2f s" % (n, wait), "spoiled")
        return ("WAIT  next command in %.2f s  (%s: %s)"
                % (wait, " ".join("." for _ in range(n)),
                   last_cmd.value if isinstance(last_cmd, Command) else last_cmd), "wait")

    def redraw():
        if not interactive:
            return
        now_ms = (time.perf_counter() - start) * 1000.0
        text, kind = status_text(now_ms)
        text = text[:width].ljust(width)
        if vt:
            colour = {"ready": "\x1b[32m", "collect": "\x1b[36m",
                      "wait": "\x1b[33m", "spoiled": "\x1b[31m"}[kind]
            sys.stdout.write("\r\x1b[2K" + colour + text + "\x1b[0m")
        else:
            sys.stdout.write("\r" + text)
        sys.stdout.flush()

    if interactive and vt:
        sys.stdout.write("\x1b[?25l")  # hide cursor while the bar redraws
        sys.stdout.flush()
    redraw()
    try:
        while True:
            key = keys.poll(0.03)
            if key is not None:
                if key in ("q", "Q", "\x03"):
                    break
                if key == " ":
                    t_ms = (time.perf_counter() - start) * 1000.0
                    timestamps.append(t_ms)
                    gap = t_ms - timestamps[-2] if len(timestamps) > 1 else 0.0
                    cur = current_command(timestamps)
                    result = None
                    if len(cur) > command_length:
                        result = Command.stop
                    elif len(cur) == command_length:
                        try:
                            result = timestamps_to_command(cur, commands_map,
                                                           command_length, command_gap)
                        except KeyError:
                            result = "unknown pattern"
                    if result is not None:
                        last_cmd = result
                    if interactive:  # clear the status bar before the log line
                        sys.stdout.write("\r\x1b[2K" if vt else "\r")
                    if len(cur) < command_length:
                        outcome = "stop (incomplete %d/%d)" % (len(cur), command_length)
                    else:
                        outcome = result.value if isinstance(result, Command) else result
                    print("  %2d  t=%8.1f ms  gap=%6.1f ms  -> %s"
                          % (len(timestamps), t_ms, gap, outcome))
            redraw()
    finally:
        keys.close()
        if interactive:
            if vt:
                sys.stdout.write("\x1b[?25h\n\x1b[2K")
            else:
                sys.stdout.write("\n")
            sys.stdout.flush()
    # ----- -----
# ----- -----
