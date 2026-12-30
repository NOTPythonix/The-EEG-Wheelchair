# Code adapted from NeuroPawn: https://github.com/NeuroPawn/motor-imagery/blob/main/data_collect.py
# File adapted by OpenChamber (DeepSeek V4.1 Flash 1017)

import os, time, random
import numpy as np
from collections import defaultdict
from brainflow.board_shim import BoardShim, BrainFlowInputParams
from scipy.signal import butter, sosfilt, sosfilt_zi

# ====== USER CONFIG ======
board_id        = 66
serial_port     = input("What port: ")
PROMPT_COUNTS   = False

# process per live filter step
STEP_SAMPLES = 1

# Output
PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
output_dir = os.path.join(PROJECT_ROOT, "data")

# Channel Order (board order must match)
chan_names  = ["CP3", "Fp2", "Fp1", "Cz", "FC6", "FC5", "C3", "C4"]

# ====== Helpers ======
# board sampling frequency is not exact
# initial buffer timestamps used to get average

def _ask_int(prompt: str, default: int) -> int:
    try:
        s = input(f"{prompt} [{default}]: ").strip()
        return int(s) if s != "" else default
    except Exception:
        print("  (Using default)")
        return default

def fix_len(x, target):
    # x shape expected: (n_ch, n)
    n = x.shape[1] if x.ndim == 2 else 0
    if n == target:
        return x
    if n > target:
        return x[:, -target:]
    if n == 0:
        return np.zeros((x.shape[0], target), dtype=x.dtype)
    pad = target - n
    return np.pad(x, ((0,0),(pad,0)), mode="edge")

def append_chunk(buf, chunk):
    if buf is None or buf.size == 0:
        out = chunk.copy()
    else:
        out = np.concatenate([buf, chunk], axis=1)
    # cap length to last MAX_KEEP samples
    if out.shape[1] > MAX_KEEP:
        out = out[:, -MAX_KEEP:]
    return out

# ====== Live Filter Bank ======
BAND = (20, 50)
FILTER_ORDER = 4

def design_band_sos(low, high, fs, order=4):
    # protect very-low edge
    low = max(low, 0.001)
    nyq = 0.5 * fs
    wp = [low/nyq, high/nyq]
    return butter(order, wp, btype='bandpass', output='sos')

# ====== Runtime state (filled in by setup_board) ======
board             = None
eeg_channels      = []
sr_decl           = None
ts_ch             = None
n_ch              = 0
samples_per_trial = None
MAX_KEEP          = None
band_sos          = {}
band_zi           = {}

raw_buf           = None                                # (n_ch, T)
filt_bufs         = None   # each (n_ch, T)
total_samples     = 0                                   # processed samples (time axis length)

# ====== Live processing ======

def process_live_chunk(eeg_chunk: np.ndarray):
    global raw_buf, filt_bufs, total_samples
    # append raw
    raw_buf = append_chunk(raw_buf, eeg_chunk)

    # step through in configured STEP_SAMPLES for stateful filtering
    k = eeg_chunk.shape[1]
    start = 0
    while start < k:
        end = min(start + STEP_SAMPLES, k)
        step = eeg_chunk[:, start:end]  # (n_ch, m)
        m = step.shape[1]

        # filter each band, channel-wise with persistent zi
        sos = band_sos
        # accumulate band output for this step
        out_step = np.zeros_like(step)
        for ci in range(n_ch):
            y, band_zi[ci] = sosfilt(sos, step[ci], zi=band_zi[ci])
            out_step[ci] = y
        filt_bufs = append_chunk(filt_bufs, out_step)

        total_samples += m
        start = end

# Pull-and-process whatever the board has; keep UI responsive
def pump_until(at_least_samples_more: int = 0, max_wait_s: float = 2.0):
    """Process live data until we've added >= at_least_samples_more new samples or timeout."""
    target = total_samples + max(0, at_least_samples_more)
    t0 = time.time()
    while total_samples < target and (time.time() - t0) < max_wait_s:
        # read & clear buffer from device
        new = board.get_board_data()
        if new.size == 0:
            time.sleep(0.002)
            continue
        eeg = new[eeg_channels]
        if eeg.ndim == 1:
            eeg = eeg[:, None]
        process_live_chunk(eeg)

def run_for_seconds(secs: float):
    """Keep processing for 'secs' seconds (approx, driven by device buffer availability)."""
    t_end = time.time() + secs
    while time.time() < t_end:
        new = board.get_board_data()
        if new.size == 0:
            time.sleep(0.002)
            continue
        eeg = new[eeg_channels]
        if eeg.ndim == 1:
            eeg = eeg[:, None]
        process_live_chunk(eeg)

def capture_trial_at_current_index(label: str, end_idx: int):
    """
    Slice the last samples_per_trial samples from the *current* live buffers.
    If you're using a capped/ring buffer, you can't use absolute end_idx.
    """
    buf_len = raw_buf.shape[1]                       # <— use live buffer length
    s1 = buf_len
    s0 = max(0, buf_len - samples_per_trial)
    trial = {
        "label": label,
        "raw_eeg": raw_buf[:, s0:s1].copy()
    }
    per_band = BAND
    return trial, per_band

# ====== Board lifecycle ======

def setup_board():
    global board, eeg_channels, sr_decl, ts_ch, n_ch
    global samples_per_trial, MAX_KEEP, band_sos, band_zi, filt_bufs
    global raw_buf, total_samples

    BoardShim.enable_dev_board_logger()
    params = BrainFlowInputParams()
    params.serial_port = serial_port
    board = BoardShim(board_id, params)

    print("🔌 Preparing board session...")
    board.prepare_session()
    board.start_stream()
    time.sleep(3.0)

    # Per-channel configuration you had (chon gains can be adjusted)
    commands = [
        "chon_1_12", "rldadd_1", "chon_2_12", "rldadd_2",
        "chon_3_12", "rldadd_3", "chon_4_12", "rldadd_4",
        "chon_5_12", "rldadd_5", "chon_6_12", "rldadd_6",
        "chon_7_12", "rldadd_7", "chon_8_12", "rldadd_8"
    ]
    for cmd in commands:
        board.config_board(cmd)
        time.sleep(1.5)
    time.sleep(2.0)
    board.get_board_data()  # clear buffer after cfg
    time.sleep(2.0)

    # ====== Sampling rate & channels ======
    sr_decl      = BoardShim.get_sampling_rate(board_id)
    ts_ch        = BoardShim.get_timestamp_channel(board_id)
    eeg_channels = board.get_eeg_channels(board_id)
    n_ch         = len(eeg_channels)

    MAX_KEEP          = int(round(sr_decl * 5.0))

    # Per-band: sos and per-channel zi states
    band_sos = design_band_sos(BAND[0], BAND[1], sr_decl, FILTER_ORDER)
    band_zi  = [sosfilt_zi(band_sos) for _ in range(n_ch)]

    # reset buffers in place (never rebind filt_bufs)
    raw_buf = None
    filt_bufs = None
    total_samples = 0


def close_board():
    global board
    if board is None:
        return
    try:
        board.stop_stream()
        board.release_session()
        print("🧠 Board session ended.")
    finally:
        board = None

# ====== COLLECT SESSION (continuous EEG, keypress labels) ======

# ----- Code from Freebuff (DeepSeek V4.1 Flash 1214) -----
COMMANDS = {
    ". . . . .":     "toggle",
    ". . . .   .":   "forward",
    ". . .   . .":   "left",
    ". .   . . .":   "right",
    ".   . . . .":   "backward",
}
COMMAND_LENGTH   = 5
BREAK_EVERY      = 7
BREAK_SECONDS    = 10.0
PAUSE_AFTER_CMD  = 2.0


def _poll_key():
    """Return one key press from the console, or None if no key is waiting."""
    try:
        import msvcrt
    except ImportError:
        return None
    if msvcrt.kbhit():
        ch = msvcrt.getwch()
        if ch in ("\x00", "\xe0"):  # special key prefix
            msvcrt.getwch()
            return None
        return ch
    return None


def _drain_keys():
    """Throw away keys pressed while we were not listening (pause, break)."""
    while _poll_key() is not None:
        pass


def _wait_space(t0):
    """Wait for one Space tap. Return its time in seconds since t0."""
    while True:
        run_for_seconds(0.002)
        if _poll_key() == " ":
            return time.perf_counter() - t0


def collect_session():
    global MAX_KEEP
    minutes = _ask_int("Run minutes", 5)
    if minutes < 1:
        minutes = 1
    run_seconds = minutes * 60.0
    MAX_KEEP = int(round(sr_decl * (run_seconds + 30.0)))

    # Drop old samples so the session starts at t0
    board.get_board_data()
    t0 = time.perf_counter()

    print("Get ready…")
    for n in (3, 2, 1):
        print(f"{n}…")
        run_for_seconds(1.0)
    _drain_keys()

    clench_time_s = []
    clench_command = []
    clench_number = []
    cmd_count = 0

    while True:
        if time.perf_counter() - t0 >= run_seconds:
            break

        pattern, name = random.choice(list(COMMANDS.items()))
        print(f"\n➡️  {name.upper()}   {pattern}")

        taps = 0
        while taps < COMMAND_LENGTH:
            t_tap = _wait_space(t0)
            taps += 1
            clench_time_s.append(t_tap)
            clench_command.append(name)
            clench_number.append(taps)
            print(f"   {taps}/{COMMAND_LENGTH} clench  t={t_tap:.2f} s")

        cmd_count += 1
        if time.perf_counter() - t0 >= run_seconds:
            break

        if cmd_count % BREAK_EVERY == 0:
            print("☕ Break")
            for s in range(int(BREAK_SECONDS), 0, -1):
                print(f"   {s}…")
                run_for_seconds(1.0)
        else:
            print(f"⏸  Pause {PAUSE_AFTER_CMD:g} s…")
            run_for_seconds(PAUSE_AFTER_CMD)
        _drain_keys()

    # Pull any samples still waiting in the board buffer
    run_for_seconds(0.25)

    return {
        "clench_time_s":  np.array(clench_time_s, dtype=np.float64),
        "clench_command": np.array(clench_command),
        "clench_number":  np.array(clench_number, dtype=np.int32),
        "commands_done":  cmd_count,
    }


def save_session(session):
    session_dir = os.path.join(output_dir, "clench_sessions")
    os.makedirs(session_dir, exist_ok=True)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    path = os.path.join(session_dir, f"clench_{stamp}.npz")

    raw = raw_buf if raw_buf is not None else np.zeros((n_ch, 0))
    filt = filt_bufs if filt_bufs is not None else np.zeros((n_ch, 0))

    np.savez(
        path,
        raw_eeg=raw,
        filtered_eeg=filt,
        sr_decl=np.int32(sr_decl),
        chan_names=np.array(chan_names),
        clench_time_s=session["clench_time_s"],
        clench_command=session["clench_command"],
        clench_number=session["clench_number"],
    )
    print(f"✅ Saved {session['commands_done']} commands, {len(session['clench_time_s'])} clenches to: {path}")
    return path
# ----- -----

def main():
    setup_board()
    try:
        print("EEG channel indices:", eeg_channels)
        print("Assumed names:", chan_names)
        print(f"Declared SR = {sr_decl} Hz | samples_per_trial = {samples_per_trial}")
        print(f"Live step size (per filter update) = {STEP_SAMPLES} samples")

        session = collect_session()
    finally:
        close_board()

    save_session(session)


if __name__ == "__main__":
    main()
