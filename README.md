# SeeSii DDS Signal Generator — virtual front panel

A Tkinter desktop app that replicates the front panel of a **SeeSii / JDS6600-clone
DDS signal generator / counter** and drives the real instrument over USB-serial.

![panel layout](docs/panel.png)

## What it does

- Clean-functional replica of the hardware panel: yellow-on-dark LCD showing the
  active channel (large) plus a summary of the other channel.
- **Soft keys** `FREQ / AMPL / OFFS / DUTY` select the parameter to edit.
- **Arrow keys** `◀ ▶` move the active digit (orange cursor on the LCD).
- **Rotary knob** — drag around it or use the scroll wheel to change the selected
  digit. Arrow keys `↑ ↓` also work.
- **OK** (or `Enter`) commits the pending edit to the instrument.
- **CH1 / CH2** switch which channel the editor targets.
- **WAVE** cycles the waveform (Sine, Square, Pulse, Triangle, …, Lorentz).
- **CH1 OUT / CH2 OUT** toggle each output on/off.
- `MOD / SYS / MEAS` are present but stubbed in this build.

All serial I/O runs on a worker thread, so the UI never blocks on the
~350 ms instrument transactions. Numeric edits are stage-then-commit (an
"EDIT — press OK" indicator shows an uncommitted change); WAVE and output
toggles apply immediately.

## Hardware

Tested against a SeeSii "DDS Signal Generator/Counter" (dual channel, 60 MHz
class). These clones expose a USB-serial bridge:

| | |
|---|---|
| USB bridge | WCH CH340 (`VID 1A86` / `PID 7523`) |
| Baud rate | 115200, 8N1 |
| Protocol | JDS6600 register protocol (`:rNN=…` read, `:wNN=…` write → `:ok`) |

The app auto-detects the CH340 by VID/PID and offers a COM-port dropdown to
override (the port number can change if the adapter re-enumerates).

### JDS6600 registers used

| Register | Meaning | Encoding |
|---|---|---|
| `r20` | output on/off | `ch1,ch2` — `1`=on `0`=off |
| `r21` / `r22` | CH1 / CH2 waveform | code 0–16 |
| `r23` / `r24` | CH1 / CH2 frequency | `raw,unit` — raw = Hz × 100, unit `0` = Hz |
| `r25` / `r26` | CH1 / CH2 amplitude | millivolts (5000 = 5.000 V) |
| `r27` / `r28` | CH1 / CH2 DC offset | `(raw − 1000) / 100` volts |
| `r29` / `r30` | CH1 / CH2 duty cycle | percent × 10 (500 = 50.0 %) |

## Requirements

- Python 3.8+
- [`pyserial`](https://pypi.org/project/pyserial/)

```bash
pip install pyserial
```

## Run

```bash
python seesii_panel.py
```

The app starts **disconnected** so it never fights another program for the port.
Pick the port (the CH340 is pre-selected if found) and click **Connect** — it
reads the instrument's current state into the display.

## Notes / limitations

- No periodic polling: the panel reads state on connect and after each write, so
  changes made from the physical front panel while connected are not reflected
  until the next write or reconnect.
- Duty cycle can be edited for any waveform; the instrument applies it only to
  square/pulse.
- `MOD / SYS / MEAS` menus are not implemented.

## License

MIT — see [LICENSE](LICENSE).
