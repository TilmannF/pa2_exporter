#!/usr/bin/env python3
"""A fake dbx DriveRack PA2, for developing against without hardware.

Speaks enough of the device's console protocol to drive the exporter for
real: greeting, authentication, `get`, `sub`, and a continuous stream of
`set` pushes. The simulated show has dynamics — a music-like envelope with
quiet passages, limiters biting on peaks, occasional input clips, preset
recalls and operator tweaks — so dashboards and alert rules can be built and
seen working before anyone touches a live rack.

Settings behave like the device's: each preset has stored values, an edit
latches `Changed` and bumps `StoreCount`. A recall, as on firmware 1.2.0.1:
`Recall` (if the number differs from the last one), `Changed` cleared, an
`unsub` for every \\Preset subscription, a silent load, then `CurrentPreset`
(if it differs) and `StoreCount` + 1. No values are pushed; a client has to
subscribe again to see the loaded preset. Module-wide subscriptions
(`sub "...\\SV\\*"`) get an empty `subr` and display-only pushes.

    python3 tools/mock_pa2.py &
    PA2_HOST=127.0.0.1 PA2_PORT=19998 pa2-exporter

Any password is accepted. Stdlib only; not part of the installed package.
"""

import argparse
import math
import random
import socketserver
import threading
import time

DEFAULT_PORT = 19998
BANDS = ("High", "Mid", "Low")
CHANNELS = ("Left", "Right")
PRESETS = {66: "MainHall Rock", 12: "Acoustic Night", 3: "Club Night"}

LIMITER = r"\\Preset\{} Outputs Limiter\SV\{}"
CROSSOVER = r"\\Preset\Crossover\SV\Band_{}_{}"


def stored_settings(threshold_offset=0.0, sub_hp=40.0):
    """One preset's audited settings, path -> raw value (3-way, bands 1-3)."""
    s = {}
    for band, threshold in (("High", -20.0), ("Mid", -19.0), ("Low", -21.0)):
        s[LIMITER.format(band, "Limiter")] = 1.0
        s[LIMITER.format(band, "Threshold")] = round(threshold + threshold_offset, 1)
        s[LIMITER.format(band, "OverEasy")] = 5.0
        s[LIMITER.format(band, "MaxInputLevel")] = 0.0
    for n, hp, lp, gain in ((1, 2000.0, 20100.0, -2.0), (2, 100.0, 2000.0, -1.0),
                            (3, sub_hp, 100.0, -3.0)):
        s[CROSSOVER.format(n, "HPFrequency")] = hp
        s[CROSSOVER.format(n, "HPType")] = 7.0
        s[CROSSOVER.format(n, "LPFrequency")] = lp
        s[CROSSOVER.format(n, "LPType")] = 7.0
        s[CROSSOVER.format(n, "Gain")] = gain
        s[CROSSOVER.format(n, "Polarity")] = 0.0
    return s


STORED = {66: stored_settings(), 12: stored_settings(-3.0, 45.0),
          3: stored_settings(1.0, 35.0)}


def display(path, raw):
    """The device's display form of a setting."""
    name = path.rsplit("\\", 1)[1]
    if name == "Limiter":
        return "On" if raw else "Off"
    if name.endswith("Type"):
        return "BW 48" if raw == 7 else f"Type {int(raw)}"
    if name.endswith("Polarity"):
        return "Inverted" if raw else "Normal"
    if name.endswith("Frequency"):
        if raw >= 20000:
            return "Out"
        return f"{raw / 1000:.2f}kHz" if raw >= 1000 else f"{raw:g}Hz"
    if name == "OverEasy":
        return str(int(raw))
    return f"{raw:.1f}dB"


START = time.time()
STATE = {
    "preset": 66,
    "muted": 0.0,
    "afs_filters": 2,
    "gains": {("High", "Left"): 0.0, ("High", "Right"): -1.46,
              ("Mid", "Left"): 0.0, ("Mid", "Right"): 0.0,
              ("Low", "Left"): 0.589, ("Low", "Right"): 0.482},
    "settings": dict(STORED[66]),
    "changed": 0,
    "edit_count": 0,
    "last_recall": 1,          # the `Recall` value: last recalled number
}


def program_level(t, seed=0.0):
    """A rough music envelope in dBFS: slow swells, beats, occasional gaps."""
    slow = math.sin((t + seed) / 37.0) * 6.0
    beat = max(0.0, math.sin((t + seed) * 2.3)) ** 3 * 9.0
    gap = -25.0 if (int(t / 53) % 7) == 3 else 0.0
    return -18.0 + slow + beat + gap + random.gauss(0, 0.8)


def line(cmd, path, display, value):
    """One protocol line. Percent and raw fields are padded, as on the device."""
    return f'{cmd} "{path}\\*" "{display}" "{value}" "50%" "{value}"\r\n'


class Handler(socketserver.BaseRequestHandler):
    def handle(self):
        sock = self.request
        sock.sendall(b"HiQnet Console\r\n")
        sock.settimeout(0.05)
        self.buf = b""
        self.authed = False
        self.wildcards = set()          # modules with a module-wide `sub`
        self.preset_subs = []           # \\Preset subscriptions, as sent
        self.after_load = None          # (time, lines) once a recall loads
        self.last_tweak = time.time()
        while True:
            if not self.pump_commands(sock):
                return
            if not self.authed:
                continue
            if not self.push(sock):
                return
            time.sleep(0.08)

    def pump_commands(self, sock):
        """Read whatever the client sent; False means the peer went away."""
        try:
            chunk = sock.recv(4096)
            if not chunk:
                return False
            self.buf += chunk
        except TimeoutError:
            pass
        except OSError:
            return False

        while b"\n" in self.buf:
            raw, self.buf = self.buf.split(b"\n", 1)
            cmd = raw.decode("ascii", "replace").strip()
            try:
                self.dispatch(sock, cmd)
            except OSError:
                return False
        return True

    def dispatch(self, sock, cmd):
        if cmd.startswith("connect administrator"):
            self.authed = True                      # any password is accepted
            sock.sendall(b"connect logged in as administrator\r\n")
        elif cmd.startswith("get "):
            self.handle_get(sock, cmd.split('"')[1])
        elif cmd.startswith("sub "):
            path = cmd.split('"')[1]
            if path.startswith("\\\\Preset"):
                self.preset_subs.append(path)
            if path.endswith("\\SV\\*"):
                # Module-wide: no initial values, display-only pushes later.
                self.wildcards.add(path.split("\\")[3])
                sock.sendall(f'subr "{path}" \r\n'.encode())
                return
            path = path.removesuffix("\\*")
            sock.sendall(self.initial_value(path).encode())

    def handle_get(self, sock, path):
        if path.endswith("Instance_Name"):
            sock.sendall(f'get "{path}" "Main Hall PA"\r\n'.encode())
        elif path.endswith("Software_Version"):
            sock.sendall(f'get "{path}" "1.2.0.1"\r\n'.encode())
        elif "Name_" in path:
            n = int(path.rsplit("_", 1)[1].strip('"'))
            sock.sendall(
                f'get "{path}" "{PRESETS.get(n, f"Preset {n}")}"\r\n'.encode())

    def initial_value(self, path):
        """The `subr` reply carrying a subscription's current value."""
        values = {
            r"\\Storage\Presets\SV\CurrentPreset": (str(STATE["preset"]),
                                                    str(STATE["preset"])),
            r"\\Storage\Presets\SV\Changed": (
                "Changed" if STATE["changed"] else "Unchanged",
                str(STATE["changed"])),
            r"\\Storage\Presets\SV\StoreCount": (str(STATE["edit_count"]),
                                                     str(STATE["edit_count"])),
            r"\\Storage\Presets\SV\Store": ("1", "1"),
            r"\\Storage\Presets\SV\Recall": (str(STATE["last_recall"]),
                                             str(STATE["last_recall"])),
            r"\\Storage\Presets\SV\ReloadPreset": ("1", "1"),
            r"\\Preset\Afs\SV\AFS": ("On", "1"),
            r"\\Preset\Afs\SV\NumFilters": (str(STATE["afs_filters"]),
                                            str(STATE["afs_filters"])),
            r"\\Preset\Compressor\SV\Compressor": ("On", "1"),
            r"\\Preset\Compressor\SV\ThresholdMeter": ("Under", "0"),
            r"\\Preset\Compressor\SV\GainReductionMeter": ("0.0dB", "0.000000"),
        }
        for band in BANDS:
            values[rf"\\Preset\{band} Outputs Limiter\SV\Limiter"] = ("On", "1")
            # Latched, never pushed — see push(). The values differ per band so
            # anything reading them cannot accidentally pass by assuming zero.
            gr = {"High": -0.308162, "Mid": 0.0, "Low": 0.0}[band]
            values[rf"\\Preset\{band} Outputs Limiter\SV\GainReductionMeter"] = (
                f"{gr:.1f}dB", f"{gr:.6f}")
            for ch in CHANNELS:
                gain = STATE["gains"][(band, ch)]
                values[rf"\\Preset\OutputGains\SV\{band}{ch}OutputGain"] = (
                    f"{gain}dB", f"{gain:.6f}")
                values[rf"\\Preset\OutputGains\SV\{band}{ch}OutputMute"] = (
                    "Off", "0")
        for spath, raw in STATE["settings"].items():
            values[spath] = (display(spath, raw), f"{raw:g}")
        shown, value = values.get(path, ("0", "0"))
        return line("subr", path, shown, value)

    def push(self, sock):
        """Emit one round of meter updates, plus the odd operator action."""
        t = time.time() - START
        out = []
        if self.after_load and time.time() >= self.after_load[0]:
            out.extend(self.after_load[1])
            self.after_load = None
        if not self.preset_subs:
            # Unsubscribed by a recall: nothing from \\Preset until the
            # client subscribes again.
            try:
                sock.sendall("".join(out).encode())
            except OSError:
                return False
            return True

        for ch in CHANNELS:
            level = program_level(t, 0 if ch == "Left" else 1.7)
            out.append(line("set", rf"\\Preset\InputMeters\SV\{ch}Input",
                            f"{level:.1f}dB", f"{level:.6f}"))
            clipping = 1 if level > -3.0 else 0
            out.append(line("set", rf"\\Preset\InputMeters\SV\{ch}InputClip",
                            str(clipping), str(clipping)))

        for band in BANDS:
            trim = {"High": 1.0, "Mid": 0.0, "Low": 2.0}[band]
            peak = max(program_level(t, 0), program_level(t, 1.7)) + trim
            reduction = min(0.0, -(peak + 6.0)) if peak > -6.0 else 0.0
            # GainReductionMeter is deliberately NOT pushed. On real hardware it
            # is latched: it answers `sub` once and then never updates, not on
            # push and not on `get` either (112 polls over 45 s of live music
            # returned a byte-identical value). Animating it here taught us a
            # model the device does not honour.
            state = 2.0 if reduction < -3 else (1.0 if reduction < -0.2 else 0.0)
            out.append(line(
                "set", rf"\\Preset\{band} Outputs Limiter\SV\ThresholdMeter",
                ("Over" if state == 2 else "Knee" if state else "Under"),
                f"{state:.6f}"))
            for ch in CHANNELS:
                level = program_level(t, 0 if ch == "Left" else 1.7) + trim
                level += reduction
                if STATE["muted"]:
                    level = -120.0          # post-mute, exactly like the device
                out.append(line("set",
                                rf"\\Preset\OutputMeters\SV\{band}{ch}Output",
                                f"{level:.1f}dB", f"{level:.6f}"))

        comp = min(0.0, -(program_level(t, 0) + 10.0))
        state = 2.0 if comp < -3 else (1.0 if comp < -0.2 else 0.0)
        out.append(line("set", r"\\Preset\Compressor\SV\ThresholdMeter",
                        ("Over" if state == 2 else "Knee" if state else "Under"),
                        f"{state:.6f}"))

        if time.time() - self.last_tweak > self.server.tweak_interval:
            self.last_tweak = time.time()
            out.extend(self.operator_action())

        try:
            sock.sendall("".join(out).encode())
        except OSError:
            return False
        return True

    def operator_action(self):
        """Somebody touching the device, so audit panels have something to show."""
        out = []
        action = random.choice(["mute", "gain", "preset", "afs",
                                "limiter", "crossover", "geq"])
        if action == "mute":
            STATE["muted"] = 0.0 if STATE["muted"] else 1.0
            for band in BANDS:
                for ch in CHANNELS:
                    out.append(line(
                        "set", rf"\\Preset\OutputGains\SV\{band}{ch}OutputMute",
                        "On" if STATE["muted"] else "Off",
                        f"{STATE['muted']:.6f}"))
        elif action == "gain":
            key = random.choice(list(STATE["gains"]))
            STATE["gains"][key] = round(random.uniform(-3, 1), 3)
            band, ch = key
            out.append(line(
                "set", rf"\\Preset\OutputGains\SV\{band}{ch}OutputGain",
                f"{STATE['gains'][key]}dB", f"{STATE['gains'][key]:.6f}"))
        elif action == "preset":
            out.extend(self.recall(random.choice(list(PRESETS))))
        elif action == "limiter":
            band = random.choice(BANDS)
            if random.random() < 0.7:
                path = LIMITER.format(band, "Threshold")
                raw = round(STATE["settings"][path] + random.choice((-1, 1))
                            * random.choice((0.3, 0.6, 0.9)), 1)
            else:
                path = LIMITER.format(band, "OverEasy")
                raw = float(random.randint(3, 8))
            out.extend(self.edit(path, raw))
        elif action == "crossover":
            n = random.randint(1, 3)
            if random.random() < 0.5:
                path = CROSSOVER.format(n, "Gain")
                raw = round(STATE["settings"][path]
                            + random.choice((-1.0, -0.5, 0.5)), 1)
            else:
                path = CROSSOVER.format(n, "HPFrequency")
                raw = round(STATE["settings"][path] * random.choice((0.95, 1.05)), 1)
            out.extend(self.edit(path, raw))
        elif action == "geq":
            # Not an audited setting: only a module-wide subscription sees it.
            if "StereoGEQ" in self.wildcards:
                gain = random.choice((-3.0, -1.5, 0.0, 1.5))
                band = random.randint(1, 31)
                out.append(f'set "\\\\Preset\\StereoGEQ\\SV\\Band_{band}_Gain" '
                           f'"{gain:.1f}dB"\r\n')
                out.extend(self.mark_edited())
        else:
            STATE["afs_filters"] = random.randint(0, 6)
            out.append(line("set", r"\\Preset\Afs\SV\NumFilters",
                            str(STATE["afs_filters"]),
                            str(STATE["afs_filters"])))
        return out

    def mark_edited(self):
        """An edit: `Changed` latches, `StoreCount` counts every one."""
        out = []
        if not STATE["changed"]:
            STATE["changed"] = 1
            out.append(line("set", r"\\Storage\Presets\SV\Changed",
                            "Changed", "1"))
        STATE["edit_count"] += 1
        out.append(line("set", r"\\Storage\Presets\SV\StoreCount",
                        str(STATE["edit_count"]), str(STATE["edit_count"])))
        return out

    def edit(self, path, raw):
        """Somebody turning a knob on an audited setting."""
        STATE["settings"][path] = raw
        return [line("set", path, display(path, raw), f"{raw:g}"),
                *self.mark_edited()]

    def recall(self, preset):
        """A recall, in the device's order. No values: they come as `subr`
        once the client subscribes again."""
        out = []
        if preset != STATE["last_recall"]:
            STATE["last_recall"] = preset
            out.append(line("set", r"\\Storage\Presets\SV\Recall",
                            str(preset), str(preset)))
        if STATE["changed"]:
            STATE["changed"] = 0
            out.append(line("set", r"\\Storage\Presets\SV\Changed",
                            "Unchanged", "0"))
        out.extend(f'unsub "{p}"\r\n' for p in self.preset_subs)
        self.preset_subs = []
        self.wildcards = set()
        after = []
        if preset != STATE["preset"]:
            after.append(line("set", r"\\Storage\Presets\SV\CurrentPreset",
                              str(preset), str(preset)))
        STATE["preset"] = preset
        STATE["settings"] = dict(STORED[preset])
        STATE["edit_count"] += 1
        after.append(line("set", r"\\Storage\Presets\SV\StoreCount",
                          str(STATE["edit_count"]), str(STATE["edit_count"])))
        self.after_load = (time.time() + 4.0, after)
        return out


class MockPA2(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True
    tweak_interval = 45.0


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--host", default="0.0.0.0", help="bind address")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT,
                    help=f"listen port (default {DEFAULT_PORT})")
    ap.add_argument("--tweak-interval", type=float, default=45.0,
                    help="seconds between simulated operator actions")
    args = ap.parse_args()

    MockPA2.tweak_interval = args.tweak_interval
    server = MockPA2((args.host, args.port), Handler)
    print(f"mock PA2 listening on {args.host}:{args.port}", flush=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
