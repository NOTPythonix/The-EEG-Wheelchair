ALLEY WHEELCHAIR — FUTURE EEG INPUT TEMPLATE
============================================

FILES
-----
ALLEY_Wheelchair.py                 Main wheelchair dashboard / bridge program
EEG.py                              Future EEG headset code goes here

WHAT CHANGED
------------
- The main controller can optionally load EEG.py using --enable-eeg.
- EEG.py is a starter template. It does not connect to a headset or generate
  movement commands until you add the decoder/reader code.
- EEG commands pass through the same controller state path and watchdog as
  other commands. A timeout requests STOP.
- EEG.py does not write to the MCP4725 DACs directly.
- DAC output is still DISABLED by default. --enable-eeg does not arm the DACs.

MOVEMENT PATH (KEYBOARD -> DAC -> CHAIR)
----------------------------------------
WASD does not talk to the DACs directly. The path is:

  browser W/A/S/D or terminal W/A/S/D
    -> WebSocket ws://JETSON-IP:8011  ->  ALLEY_Wheelchair.py
    -> voltage for that axis          ->  MCP4725 over I2C
    -> joystick X / Y lines on the chair controller

The script only writes I2C when a direction actually changes, so holding a key
costs no extra bus traffic; the browser refreshes the command every 250 ms so
the 0.85 s watchdog does not expire while a key is held.

Ports (must match index.html):
  HTTP dashboard   8010
  WebSocket        8011

Axis wiring:
  MCP1 (0x60) = Y axis, throttle   forward / backward
  MCP2 (0x61) = X axis, steering   left / right
  neutral on both lines = 2.5 V (STOP, key released, watchdog, disconnect)

Every key deflects its own axis by the same movement setpoint, which starts at
1.0 V: forward 1.5 V, backward 3.5 V, left 1.5 V, right 3.5 V. E raises the
setpoint and Q lowers it by the current increment, which starts at 0.1 V; R
cycles the increment between 0.1 V, 1.0 V and 0.01 V, so the whole WASD group
gets stronger or weaker together. The side above neutral is clipped to the selected
profile (3.3 V by default), so backward/right read 3.3 V until you run with
--voltage-mode 5.0 on a 5 V DAC supply.

Only the commanded axis leaves 2.5 V, so W/S never deflect the steering line
and A/D never deflect the throttle line. If your harness is wired the other
way around, swap MCP1_AXIS / MCP2_AXIS at the top of ALLEY_Wheelchair.py, and
calibrate AXIS_NEUTRAL, DEFAULT_MOVEMENT_VOLTAGE and VOLTAGE_STEPS against
measured joystick voltages before connecting the chair controller.

Those constants are checked when the bridge starts, so a swapped or misspelled
axis, a missing direction, or an invalid step stops it with an error before any
DAC can be armed. The axis map printed at startup and at the arming prompt is
generated from that same table, so it always shows the values actually in use.

No voltage is produced unless the bridge is started with --enable-dac and the
confirmation phrase is typed at a terminal. With DAC output disarmed, WASD
only updates the dashboard state readouts.

For repeated bench runs, --enable-dac --confirm-arm (or ALLEY_CONFIRM_ARM=1)
replaces the typed phrase with the same acknowledgment, so it also works from a
non-interactive shell. The DACs still stay disarmed unless --enable-dac is given,
and every arming run still prints the axis map, the output cap and the neutral
voltage it is about to write before it touches I2C.

INSTALL
-------
Copy ALLEY_Wheelchair.py and EEG.py into the same folder on the Jetson.
For example:

  mkdir -p ~/The-EEG-Wheelchair
  cd ~/The-EEG-Wheelchair

Copy both files into that directory, then run the normal dashboard mode:

  python3 ALLEY_Wheelchair.py

To load the EEG extension point (still no headset decoding and no DAC output):

  python3 ALLEY_Wheelchair.py --enable-eeg

The existing bridge setup still requires its token file and --allowed-subnet
configuration, normally supplied by your installed service/launcher. If you
start the script manually, use the same arguments as your current installation.

HOW TO ADD YOUR EEG CODE LATER
-----------------------------
1. Open EEG.py.
2. Add the ESP32-S3 USB serial reader and frame parser in this file.
3. Validate the planned frame structure before using channel data:
     start byte: 0xA0
     payload:   57 bytes (EEG + IMU)
     end byte:  0xC0
     serial:    115200 baud, 8-N-1 (planned)
4. In your classifier, publish only stable, validated movement intents by calling
   send_command("forward"), send_command("backward"), send_command("left"),
   send_command("right"), or send_command("stop").
5. Keep EEG updates flowing while a movement state is held. If fresh commands
   stop arriving, the bridge watchdog requests STOP after 0.85 seconds.

SAFETY
------
- Start with DAC output DISABLED. Verify EEG parsing and command display first.
- Do not use EEG commands to move a person-carrying wheelchair until the entire
  system has independent safety review and controlled bench testing.
- EEG classification is noisy by nature. Add confidence thresholds, stable
  dwell time, neutral/release handling, stale-data detection, and fail-to-STOP.
- Do not rely on this software watchdog as a safety-rated emergency stop.
- Keep a physical emergency power disconnect available.
- The existing STOP request is 2.5 V / 2.5 V and has not been independently
  verified as the chair controller's true neutral voltage.
