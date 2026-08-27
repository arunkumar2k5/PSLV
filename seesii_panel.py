#!/usr/bin/env python3
"""
SeeSii / JDS6600-clone DDS Signal Generator - virtual front panel.

Clean-functional Tkinter replica of the hardware panel:
  - Yellow LCD area showing CH1 (active, large) + CH2 (summary)
  - Soft keys  FREQ / AMPL / OFFS / DUTY   (pick the field to edit)
  - WAVE  (cycle waveform)   MOD / SYS / MEAS  (stubbed)
  - Arrow keys  < >          (move the active digit)
  - Rotary knob              (drag around it, or scroll wheel, to change the digit)
  - OK                       (push knob = apply pending edit to hardware)
  - CH1 / CH2                (select which channel the editor targets)
  - Power-style buttons under CH1 / CH2 toggle each output on/off

Talks to the real generator over USB-serial (CH340, VID:PID 1A86:7523) using the
JDS6600 register protocol.  Start disconnected; hit Connect when the port is free.

Requires: pyserial   ->   pip install pyserial
"""

import sys
import time
import threading
import queue
import tkinter as tk
from tkinter import ttk, messagebox

try:
    import serial
    import serial.tools.list_ports
except ImportError:
    serial = None


# --------------------------------------------------------------------------
# Serial / protocol layer
# --------------------------------------------------------------------------

CH340_VID_PID = (0x1A86, 0x7523)   # the SeeSii USB bridge
CH343_VID_PID = (0x1A86, 0x55D3)

WAVES = [
    "Sine", "Square", "Pulse", "Triangle", "PartSine", "CMOS", "DC",
    "HalfWave", "FullWave", "PosLadr", "NegLadr", "Noise", "ExpRise",
    "ExpDecay", "MultiTone", "Sinc", "Lorentz",
]

# JDS6600 register map (channel 1 base; +1 for channel 2)
REG_ONOFF = 20
REG_WAVE = (21, 22)
REG_FREQ = (23, 24)      # value = Hz * 100 ; second field = unit code (0 = Hz)
REG_AMPL = (25, 26)      # mV
REG_OFFS = (27, 28)      # (raw - 1000) / 100  volts
REG_DUTY = (29, 30)      # percent * 10


class JDS6600:
    """Thin, blocking serial client. Call from a worker thread only."""

    def __init__(self, port):
        self.port = port
        self.ser = None

    def open(self):
        self.ser = serial.Serial(self.port, 115200, timeout=0.25)
        time.sleep(0.4)
        self.ser.setDTR(True)
        self.ser.setRTS(True)
        for _ in range(3):
            self.ser.reset_input_buffer()
            time.sleep(0.08)

    def close(self):
        if self.ser:
            try:
                self.ser.close()
            finally:
                self.ser = None

    @property
    def is_open(self):
        return self.ser is not None and self.ser.is_open

    def _txn(self, cmd, settle=0.30):
        self.ser.reset_input_buffer()
        self.ser.write((cmd + "\r\n").encode())
        self.ser.flush()
        time.sleep(settle)
        out = b""
        deadline = time.time() + 1.0
        while time.time() < deadline:
            chunk = self.ser.read(256)
            if chunk:
                out += chunk
                if out.endswith(b"\r\n"):
                    break
            elif out:
                break
        return out.decode(errors="replace").strip()

    def read_reg(self, reg):
        resp = self._txn(f":r{reg:02d}=0.")
        # ":rNN=v1,v2,...."
        if "=" in resp:
            payload = resp.split("=", 1)[1].rstrip(".")
            return payload.split(",")
        return []

    def write_reg(self, reg, *values):
        val = ",".join(str(v) for v in values)
        resp = self._txn(f":w{reg:02d}={val}.")
        return resp.lower().startswith(":ok")

    # -- high level snapshot --------------------------------------------------
    def snapshot(self):
        s = {}
        onoff = self.read_reg(REG_ONOFF)
        s["ch1_on"] = len(onoff) > 0 and onoff[0] == "1"
        s["ch2_on"] = len(onoff) > 1 and onoff[1] == "1"
        for i, ch in enumerate((1, 2)):
            w = self.read_reg(REG_WAVE[i])
            s[f"ch{ch}_wave"] = int(w[0]) if w and w[0].isdigit() else 0
            f = self.read_reg(REG_FREQ[i])
            s[f"ch{ch}_freq"] = (int(f[0]) / 100.0) if f and f[0].isdigit() else 0.0
            a = self.read_reg(REG_AMPL[i])
            s[f"ch{ch}_ampl"] = (int(a[0]) / 1000.0) if a and a[0].isdigit() else 0.0
            o = self.read_reg(REG_OFFS[i])
            s[f"ch{ch}_offs"] = ((int(o[0]) - 1000) / 100.0) if o and o[0].lstrip('-').isdigit() else 0.0
            d = self.read_reg(REG_DUTY[i])
            s[f"ch{ch}_duty"] = (int(d[0]) / 10.0) if d and d[0].isdigit() else 0.0
        return s


# --------------------------------------------------------------------------
# Worker thread: serializes all port access, keeps the GUI responsive
# --------------------------------------------------------------------------

class SerialWorker(threading.Thread):
    def __init__(self, result_q):
        super().__init__(daemon=True)
        self.cmd_q = queue.Queue()
        self.result_q = result_q
        self.dev = None
        self._stop = threading.Event()

    def submit(self, kind, **kw):
        self.cmd_q.put((kind, kw))

    def stop(self):
        self._stop.set()
        self.cmd_q.put(("_quit", {}))

    def run(self):
        while not self._stop.is_set():
            try:
                kind, kw = self.cmd_q.get(timeout=0.2)
            except queue.Empty:
                continue
            try:
                self._handle(kind, kw)
            except Exception as e:                       # noqa: BLE001
                self.result_q.put(("error", {"msg": f"{kind}: {e}"}))
                if kind == "connect":
                    self.dev = None
                    self.result_q.put(("status", {"connected": False}))

    def _handle(self, kind, kw):
        if kind == "_quit":
            if self.dev:
                self.dev.close()
            return

        if kind == "connect":
            if self.dev:
                self.dev.close()
            self.dev = JDS6600(kw["port"])
            self.dev.open()
            self.result_q.put(("status", {"connected": True, "port": kw["port"]}))
            self.result_q.put(("snapshot", self.dev.snapshot()))
            return

        if kind == "disconnect":
            if self.dev:
                self.dev.close()
            self.dev = None
            self.result_q.put(("status", {"connected": False}))
            return

        if not (self.dev and self.dev.is_open):
            self.result_q.put(("error", {"msg": "not connected"}))
            return

        if kind == "refresh":
            self.result_q.put(("snapshot", self.dev.snapshot()))

        elif kind == "set_wave":
            ch = kw["ch"]
            self.dev.write_reg(REG_WAVE[ch - 1], kw["code"])
            self.result_q.put(("snapshot", self.dev.snapshot()))

        elif kind == "set_freq":
            ch = kw["ch"]
            raw = max(0, int(round(kw["hz"] * 100)))
            self.dev.write_reg(REG_FREQ[ch - 1], raw, 0)
            self.result_q.put(("snapshot", self.dev.snapshot()))

        elif kind == "set_ampl":
            ch = kw["ch"]
            raw = max(0, int(round(kw["volts"] * 1000)))
            self.dev.write_reg(REG_AMPL[ch - 1], raw)
            self.result_q.put(("snapshot", self.dev.snapshot()))

        elif kind == "set_offs":
            ch = kw["ch"]
            raw = int(round(kw["volts"] * 100)) + 1000
            raw = min(2000, max(0, raw))
            self.dev.write_reg(REG_OFFS[ch - 1], raw)
            self.result_q.put(("snapshot", self.dev.snapshot()))

        elif kind == "set_duty":
            ch = kw["ch"]
            raw = min(999, max(0, int(round(kw["pct"] * 10))))
            self.dev.write_reg(REG_DUTY[ch - 1], raw)
            self.result_q.put(("snapshot", self.dev.snapshot()))

        elif kind == "set_output":
            c1 = "1" if kw["ch1"] else "0"
            c2 = "1" if kw["ch2"] else "0"
            self.dev.write_reg(REG_ONOFF, c1, c2)
            self.result_q.put(("snapshot", self.dev.snapshot()))


# --------------------------------------------------------------------------
# The panel GUI
# --------------------------------------------------------------------------

# colours (clean-functional, nods to the real unit)
CASE = "#ece9e1"
PANEL = "#2b6ea3"
LCD_BG = "#1b1f17"
LCD_FG = "#e8e23a"
LCD_DIM = "#8a8a2a"
LCD_ACCENT = "#7fd0ff"
BTN = "#c9cdd2"
BTN_ACTIVE = "#9fd4ff"
BTN_TEXT = "#20242a"
KNOB = "#c6cacf"
KNOB_RING = "#8b9096"

FIELDS = ["FREQ", "AMPL", "OFFS", "DUTY"]

# per-field editing config: step for the selected decade is 10**digit * unit
FIELD_CFG = {
    #        min       max        decimals  digits(int, frac)   unit label
    "FREQ": (0.0,      60_000_000.0, 2,      (8, 2), "Hz"),
    "AMPL": (0.0,      20.0,         3,      (2, 3), "V"),
    "OFFS": (-10.0,    10.0,         2,      (2, 2), "V"),
    "DUTY": (0.0,      99.9,         1,      (2, 1), "%"),
}


class PanelApp:
    def __init__(self, root):
        self.root = root
        root.title("SeeSii DDS Signal Generator - virtual panel")
        root.configure(bg=CASE)
        root.resizable(False, False)

        self.result_q = queue.Queue()
        self.worker = SerialWorker(self.result_q)
        self.worker.start()

        self.connected = False
        self.active_ch = 1
        self.active_field = "FREQ"
        self.active_digit = 0          # 0 = ones place of the integer part
        self.state = {                 # last known / pending values
            "ch1_on": False, "ch2_on": False,
            "ch1_wave": 0, "ch2_wave": 0,
            "ch1_freq": 0.0, "ch2_freq": 0.0,
            "ch1_ampl": 0.0, "ch2_ampl": 0.0,
            "ch1_offs": 0.0, "ch2_offs": 0.0,
            "ch1_duty": 0.0, "ch2_duty": 0.0,
        }
        self.dirty = False             # unсommitted edit pending OK

        self._build_ui()
        self._refresh_ports()
        self._poll_results()

    # ---- UI construction -------------------------------------------------
    def _build_ui(self):
        outer = tk.Frame(self.root, bg=CASE, padx=16, pady=14)
        outer.pack()

        # connection bar
        bar = tk.Frame(outer, bg=CASE)
        bar.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 12))
        tk.Label(bar, text="Port:", bg=CASE, fg="#333").pack(side="left")
        self.port_var = tk.StringVar()
        self.port_combo = ttk.Combobox(bar, textvariable=self.port_var,
                                       width=32, state="readonly")
        self.port_combo.pack(side="left", padx=6)
        tk.Button(bar, text="Rescan", command=self._refresh_ports).pack(side="left")
        self.connect_btn = tk.Button(bar, text="Connect", width=11,
                                     command=self._toggle_connect)
        self.connect_btn.pack(side="left", padx=(10, 0))
        self.status_lbl = tk.Label(bar, text="disconnected", bg=CASE, fg="#a00")
        self.status_lbl.pack(side="left", padx=10)

        # main body: LCD + soft keys on the left, control cluster on the right
        body = tk.Frame(outer, bg=PANEL, padx=14, pady=14)
        body.grid(row=1, column=0, columnspan=2)

        left = tk.Frame(body, bg=PANEL)
        left.grid(row=0, column=0, padx=(0, 14))

        # LCD
        self.lcd = tk.Canvas(left, width=330, height=210, bg=LCD_BG,
                             highlightthickness=2, highlightbackground="#0c0f0a")
        self.lcd.grid(row=0, column=0, rowspan=5)

        # soft keys down the right edge of the LCD
        for i, f in enumerate(FIELDS):
            b = tk.Button(left, text=f, width=6, bg=BTN, fg=BTN_TEXT,
                          relief="raised", command=lambda x=f: self._pick_field(x))
            b.grid(row=i, column=1, padx=(8, 0), pady=3, sticky="n")
            setattr(self, f"softkey_{f}", b)

        # right cluster: menu keys, arrows, OK, CH buttons, knob
        right = tk.Frame(body, bg=PANEL)
        right.grid(row=0, column=1)

        self._menu_btn(right, "WAVE", 0, 0, self._cycle_wave)
        self._menu_btn(right, "MOD", 0, 1, lambda: self._stub("MOD"))
        self._menu_btn(right, "SYS", 0, 2, lambda: self._stub("SYS"))
        self._menu_btn(right, "MEAS", 1, 0, lambda: self._stub("MEAS"))
        self._menu_btn(right, "◀", 1, 1, lambda: self._move_digit(+1))
        self._menu_btn(right, "▶", 1, 2, lambda: self._move_digit(-1))
        self._menu_btn(right, "OK", 2, 0, self._commit)
        self.ch1_btn = self._menu_btn(right, "CH1", 2, 1,
                                      lambda: self._pick_channel(1))
        self.ch2_btn = self._menu_btn(right, "CH2", 2, 2,
                                      lambda: self._pick_channel(2))

        # knob
        self.knob = tk.Canvas(right, width=140, height=140, bg=PANEL,
                              highlightthickness=0)
        self.knob.grid(row=0, column=3, rowspan=3, padx=(18, 0))
        self.knob.bind("<Button-1>", self._knob_press)
        self.knob.bind("<B1-Motion>", self._knob_drag)
        self.knob.bind("<MouseWheel>", self._knob_wheel)             # Windows / Mac
        self.knob.bind("<Button-4>", lambda e: self._nudge(+1))       # Linux
        self.knob.bind("<Button-5>", lambda e: self._nudge(-1))
        self._knob_angle = 0.0
        self._drag_prev = None

        # output section: BNCs + on/off buttons
        outs = tk.Frame(body, bg=PANEL)
        outs.grid(row=1, column=0, columnspan=2, pady=(14, 0))
        self._bnc(outs, "Ext.IN", "#9aa0a6", 0)
        self._bnc(outs, "CH1", "#e6c619", 1)
        self._bnc(outs, "CH2", "#3aa6d8", 2)
        self.out1_btn = tk.Button(outs, text="CH1 OUT", width=10, bg=BTN,
                                  command=lambda: self._toggle_output(1))
        self.out1_btn.grid(row=1, column=1, pady=(8, 0))
        self.out2_btn = tk.Button(outs, text="CH2 OUT", width=10, bg=BTN,
                                  command=lambda: self._toggle_output(2))
        self.out2_btn.grid(row=1, column=2, pady=(8, 0))

        # keyboard shortcuts
        self.root.bind("<Left>", lambda e: self._move_digit(+1))
        self.root.bind("<Right>", lambda e: self._move_digit(-1))
        self.root.bind("<Up>", lambda e: self._nudge(+1))
        self.root.bind("<Down>", lambda e: self._nudge(-1))
        self.root.bind("<Return>", lambda e: self._commit())

        self._render_lcd()
        self._update_channel_buttons()

    def _menu_btn(self, parent, text, r, c, cmd):
        b = tk.Button(parent, text=text, width=5, height=2, bg=BTN, fg=BTN_TEXT,
                      relief="raised", command=cmd)
        b.grid(row=r, column=c, padx=4, pady=4)
        return b

    def _bnc(self, parent, label, color, col):
        f = tk.Frame(parent, bg=PANEL)
        f.grid(row=0, column=col, padx=14)
        c = tk.Canvas(f, width=46, height=46, bg=PANEL, highlightthickness=0)
        c.create_oval(4, 4, 42, 42, fill=color, outline="#20242a", width=2)
        c.create_oval(17, 17, 29, 29, fill="#20242a", outline="")
        c.pack()
        tk.Label(f, text=label, bg=PANEL, fg="white",
                 font=("Segoe UI", 9, "bold")).pack()

    # ---- port handling -------------------------------------------------
    def _refresh_ports(self):
        if serial is None:
            self.port_combo["values"] = ["(pyserial not installed)"]
            return
        ports = list(serial.tools.list_ports.comports())
        labels, preferred = [], None
        for p in ports:
            tag = ""
            vidpid = (p.vid, p.pid)
            if vidpid == CH340_VID_PID:
                tag = "  <- SeeSii CH340"
                preferred = f"{p.device}{tag}"
            elif vidpid == CH343_VID_PID:
                tag = "  (CH343)"
            labels.append(f"{p.device}{tag}")
        if not labels:
            labels = ["(no serial ports found)"]
        self.port_combo["values"] = labels
        if preferred:
            self.port_var.set(preferred)
        elif not self.port_var.get() and labels:
            self.port_var.set(labels[0])

    def _selected_port(self):
        raw = self.port_var.get()
        return raw.split()[0] if raw else ""

    def _toggle_connect(self):
        if self.connected:
            self.worker.submit("disconnect")
            self.connect_btn.config(text="Connect")
        else:
            port = self._selected_port()
            if not port or port.startswith("("):
                messagebox.showwarning("No port", "Pick a serial port first.")
                return
            self.status_lbl.config(text="connecting...", fg="#a60")
            self.worker.submit("connect", port=port)

    # ---- editing model ------------------------------------------------
    def _cur_value(self):
        return self.state[f"ch{self.active_ch}_{self.active_field.lower()}"]

    def _set_cur_value(self, v):
        lo, hi, dec, _, _ = FIELD_CFG[self.active_field]
        v = max(lo, min(hi, v))
        self.state[f"ch{self.active_ch}_{self.active_field.lower()}"] = round(v, dec)
        self.dirty = True
        self._render_lcd()

    def _digit_step(self):
        # active_digit >= 0 -> integer decade;  < 0 -> fractional decade
        return 10.0 ** self.active_digit

    def _nudge(self, direction):
        if not self.connected:
            return
        self._set_cur_value(self._cur_value() + direction * self._digit_step())

    def _move_digit(self, delta):
        _, _, _, (nint, nfrac), _ = FIELD_CFG[self.active_field]
        self.active_digit = max(-nfrac, min(nint - 1, self.active_digit + delta))
        self._render_lcd()

    def _pick_field(self, f):
        self.active_field = f
        self.active_digit = 0
        self.dirty = False
        self._sync_softkeys()
        self._render_lcd()

    def _pick_channel(self, ch):
        self.active_ch = ch
        self.active_digit = 0
        self.dirty = False
        self._update_channel_buttons()
        self._render_lcd()

    def _sync_softkeys(self):
        for f in FIELDS:
            b = getattr(self, f"softkey_{f}")
            b.config(bg=BTN_ACTIVE if f == self.active_field else BTN,
                     relief="sunken" if f == self.active_field else "raised")

    def _update_channel_buttons(self):
        self.ch1_btn.config(bg=BTN_ACTIVE if self.active_ch == 1 else BTN,
                            relief="sunken" if self.active_ch == 1 else "raised")
        self.ch2_btn.config(bg=BTN_ACTIVE if self.active_ch == 2 else BTN,
                            relief="sunken" if self.active_ch == 2 else "raised")

    # ---- commands to hardware ---------------------------------------
    def _commit(self):
        if not self.connected or not self.dirty:
            return
        ch = self.active_ch
        f = self.active_field
        v = self._cur_value()
        if f == "FREQ":
            self.worker.submit("set_freq", ch=ch, hz=v)
        elif f == "AMPL":
            self.worker.submit("set_ampl", ch=ch, volts=v)
        elif f == "OFFS":
            self.worker.submit("set_offs", ch=ch, volts=v)
        elif f == "DUTY":
            self.worker.submit("set_duty", ch=ch, pct=v)
        self.dirty = False

    def _cycle_wave(self):
        if not self.connected:
            return
        ch = self.active_ch
        code = (self.state[f"ch{ch}_wave"] + 1) % len(WAVES)
        self.state[f"ch{ch}_wave"] = code
        self._render_lcd()
        self.worker.submit("set_wave", ch=ch, code=code)

    def _toggle_output(self, ch):
        if not self.connected:
            return
        key = f"ch{ch}_on"
        self.state[key] = not self.state[key]
        self.worker.submit("set_output",
                           ch1=self.state["ch1_on"], ch2=self.state["ch2_on"])
        self._render_lcd()

    def _stub(self, name):
        messagebox.showinfo(name, f"{name} menu is not implemented in this build.")

    # ---- knob interaction -----------------------------------------
    def _knob_press(self, e):
        self._drag_prev = self._angle_from_event(e)

    def _knob_drag(self, e):
        if self._drag_prev is None:
            return
        a = self._angle_from_event(e)
        d = a - self._drag_prev
        # wrap to -180..180
        while d > 180:
            d -= 360
        while d < -180:
            d += 360
        self._knob_accum = getattr(self, "_knob_accum", 0.0) + d
        while self._knob_accum >= 15.0:        # one detent per 15 degrees
            self._knob_accum -= 15.0
            self._nudge(+1)
        while self._knob_accum <= -15.0:
            self._knob_accum += 15.0
            self._nudge(-1)
        self._drag_prev = a
        self._knob_angle += d
        self._draw_knob()

    def _knob_wheel(self, e):
        self._nudge(+1 if e.delta > 0 else -1)
        self._knob_angle += 15 if e.delta > 0 else -15
        self._draw_knob()

    def _angle_from_event(self, e):
        import math
        cx, cy = 70, 70
        return math.degrees(math.atan2(e.y - cy, e.x - cx))

    def _draw_knob(self):
        import math
        k = self.knob
        k.delete("all")
        k.create_oval(10, 10, 130, 130, fill=KNOB, outline=KNOB_RING, width=3)
        k.create_oval(26, 26, 114, 114, fill=KNOB, outline="#b0b4b9")
        ang = math.radians(self._knob_angle - 90)
        x = 70 + 44 * math.cos(ang)
        y = 70 + 44 * math.sin(ang)
        k.create_line(70, 70, x, y, fill="#4a4f55", width=4, capstyle="round")
        k.create_text(70, 132, text="turn = edit digit   push OK = apply",
                      fill="#dfe3e8", font=("Segoe UI", 7))

    # ---- LCD rendering -------------------------------------------
    def _render_lcd(self):
        c = self.lcd
        c.delete("all")
        ch = self.active_ch
        other = 2 if ch == 1 else 1

        # --- active channel block (top) ---
        on = self.state[f"ch{ch}_on"]
        c.create_text(10, 14, anchor="w", fill=LCD_FG,
                      font=("Consolas", 11, "bold"),
                      text=f"CH{ch}=  {WAVES[self.state[f'ch{ch}_wave']]}")
        c.create_rectangle(250, 6, 322, 24,
                           outline=LCD_ACCENT, fill="" if not on else LCD_ACCENT)
        c.create_text(286, 15, fill=LCD_BG if on else LCD_ACCENT,
                      font=("Consolas", 9, "bold"), text="ON" if on else "OFF")

        # the big edited line = active field value
        big = self._format_field_string(self.active_field, self._cur_value())
        c.create_text(14, 46, anchor="w", fill=LCD_FG,
                      font=("Consolas", 20, "bold"), text=big)
        # digit cursor underline
        self._draw_digit_cursor(c, 14, 46, self.active_field, self._cur_value())

        unit = FIELD_CFG[self.active_field][4]
        c.create_text(300, 46, anchor="e", fill=LCD_DIM,
                      font=("Consolas", 11), text=f"[{self.active_field}] {unit}")

        # secondary readouts for the active channel
        y = 78
        for f in FIELDS:
            if f == self.active_field:
                continue
            val = self.state[f"ch{ch}_{f.lower()}"]
            c.create_text(14, y, anchor="w", fill=LCD_DIM,
                          font=("Consolas", 10),
                          text=f"{f:5s}: {self._format_field_string(f, val)} "
                               f"{FIELD_CFG[f][4]}")
            y += 16

        if self.dirty:
            c.create_text(316, 78, anchor="e", fill="#ff9a3a",
                          font=("Consolas", 9, "bold"), text="EDIT - press OK")

        # --- divider ---
        c.create_line(6, 138, 324, 138, fill="#3a3f30")

        # --- other channel summary (bottom) ---
        on2 = self.state[f"ch{other}_on"]
        c.create_text(10, 152, anchor="w", fill=LCD_DIM,
                      font=("Consolas", 10, "bold"),
                      text=f"CH{other}= {WAVES[self.state[f'ch{other}_wave']]}"
                           f"   {'ON' if on2 else 'OFF'}")
        c.create_text(10, 170, anchor="w", fill=LCD_DIM, font=("Consolas", 9),
                      text=f"FREQ:{self._format_field_string('FREQ', self.state[f'ch{other}_freq'])} Hz  "
                           f"AMPL:{self.state[f'ch{other}_ampl']:.3f}V")
        c.create_text(10, 186, anchor="w", fill=LCD_DIM, font=("Consolas", 9),
                      text=f"OFFS:{self.state[f'ch{other}_offs']:+.2f}V  "
                           f"DUTY:{self.state[f'ch{other}_duty']:.1f}%")

        if not self.connected:
            c.create_text(165, 105, fill="#ff7a7a",
                          font=("Consolas", 12, "bold"),
                          text="- NOT CONNECTED -")

    def _format_field_string(self, field, value):
        _, _, dec, (nint, nfrac), _ = FIELD_CFG[field]
        s = f"{value:0{nint + 1 + dec}.{dec}f}"
        return s

    def _draw_digit_cursor(self, c, x0, y, field, value):
        _, _, dec, (nint, nfrac), _ = FIELD_CFG[field]
        s = self._format_field_string(field, value)
        # character index of the active digit
        dot = s.index(".")
        if self.active_digit >= 0:
            idx = dot - 1 - self.active_digit
        else:
            idx = dot + (-self.active_digit)
        idx = max(0, min(len(s) - 1, idx))
        char_w = 12.6            # approx width of Consolas 20 bold
        cx = x0 + idx * char_w
        c.create_line(cx, y + 14, cx + char_w - 2, y + 14,
                      fill="#ff9a3a", width=3)

    # ---- result pump ------------------------------------------
    def _poll_results(self):
        try:
            while True:
                kind, data = self.result_q.get_nowait()
                self._on_result(kind, data)
        except queue.Empty:
            pass
        self.root.after(80, self._poll_results)

    def _on_result(self, kind, data):
        if kind == "status":
            self.connected = data.get("connected", False)
            if self.connected:
                self.status_lbl.config(
                    text=f"connected  {data.get('port','')}", fg="#070")
                self.connect_btn.config(text="Disconnect")
            else:
                self.status_lbl.config(text="disconnected", fg="#a00")
                self.connect_btn.config(text="Connect")
            self._render_lcd()

        elif kind == "snapshot":
            for k, v in data.items():
                self.state[k] = v
            self.dirty = False
            self._draw_knob()
            self._sync_softkeys()
            self._update_channel_buttons()
            self._render_lcd()

        elif kind == "error":
            self.status_lbl.config(text=data["msg"][:60], fg="#a00")

    # ---- shutdown --------------------------------------------
    def on_close(self):
        try:
            self.worker.stop()
        finally:
            self.root.destroy()


def main():
    if serial is None:
        root = tk.Tk()
        root.withdraw()
        messagebox.showerror(
            "Missing dependency",
            "pyserial is required.\n\n    pip install pyserial")
        return
    root = tk.Tk()
    app = PanelApp(root)
    root.protocol("WM_DELETE_WINDOW", app.on_close)
    root.mainloop()


if __name__ == "__main__":
    main()
