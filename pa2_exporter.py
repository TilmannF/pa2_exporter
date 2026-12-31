#!/usr/bin/env python3
"""Prometheus exporter for the dbx DriveRack PA2 loudspeaker management system.

Connects to the PA2's line-based TCP control protocol (port 19272), subscribes
to meters and settings, and exposes them as Prometheus metrics.

Fluid metrics (levels, gain reduction) carry a `stat` label with min/avg/max
computed over a trailing rolling window (default 15 s, sized to the scrape
interval), so short peaks between scrapes are never lost. Averages are computed
in the dB domain. State metrics (mutes, preset, enabled flags) are plain
gauges; transient events (clips, settings changes) are counters.

Read-only: never sends `set` commands.

Configuration (env var / flag):
  PA2_HOST / --host                PA2 address (required)
  PA2_PORT / --port                PA2 TCP port (default 19272)
  PA2_PASSWORD / --password        administrator password (default "administrator")
  PA2_PASSWORD_FILE                read the password from a file (Docker/K8s secrets)
  PA2_EXPORTER_PORT / --listen-port  metrics listen port (default 10049)
  PA2_WINDOW_SECONDS / --window    rolling stats window (default 15)
  PA2_LOG_LEVEL / --log-level      debug, info, warning or error (default info)
  PA2_SETTLE_SECONDS / --settle    quiet time before edits are resolved and a
                                   stored-preset reference is taken (default 2)
  PA2_WATCH_ALL_MODULES / --watch-all-modules
                                   also count edits in every other static module
                                   (default off)
"""

import argparse
import logging
import os
import re
import signal
import socket
import socketserver
import threading
import time
from collections import defaultdict, deque
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

from prometheus_client import make_wsgi_app
from prometheus_client.core import (
    REGISTRY,
    CounterMetricFamily,
    GaugeMetricFamily,
)

# The single source of truth for the version, deliberately here rather than in
# pyproject.toml, which reads it back from this attribute. importlib.metadata
# answers "what is installed", not "what is running": with a checkout on
# sys.path ahead of an older install — or merely a stale *.egg-info left in the
# repo root, which wins because '' leads sys.path — it cheerfully reports a
# version that is not this file. The bug report template asks contributors for
# `pa2-exporter --version`, and the people running from a checkout are exactly
# the ones filing hardware reports, so it has to be the truth.
__version__ = "0.5.0"

DEFAULT_PORT = 19272
DEFAULT_PASSWORD = "administrator"
DEFAULT_EXPORTER_PORT = 10049
DEFAULT_WINDOW = 15.0

BANDS = ("High", "Mid", "Low")
CHANNELS = ("Left", "Right")

# Fluid metrics: path -> (kind, label values). Windowed min/avg/max.
FLUID = {}
# State gauges: path -> (kind, label values, settings-change module or None).
STATE = {}

for _ch in CHANNELS:
    FLUID[rf"\\Preset\InputMeters\SV\{_ch}Input"] = ("input_level", (_ch.lower(),))
for _b in BANDS:
    for _ch in CHANNELS:
        FLUID[rf"\\Preset\OutputMeters\SV\{_b}{_ch}Output"] = (
            "output_level", (_b.lower(), _ch.lower()))
        STATE[rf"\\Preset\OutputGains\SV\{_b}{_ch}OutputGain"] = (
            "output_gain", (_b.lower(), _ch.lower()), "OutputGains")
        STATE[rf"\\Preset\OutputGains\SV\{_b}{_ch}OutputMute"] = (
            "output_muted", (_b.lower(), _ch.lower()), "OutputGains")
    FLUID[rf"\\Preset\{_b} Outputs Limiter\SV\GainReductionMeter"] = (
        "limiter_gr", (_b.lower(),))
    # Windowed, not a plain gauge: the device pushes this ~3.5 times a second
    # and a 15 s scrape would keep one arbitrary sample out of fifty, so a
    # limiter flickering between under and knee reported a coin flip.
    FLUID[rf"\\Preset\{_b} Outputs Limiter\SV\ThresholdMeter"] = (
        "limiter_state", (_b.lower(),))

FLUID[r"\\Preset\Compressor\SV\GainReductionMeter"] = ("compressor_gr", ())
FLUID[r"\\Preset\Compressor\SV\ThresholdMeter"] = ("compressor_state", ())
STATE[r"\\Preset\Compressor\SV\Compressor"] = ("compressor_enabled", (), "Compressor")
STATE[r"\\Preset\Afs\SV\AFS"] = ("afs_enabled", (), "Afs")
STATE[r"\\Preset\Afs\SV\NumFilters"] = ("afs_filters", (), None)
STATE[r"\\Storage\Presets\SV\Changed"] = ("preset_modified", (), "Presets")

DEFAULT_SETTLE = 2.0
# A recall makes the device drop every \\Preset subscription (it sends an
# `unsub` for each) and spend about four seconds loading. \\Storage ones
# survive. Subscribe again once the load is over.
RELOAD_WAIT = 6.0
# On the device the `unsub` burst follows the `Changed` clear of a recall
# after 0.3 s. Within this window a clear is taken for the recall's own; a
# store and a recall by hand cannot both happen that fast.
RECALL_CLEAR_WINDOW = 1.0

CHANGED_PATH = r"\\Storage\Presets\SV\Changed"

# Audited settings: path -> (kind, labels, module, parameter, counter module).
# The values that decide how loud and how low a system can go. Each is
# exported live, compared against the stored preset (see State.tick), and
# every edit is logged. Limiter bands keep the device's names, like the other
# limiter metrics; crossover bands are numbered, because which band feeds
# which box is the user's wiring, not the device's.
SETTINGS = {}
for _b in BANDS:
    _mod = f"{_b} Outputs Limiter"
    for _param, _kind in (("Limiter", "limiter_enabled"),
                          ("Threshold", "limiter_threshold"),
                          ("OverEasy", "limiter_overeasy"),
                          ("MaxInputLevel", "limiter_max_input_level")):
        SETTINGS[rf"\\Preset\{_mod}\SV\{_param}"] = (
            _kind, (_b.lower(),), _mod, _param, "Limiter")
for _n in (1, 2, 3):
    for _param, _kind in (("HPFrequency", "crossover_hp_frequency"),
                          ("HPType", "crossover_hp_type"),
                          ("LPFrequency", "crossover_lp_frequency"),
                          ("LPType", "crossover_lp_type"),
                          ("Gain", "crossover_gain"),
                          ("Polarity", "crossover_polarity_inverted")):
        SETTINGS[rf"\\Preset\Crossover\SV\Band_{_n}_{_param}"] = (
            _kind, (str(_n),), "Crossover", f"Band_{_n}_{_param}", "Crossover")

CLIPS = {rf"\\Preset\InputMeters\SV\{_ch}InputClip": _ch.lower() for _ch in CHANNELS}
PRESET_PATH = r"\\Storage\Presets\SV\CurrentPreset"
# The device's own change counter: 0 after power-on, +1 per edit gesture and
# +1 per recall. Unlike `Changed` it keeps counting after the first edit; with
# the recalls taken out it counts edits in every module, audited or not.
EDIT_COUNT_PATH = r"\\Storage\Presets\SV\StoreCount"
# Preset commands, logged when somebody issues one.
PRESET_COMMANDS = {r"\\Storage\Presets\SV\Store": "Store",
                   r"\\Storage\Presets\SV\Recall": "Recall",
                   r"\\Storage\Presets\SV\ReloadPreset": "ReloadPreset"}

SUB_PATHS = (list(FLUID) + list(STATE) + list(SETTINGS) + list(CLIPS)
             + [PRESET_PATH, EDIT_COUNT_PATH] + list(PRESET_COMMANDS))

# Opt-in (--watch-all-modules): module-wide subscriptions that catch an edit
# to any parameter, not just the audited ones. The device answers these with
# an empty `subr` and pushes changes in display form only, so they feed the
# change counter and the log, never a gauge. Left out: the meter modules (they
# push constantly), RoomEQ (kilobyte-long curve arrays), Afs (its filters move
# by themselves) and the modules already covered parameter by parameter.
WATCH_MODULES = ("StereoMixer", "StereoGEQ", "SubharmonicSynth", "Compressor",
                 "Back Line Delay", "SignalGenerator",
                 "High Outputs PEQ", "Mid Outputs PEQ", "Low Outputs PEQ",
                 "High Outputs Delay", "Mid Outputs Delay", "Low Outputs Delay")

INFO_GETS = [r"\\Node\AT\Instance_Name", r"\\Node\AT\Software_Version"]

QUOTED = re.compile(r'"([^"]*)"')

# `connect administrator "<password>"` is the one line we send that carries a
# secret, and debug logs are pasted into bug reports.
CONNECT_PASSWORD = re.compile(r'^(connect\s+\S+\s+")[^"]*(")')


def redact(line):
    """Mask the password in a connect line; every other line is safe as-is."""
    return CONNECT_PASSWORD.sub(r"\1********\2", line)


def quote(value):
    """Quote a log field value if it contains spaces (module names do)."""
    return f'"{value}"' if " " in value else value


def values_equal(a, b):
    """Device floats come back as 40.000002 for 40.0; compare with tolerance."""
    return abs(a - b) <= 1e-3


log = logging.getLogger("pa2_exporter")


def configure_logging(level):
    """Timestamp first, as before, now with a level in front of the message."""
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter(
        fmt="%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S"))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level.upper())


class State:
    """Shared metric state; every access goes through `lock`."""

    def __init__(self, window, settle=DEFAULT_SETTLE):
        self.lock = threading.Lock()
        self.window = window
        self.settle = settle
        self.connected = False
        self.reconnects = 0
        self.last_push = None
        self.windows = defaultdict(deque)   # (kind, labels) -> deque[(ts, val)]
        self.fluid_last = {}                # (kind, labels) -> last pushed val
        self.gauges = {}                    # (kind, labels) -> val
        self.clip_total = {ch.lower(): 0 for ch in CHANNELS}
        self.clip_last = {}
        self.settings_changes = defaultdict(int, {
            m: 0 for m in ("OutputGains", "Limiter", "Crossover", "Compressor",
                           "Afs", "Presets")})
        self.preset_changes = 0
        self.preset_number = None
        self.preset_name = None
        self.instance_name = None
        self.firmware = None
        # Audited settings, current session: path -> (raw value, display).
        self.settings = {}
        # Last display value of watched (module-wide) parameters.
        self.watched = {}
        self.edit_count = None
        self.changed = None                 # device `Changed` flag, as bool
        # The stored preset, as last seen: preset number -> {path: (raw,
        # display)}. Survives reconnects — it describes the device's storage,
        # not the session — but not a restart: there is no on-disk state.
        self.references = {}
        # References a store may have made obsolete, kept only to name what
        # changed once the new one is captured. Never compared against.
        self.superseded = {}
        self.superseded_at = None           # when `Changed` last cleared
        self.last_store = None              # when a Store command was pushed
        self.capture_armed = None           # time a reference capture was armed
        self.reloading = False              # subscriptions dropped by a recall
        self.recall_counted = False         # its StoreCount step seen
        self.device_edits = 0               # StoreCount steps, recalls taken out
        # Edits waiting for a slider to come to rest: path -> dict, so that
        # one gesture is one log line rather than twenty.
        self.pending = {}
        self.last_setting_push = None

    def note_setting_push(self, now):
        self.last_setting_push = now

    def arm_capture(self, now):
        self.capture_armed = now
        self.last_setting_push = now

    def quiet(self, now):
        return (self.last_setting_push is None
                or now - self.last_setting_push >= self.settle)

    def tick(self, now, force=False):
        """Resolve pending edits and reference captures once the burst settles.

        Caller holds the lock. Called on every push and every scrape; cheap
        when there is nothing to do.
        """
        if not (self.pending or self.capture_armed is not None):
            return
        if not force and not self.quiet(now):
            return
        self.flush_pending()
        if self.capture_armed is not None and not force:
            self.capture_reference()

    def flush_pending(self):
        if not self.pending:
            return
        for path, p in sorted(self.pending.items()):
            if p["steps"] == 1 and self.unchanged(p):
                # Re-sent, not changed: nothing was edited.
                log.debug("setting re-sent unchanged: %s", path)
                continue
            self.settings_changes[p["counter"]] += 1
            # The stored value as last known when the edit was made, even
            # if a store has since set that reference aside.
            known = (self.references.get(self.preset_number)
                     or self.superseded.get(self.preset_number) or {})
            ref = known.get(path)
            old, new = p["old"], p["new"]
            if old == new and p["new_raw"] is not None:
                # The display rounds (2000 Hz and 2001 Hz both read
                # 2.00kHz); show what actually moved.
                old = f"{old}({p['old_raw']:g})"
                new = f"{new}({p['new_raw']:g})"
            log.info(
                "setting changed: preset=%s module=%s parameter=%s "
                "old=%s new=%s%s%s",
                self.preset_number, quote(p["module"]), p["parameter"],
                old, new,
                f" reference={ref[1]}" if ref else "",
                f" steps={p['steps']}" if p["steps"] > 1 else "")
        self.pending.clear()

    def capture_reference(self):
        """Remember the audited settings as the stored state of this preset.

        Only valid while the device says nothing was edited since the last
        recall or store (`Changed` = Unchanged): then live equals stored.
        """
        armed, self.capture_armed = self.capture_armed, None
        # Not while disconnected: what we hold may be a recall cut off half
        # way, with values still left over from the previous preset.
        if (not self.connected or self.reloading or self.changed is not False
                or self.preset_number is None):
            log.debug("reference capture armed at %s abandoned", armed)
            return
        captured = {p: v for p, v in self.settings.items() if p in SETTINGS}
        if not captured:
            return
        old = (self.references.get(self.preset_number)
               or self.superseded.pop(self.preset_number, None))
        if old is not None:
            for path in sorted(set(old) & set(captured)):
                if not values_equal(old[path][0], captured[path][0]):
                    _, _, module, param, _ = SETTINGS[path]
                    log.warning(
                        "stored preset differs from its last reference: "
                        "preset=%s module=%s parameter=%s old=%s new=%s",
                        self.preset_number, quote(module), param,
                        old[path][1], captured[path][1])
        self.references[self.preset_number] = captured
        log.info("reference captured: preset=%s settings=%d",
                 self.preset_number, len(captured))

    def add_pending(self, now, path, module, parameter, counter, old, new,
                    old_raw=None, new_raw=None):
        """Queue a pushed value as a possible edit.

        old/new are display strings, for the log. Audited settings also pass
        the raw numbers, because the display rounds: a change it hides is
        still an edit, not a re-send.
        """
        p = self.pending.get(path)
        if p is None:
            self.pending[path] = {"first": now, "module": module,
                                  "parameter": parameter, "counter": counter,
                                  "old": old if old is not None else "?",
                                  "new": new, "steps": 1,
                                  "old_raw": old_raw, "new_raw": new_raw}
        else:
            p["new"], p["new_raw"] = new, new_raw
            p["steps"] += 1
        self.note_setting_push(now)

    @staticmethod
    def unchanged(p):
        if p["old_raw"] is not None and p["new_raw"] is not None:
            return values_equal(p["old_raw"], p["new_raw"])
        return p["old"] == p["new"]

    def forget_device_state(self):
        """Drop everything the previous session told us. Caller holds the lock.

        The device answers every `sub` with a `subr` carrying the current
        value, so a fresh session repopulates this within milliseconds. What
        does not come back is what the device no longer serves — the limiter
        block of a crossover band the current preset does not use, say, which
        would otherwise sit in the metrics forever reading whatever it said
        under some preset recalled hours ago.

        Counters are deliberately untouched: they are cumulative and describe
        the exporter's own history, not the device's current state. So are
        the stored-preset references, which describe the device's storage.
        Edits still waiting to settle are resolved now, as of what was seen.
        """
        self.tick(time.time(), force=True)
        self.capture_armed = None
        self.reloading = False
        self.windows.clear()
        self.fluid_last.clear()
        self.gauges.clear()
        self.settings.clear()
        self.watched.clear()
        self.edit_count = None
        self.changed = None


class PA2Reader(threading.Thread):
    """Owns the PA2 TCP session; reconnects forever with backoff."""

    daemon = True

    def __init__(self, state, host, port, password, watch_all_modules=False):
        super().__init__(name="pa2-reader")
        self.state = state
        self.host = host
        self.port = port
        self.password = password
        self.watch_all_modules = watch_all_modules

    def run(self):
        backoff = 5
        while True:
            try:
                self.session()
            except Exception as exc:  # noqa: BLE001 - reader must outlive any
                # session failure: socket errors, protocol surprises, a device
                # rebooting mid-push. Dying here would leave a live exporter
                # permanently reporting pa2_up 0.
                log.warning("session error: %r, reconnecting in %ss", exc, backoff)
            with self.state.lock:
                if self.state.connected:
                    self.state.reconnects += 1
                self.state.connected = False
                self.state.capture_armed = None
            time.sleep(backoff)
            backoff = min(backoff * 2, 60)

    def session(self):
        sock = socket.create_connection((self.host, self.port), timeout=10)
        try:
            self.sock = sock
            self.buf = b""
            greeting = self.read_line(10.0)
            if greeting is None or "HiQnet" not in greeting:
                raise ConnectionError(f"unexpected greeting: {greeting!r}")
            self.send_line(f'connect administrator "{self.password}"')
            reply = self.read_line(10.0)
            if reply is None or "logged in" not in reply:
                raise ConnectionError(f"login failed: {reply!r}")
            for path in INFO_GETS:
                self.send_line(f'get "{path}"')
            self.subscribe(SUB_PATHS)
            with self.state.lock:
                self.state.forget_device_state()
                self.state.connected = True
            log.info("connected to %s:%s", self.host, self.port)
            resubscribe_at = None
            while True:
                now = time.monotonic()
                if resubscribe_at is not None and now >= resubscribe_at:
                    resubscribe_at = None
                    self.resubscribe()
                    continue
                # Meters push constantly; a long silence means a dead session.
                timeout = (60.0 if resubscribe_at is None
                           else max(0.05, resubscribe_at - now))
                line = self.read_line(timeout)
                if line is None:
                    if resubscribe_at is not None:
                        continue
                    raise ConnectionError("no data for 60s")
                self.handle_line(line)
                if resubscribe_at is None and self.state.reloading:
                    resubscribe_at = time.monotonic() + RELOAD_WAIT
                    log.debug("subscriptions dropped, subscribing again "
                              "in %ss", RELOAD_WAIT)
        finally:
            sock.close()

    def subscribe(self, paths):
        for path in paths:
            self.send_line(f'sub "{path}\\*"')
        if self.watch_all_modules:
            for module in WATCH_MODULES:
                self.send_line(f'sub "\\\\Preset\\{module}\\SV\\*"')

    def resubscribe(self):
        """After a recall: the \\Preset subscriptions again, all of them.

        Including the ones that failed before: a band the old preset lacked
        may exist now. The `subr` replies are the loaded preset, not edits,
        and once they have settled they are its reference.
        """
        self.subscribe([p for p in SUB_PATHS if p.startswith("\\\\Preset")])
        with self.state.lock:
            self.state.reloading = False
            if self.state.changed is False:
                self.state.arm_capture(time.time())
        log.info("subscribed again after the preset load")

    def send_line(self, line):
        log.debug("> %s", redact(line))
        self.sock.sendall(line.encode("ascii") + b"\r\n")

    def read_line(self, timeout):
        self.sock.settimeout(timeout)
        while b"\n" not in self.buf:
            try:
                chunk = self.sock.recv(4096)
            except TimeoutError:
                return None
            if not chunk:
                raise ConnectionError("connection closed")
            self.buf += chunk
        raw, self.buf = self.buf.split(b"\n", 1)
        return raw.decode("ascii", errors="replace").rstrip("\r")

    def handle_line(self, line):
        # Every line the device sends passes through here, so this is the one
        # place that makes `--log-level debug` a real protocol trace — which is
        # what a hardware report from an unfamiliar model needs. Verbose by
        # design: the meters push at ~13 Hz.
        log.debug("< %s", line)
        cmd, _, rest = line.partition(" ")
        fields = QUOTED.findall(rest)
        if cmd == "get" and len(fields) >= 2:
            self.handle_get(fields[0], fields[1])
        elif cmd in ("subr", "set") and len(fields) >= 3:
            self.handle_push(cmd, fields)
        elif cmd == "unsub":
            self.handle_unsub(time.time())
        elif cmd == "error" and fields:
            self.handle_error(fields[0])
        elif cmd == "set" and len(fields) == 2:
            # Display-only form: a push for a module-wide subscription.
            self.handle_watched(fields[0], fields[1])

    def handle_unsub(self, now):
        """A recall: the device dropped our \\Preset subscriptions to load.

        One `unsub` per subscription, all within milliseconds; only a recall
        does this, which makes it the one reliable sign of one (`Recall` is
        pushed only if the number differs from the last recall). What we hold
        is the old preset until the session loop subscribes again.
        """
        st = self.state
        with st.lock:
            if st.reloading:
                return
            st.reloading = True
            st.recall_counted = False
            st.capture_armed = None
            # Pending edits were made before the recall: real ones, resolve.
            st.flush_pending()
            # Watched values describe the old preset, and the module-wide
            # subscriptions bring no new ones: unknown until the next push.
            st.watched.clear()
            stored = (st.last_store is not None and st.superseded_at
                      is not None and st.superseded_at - st.last_store
                      <= st.settle)
            if (st.superseded_at is not None and not stored
                    and now - st.superseded_at <= RECALL_CLEAR_WINDOW
                    and st.preset_number in st.superseded):
                # `Changed` cleared just before: that was this recall, not a
                # store. The stored preset is as it was.
                st.references[st.preset_number] = st.superseded.pop(
                    st.preset_number)
            log.info("preset recall: loading, was preset=%s", st.preset_number)

    def handle_error(self, path):
        """The device refused a subscription: no such object in this preset.

        After a recall to a preset without, say, a Mid band, its values from
        the previous preset must not linger: not as settings or a reference,
        and not as meters or states either, whose last value would otherwise
        be exported for ever (and could keep a limiter alert firing).
        """
        path = path.removesuffix("\\*")
        st = self.state
        with st.lock:
            if st.settings.pop(path, None) is not None:
                log.info("setting not in this preset: %s", path)
            if path in FLUID:
                st.windows.pop(FLUID[path], None)
                st.fluid_last.pop(FLUID[path], None)
            if path in STATE:
                kind, labels, _ = STATE[path]
                st.gauges.pop((kind, labels), None)

    def handle_watched(self, path, display):
        parts = path.split("\\")
        if len(parts) < 6 or "Meter" in parts[-1]:
            return
        if path in SETTINGS or path in STATE or path in FLUID:
            return                  # covered by its own subscription
        module, parameter = parts[3], parts[-1]
        now = time.time()
        st = self.state
        with st.lock:
            old = st.watched.get(path)
            st.watched[path] = display
            st.add_pending(now, path, module, parameter, module, old, display)

    def handle_get(self, path, value):
        with self.state.lock:
            if path.endswith(r"\Instance_Name"):
                self.state.instance_name = value
            elif path.endswith(r"\Software_Version"):
                self.state.firmware = value
            else:
                m = re.search(r"\\Name_(\d+)$", path)
                if m and int(m.group(1)) == self.state.preset_number:
                    self.state.preset_name = value

    def handle_push(self, cmd, fields):
        path = fields[0]
        path = path.removesuffix(r"\*")
        try:
            val = float(fields[2])
        except ValueError:
            return
        now = time.time()
        fetch_name = None
        st = self.state
        with st.lock:
            st.last_push = now
            if path in FLUID:
                dq = st.windows[FLUID[path]]
                dq.append((now, val))
                st.fluid_last[FLUID[path]] = val
                horizon = now - st.window - 1
                while dq and dq[0][0] < horizon:
                    dq.popleft()
            elif path in CLIPS:
                ch = CLIPS[path]
                if val >= 1 and st.clip_last.get(ch, 0) < 1:
                    st.clip_total[ch] += 1
                st.clip_last[ch] = val
            elif path in SETTINGS:
                self.apply_setting(st, now, cmd, path, fields[1], val)
            elif path == PRESET_PATH:
                number = int(val)
                st.note_setting_push(now)
                if cmd == "set":
                    # Pushed once the load is over, and only if the number
                    # changed; the recall itself announced itself earlier.
                    log.info("preset recall: preset=%s previous=%s",
                             number, st.preset_number)
                if number != st.preset_number:
                    if cmd == "set":
                        st.preset_changes += 1
                        st.settings_changes["Presets"] += 1
                    st.preset_number = number
                    st.preset_name = None
                    fetch_name = number
                # A recall from a clean state to a clean state never moves
                # `Changed`, so the preset change itself has to arm a capture.
                st.arm_capture(now)
            elif path == EDIT_COUNT_PATH:
                previous, st.edit_count = st.edit_count, val
                if cmd == "set" and previous is not None and val > previous:
                    steps = int(round(val - previous))
                    if st.reloading and not st.recall_counted:
                        steps -= 1          # the recall's own step
                        st.recall_counted = True
                    if steps > 0:
                        st.device_edits += steps
                        log.info("edit counted by the device: preset=%s "
                                 "count=%d", st.preset_number, int(val))
            elif path in PRESET_COMMANDS:
                if cmd == "set":
                    name = PRESET_COMMANDS[path]
                    if name == "Store":
                        st.last_store = now
                    st.note_setting_push(now)
                    log.info("preset command: %s=%s", name, fields[1])
            elif path in STATE:
                if path == CHANGED_PATH:
                    self.apply_changed_flag(st, now, cmd, val)
                kind, labels, module = STATE[path]
                st.gauges[(kind, labels)] = val
                if cmd == "set":
                    st.note_setting_push(now)
                    if module:
                        st.settings_changes[module] += 1
            st.tick(now)
        if fetch_name is not None:
            self.send_line(f'get "\\\\Storage\\Presets\\SV\\Name_{fetch_name}"')

    @staticmethod
    def apply_setting(st, now, cmd, path, display, val):
        """An audited setting: update it, and queue a `set` as a possible edit.

        The reference is deliberately not touched here. On the device the
        edited value arrives a few milliseconds *before* `Changed` flips, so
        refreshing the reference from pushes while the flag still reads
        Unchanged would swallow exactly the edit we are watching for.
        """
        old = st.settings.get(path)
        st.settings[path] = (val, display)
        if cmd == "set":
            _, _, module, parameter, counter = SETTINGS[path]
            st.add_pending(now, path, module, parameter, counter,
                           old[1] if old else None, display,
                           old[0] if old else None, val)
        else:
            st.note_setting_push(now)

    @staticmethod
    def apply_changed_flag(st, now, cmd, val):
        """Track `Changed`; a clean state is when the stored preset is readable.

        Unchanged means nothing was edited since the last recall or store, so
        the live values *are* the stored preset — the only moment the device
        lets us read it without a recall of our own. Changed latches on the
        first edit and says nothing about later ones; the edit counter and the
        per-setting subscriptions cover those.
        """
        changed = val >= 0.5
        previous, st.changed = st.changed, changed
        if changed:
            st.capture_armed = None          # an edit beat the capture
        elif cmd == "subr" or previous is not False:
            if cmd == "set" and st.preset_number in st.references:
                # A store or a recall. A store may have rewritten the preset,
                # so the reference is no longer trustworthy: until the new
                # capture succeeds the stored values are unknown, and should
                # an edit beat it they stay unknown rather than quietly
                # reading as the pre-store ones. A recall leaves the stored
                # preset alone; its `unsub` burst follows within a second and
                # puts the reference back.
                st.superseded[st.preset_number] = st.references.pop(
                    st.preset_number)
                st.superseded_at = now
            st.arm_capture(now)


FLUID_FAMILIES = {
    "input_level": ("pa2_input_level_db", "Input level (dBFS)", ["channel"]),
    "output_level": ("pa2_output_level_db",
                     "Output level (dBFS, post-mute)", ["band", "channel"]),
    "limiter_gr": ("pa2_limiter_gain_reduction_db",
                   "Output limiter gain reduction (dB)", ["band"]),
    "compressor_gr": ("pa2_compressor_gain_reduction_db",
                      "Compressor gain reduction (dB)", []),
    "limiter_state": ("pa2_limiter_state",
                      "Limiter threshold state (0=under 1=knee 2=over)",
                      ["band"]),
    "compressor_state": ("pa2_compressor_state",
                         "Compressor threshold state (0=under 1=knee 2=over)",
                         []),
}

STATE_FAMILIES = {
    "output_gain": ("pa2_output_gain_db", "Output gain setting (dB)",
                    ["band", "channel"]),
    "output_muted": ("pa2_output_muted", "Output mute (1=muted)",
                     ["band", "channel"]),
    "compressor_enabled": ("pa2_compressor_enabled", "Compressor enabled (1=on)", []),
    "afs_enabled": ("pa2_afs_enabled", "AFS feedback suppression enabled (1=on)", []),
    "afs_filters": ("pa2_afs_filters_active", "AFS filters currently set", []),
    "preset_modified": ("pa2_preset_modified",
                        "Preset has unsaved changes (1=modified)", []),
}

# Audited settings: kind -> (live metric, reference metric, help, labels).
# The reference metric carries the value stored in the loaded preset.
SETTING_FAMILIES = {
    "limiter_enabled": (
        "pa2_limiter_enabled", "pa2_limiter_enabled_reference",
        "Limiter enabled (1=on)", ["band"]),
    "limiter_threshold": (
        "pa2_limiter_threshold_db", "pa2_limiter_threshold_reference_db",
        "Limiter threshold (dB)", ["band"]),
    "limiter_overeasy": (
        "pa2_limiter_overeasy", "pa2_limiter_overeasy_reference",
        "Limiter OverEasy soft knee (0=hard knee, 10=softest)", ["band"]),
    "limiter_max_input_level": (
        "pa2_limiter_max_input_level_db",
        "pa2_limiter_max_input_level_reference_db",
        "Limiter maximum input level (dB)", ["band"]),
    "crossover_hp_frequency": (
        "pa2_crossover_hp_frequency_hz",
        "pa2_crossover_hp_frequency_reference_hz",
        "Crossover band high-pass frequency (Hz)", ["band"]),
    "crossover_hp_type": (
        "pa2_crossover_hp_type", "pa2_crossover_hp_type_reference",
        "Crossover band high-pass filter type (device code, 7=BW 48)",
        ["band"]),
    "crossover_lp_frequency": (
        "pa2_crossover_lp_frequency_hz",
        "pa2_crossover_lp_frequency_reference_hz",
        "Crossover band low-pass frequency (Hz; 20100 = Out)", ["band"]),
    "crossover_lp_type": (
        "pa2_crossover_lp_type", "pa2_crossover_lp_type_reference",
        "Crossover band low-pass filter type (device code, 7=BW 48)",
        ["band"]),
    "crossover_gain": (
        "pa2_crossover_gain_db", "pa2_crossover_gain_reference_db",
        "Crossover band gain (dB)", ["band"]),
    "crossover_polarity_inverted": (
        "pa2_crossover_polarity_inverted",
        "pa2_crossover_polarity_inverted_reference",
        "Crossover band polarity (1=inverted)", ["band"]),
}


class PA2Collector:
    def __init__(self, state):
        self.state = state

    def collect(self):
        st = self.state
        now = time.time()
        with st.lock:
            st.tick(now)
            connected = st.connected
            settings = dict(st.settings)
            reference = st.references.get(st.preset_number)
            device_edits = st.device_edits
            reconnects = st.reconnects
            last_push = st.last_push
            # Quiet meters (e.g. gain reduction parked at 0) stop pushing;
            # fall back to the last pushed value so series never vanish.
            windows = {k: ([v for t, v in dq if t >= now - st.window]
                           or [st.fluid_last[k]])
                       for k, dq in st.windows.items()}
            gauges = dict(st.gauges)
            clip_total = dict(st.clip_total)
            settings_changes = dict(st.settings_changes)
            preset_changes = st.preset_changes
            preset_number = st.preset_number
            preset_name = st.preset_name
            instance_name = st.instance_name
            firmware = st.firmware

        # Ungated on purpose: unlike everything below, this describes the
        # exporter, not the device, so it must still be there when the rack is
        # dark — that is exactly when somebody is asking which version is
        # running.
        fam = GaugeMetricFamily(
            "pa2_exporter_build_info", "Exporter build information",
            labels=["version"])
        fam.add_metric([__version__], 1.0)
        yield fam

        yield GaugeMetricFamily(
            "pa2_up", "PA2 session established and authenticated",
            value=1.0 if connected else 0.0)
        c = CounterMetricFamily("pa2_reconnects", "Lost PA2 sessions", labels=[])
        c.add_metric([], reconnects)
        yield c
        if last_push is not None:
            yield GaugeMetricFamily(
                "pa2_last_push_timestamp_seconds",
                "Unix time of the last update pushed by the device",
                value=last_push)
        if instance_name is not None and firmware is not None:
            fam = GaugeMetricFamily(
                "pa2_device_info", "Device identity",
                labels=["instance_name", "firmware"])
            fam.add_metric([instance_name, firmware], 1.0)
            yield fam

        if not connected:
            # Device unreachable: everything below describes device state we can
            # no longer observe. Emitting the last known values would be a lie
            # that alerting rules latch onto, so let those series go stale and
            # leave gaps in graphs. Counters keep their totals (they are
            # cumulative) and are yielded further down regardless.
            yield from self.counters(clip_total, settings_changes,
                                     preset_changes, device_edits)
            return

        if preset_number is not None:
            yield GaugeMetricFamily(
                "pa2_preset_number", "Currently loaded preset number",
                value=float(preset_number))
            if preset_name is not None:
                fam = GaugeMetricFamily(
                    "pa2_preset_info", "Currently loaded preset",
                    labels=["number", "name"])
                fam.add_metric([str(preset_number), preset_name], 1.0)
                yield fam
        fluid = {}
        for kind, (name, doc, labels) in FLUID_FAMILIES.items():
            fluid[kind] = GaugeMetricFamily(name, doc, labels=labels + ["stat"])
        for (kind, labels), vals in windows.items():
            if not vals:
                continue
            fam = fluid[kind]
            fam.add_metric(list(labels) + ["min"], min(vals))
            fam.add_metric(list(labels) + ["avg"], sum(vals) / len(vals))
            fam.add_metric(list(labels) + ["max"], max(vals))
        yield from fluid.values()

        states = {}
        for kind, (name, doc, labels) in STATE_FAMILIES.items():
            states[kind] = GaugeMetricFamily(name, doc, labels=labels)
        for (kind, labels), val in gauges.items():
            states[kind].add_metric(list(labels), val)
        yield from states.values()

        yield from self.settings_families(settings, reference)
        yield from self.counters(clip_total, settings_changes, preset_changes,
                                 device_edits)

    @staticmethod
    def settings_families(settings, reference):
        """Live audited settings, their stored values, and where they differ.

        Reference series exist only for settings the device serves right now,
        so a band the loaded preset does not use cannot linger as a reference
        with no live value beside it.
        """
        live, ref = {}, {}
        for kind, (name, ref_name, doc, labels) in SETTING_FAMILIES.items():
            live[kind] = GaugeMetricFamily(name, doc, labels=labels)
            ref[kind] = GaugeMetricFamily(
                ref_name, f"{doc}, as stored in the loaded preset",
                labels=labels)
        deviates = GaugeMetricFamily(
            "pa2_setting_deviates",
            "Audited setting differs from the stored preset (1=differs)",
            labels=["module", "parameter"])
        for path, (val, _) in sorted(settings.items()):
            kind, labels, module, parameter, _ = SETTINGS[path]
            live[kind].add_metric(list(labels), val)
            if reference and path in reference:
                stored = reference[path][0]
                ref[kind].add_metric(list(labels), stored)
                deviates.add_metric([module, parameter],
                                    0.0 if values_equal(val, stored) else 1.0)
        yield from live.values()
        yield from ref.values()
        yield deviates
        yield GaugeMetricFamily(
            "pa2_reference_known",
            "Stored values of the loaded preset are known (1=yes)",
            value=1.0 if reference else 0.0)

    @staticmethod
    def counters(clip_total, settings_changes, preset_changes, device_edits):
        c = CounterMetricFamily("pa2_preset_changes", "Preset recalls", labels=[])
        c.add_metric([], preset_changes)
        yield c
        c = CounterMetricFamily("pa2_input_clip", "Input clip events",
                                labels=["channel"])
        for ch, n in sorted(clip_total.items()):
            c.add_metric([ch], n)
        yield c
        c = CounterMetricFamily("pa2_settings_changes",
                                "Settings changed on the device",
                                labels=["module"])
        for module, n in sorted(settings_changes.items()):
            c.add_metric([module], n)
        yield c
        yield CounterMetricFamily(
            "pa2_device_edits",
            "Edits the device counted (StoreCount steps, recalls taken out); "
            "every module, audited or not",
            value=device_edits)


class MetricsServer(socketserver.ThreadingMixIn, WSGIServer):
    daemon_threads = True

    def server_bind(self):
        # BaseHTTPServer's server_bind() calls socket.getfqdn(), which blocks
        # for ~35s per lookup on networks whose DNS drops PTR queries (common
        # on venue/consumer routers). Bind without the reverse lookup.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]
        self.setup_environ()


class SilentHandler(WSGIRequestHandler):
    def log_message(self, format, *args):
        pass

    def address_string(self):
        return self.client_address[0]  # skip reverse DNS per request too


LANDING_PAGE = b"""<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><title>pa2_exporter</title></head>
<body>
<h1>pa2_exporter</h1>
<p>Prometheus exporter for the dbx DriveRack PA2 loudspeaker management
system. Read-only: this exporter never writes to the device.</p>
<p><a href="/metrics">Metrics</a></p>
</body>
</html>
"""


def make_app(registry=REGISTRY):
    """Route by path: a landing page at /, metrics at /metrics, 404 elsewhere.

    prometheus_client's WSGI app answers *every* path with the full exposition,
    for backwards compatibility. That makes / a wall of text in a browser and
    lets a typo'd scrape path succeed silently, hiding the mistake until
    somebody wonders why two jobs disagree. Route explicitly instead.
    """
    metrics_app = make_wsgi_app(registry)

    def app(environ, start_response):
        path = environ.get("PATH_INFO", "/")
        if path in ("/metrics", "/metrics/"):
            return metrics_app(environ, start_response)
        if path in ("", "/"):
            start_response("200 OK", [
                ("Content-Type", "text/html; charset=utf-8"),
                ("Content-Length", str(len(LANDING_PAGE))),
            ])
            return [LANDING_PAGE]
        body = b"404 Not Found: try /metrics\n"
        start_response("404 Not Found", [
            ("Content-Type", "text/plain; charset=utf-8"),
            ("Content-Length", str(len(body))),
        ])
        return [body]

    return app


def serve_metrics(addr, port):
    httpd = make_server(addr, port, make_app(), MetricsServer, SilentHandler)
    threading.Thread(target=httpd.serve_forever, name="metrics-http",
                     daemon=True).start()


def default_password():
    """Password from PA2_PASSWORD_FILE, else PA2_PASSWORD, else the factory one.

    The *_FILE form keeps the secret out of the process environment, where
    `docker inspect` and /proc/<pid>/environ would expose it; it is how Docker
    and Kubernetes secrets are mounted.
    """
    path = os.environ.get("PA2_PASSWORD_FILE")
    if path:
        try:
            with open(path, encoding="utf-8") as fh:
                return fh.read().strip("\r\n")
        except OSError as exc:
            # A secret that failed to mount is the single most likely container
            # misconfiguration here. Say which file, not which line of Python.
            raise SystemExit(
                f"PA2_PASSWORD_FILE: cannot read {path}: {exc.strerror}"
            ) from None
    return os.environ.get("PA2_PASSWORD", DEFAULT_PASSWORD)


def env_number(name, default, cast, kind):
    """Read a numeric environment variable, or fail with one readable line.

    A traceback is the wrong answer for a typo in a compose file, and this runs
    before any logging is configured.
    """
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        return cast(raw)
    except ValueError:
        raise SystemExit(f"{name}: expected {kind}, got {raw!r}") from None


def env_flag(name):
    """Read a boolean environment variable, or fail with one readable line."""
    raw = os.environ.get(name, "").strip().lower()
    if raw in ("", "0", "false", "no", "off"):
        return False
    if raw in ("1", "true", "yes", "on"):
        return True
    raise SystemExit(f"{name}: expected true or false, got {raw!r}")


def main():
    # Every default below is resolved *after* parse_args, never while building
    # the parser. Reading a password file or parsing PA2_PORT at construction
    # time makes --version and --help raise before argparse can answer them —
    # and those are exactly what somebody reaches for when a deployment is
    # broken, which is when the environment is most likely to be malformed.
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--host",
                    help="PA2 address (env: PA2_HOST)")
    ap.add_argument("--port", type=int,
                    help=f"PA2 TCP port (env: PA2_PORT, default {DEFAULT_PORT})")
    ap.add_argument("--password",
                    help="administrator password "
                         "(env: PA2_PASSWORD or PA2_PASSWORD_FILE)")
    ap.add_argument("--listen-addr",
                    help="metrics bind address (env: PA2_EXPORTER_ADDR, "
                         "default 0.0.0.0)")
    ap.add_argument("--listen-port", type=int,
                    help="metrics HTTP port (env: PA2_EXPORTER_PORT, "
                         f"default {DEFAULT_EXPORTER_PORT})")
    ap.add_argument("--window", type=float,
                    help="rolling stats window in seconds "
                         f"(env: PA2_WINDOW_SECONDS, default {DEFAULT_WINDOW:g})")
    ap.add_argument("--settle", type=float,
                    help="seconds of quiet before edits are resolved and a "
                         "stored-preset reference is taken "
                         f"(env: PA2_SETTLE_SECONDS, default {DEFAULT_SETTLE:g})")
    ap.add_argument("--watch-all-modules", action="store_true", default=None,
                    help="also count edits in every other static module "
                         "(env: PA2_WATCH_ALL_MODULES, default off)")
    ap.add_argument("--log-level",
                    choices=("debug", "info", "warning", "error"),
                    help="log verbosity (env: PA2_LOG_LEVEL, default info)")
    ap.add_argument("--version", action="version",
                    version=f"pa2_exporter {__version__}")
    args = ap.parse_args()

    if args.host is None:
        args.host = os.environ.get("PA2_HOST")
    if args.port is None:
        args.port = env_number("PA2_PORT", DEFAULT_PORT, int, "an integer")
    if args.password is None:
        args.password = default_password()
    if args.listen_addr is None:
        args.listen_addr = os.environ.get("PA2_EXPORTER_ADDR", "0.0.0.0")
    if args.listen_port is None:
        args.listen_port = env_number("PA2_EXPORTER_PORT",
                                      DEFAULT_EXPORTER_PORT, int, "an integer")
    if args.window is None:
        args.window = env_number("PA2_WINDOW_SECONDS", DEFAULT_WINDOW,
                                 float, "a number")
    if args.settle is None:
        args.settle = env_number("PA2_SETTLE_SECONDS", DEFAULT_SETTLE,
                                 float, "a number")
    if args.watch_all_modules is None:
        args.watch_all_modules = env_flag("PA2_WATCH_ALL_MODULES")
    if args.log_level is None:
        args.log_level = os.environ.get("PA2_LOG_LEVEL", "info").lower()
        # argparse checks `choices` for values it parsed, not for a default we
        # supplied ourselves, so an unknown PA2_LOG_LEVEL would otherwise reach
        # the logging module and raise there.
        if args.log_level not in ("debug", "info", "warning", "error"):
            raise SystemExit("PA2_LOG_LEVEL: expected debug, info, warning or "
                             f"error, got {args.log_level!r}")

    if not args.host:
        ap.error("PA2 address required: set --host or PA2_HOST")

    configure_logging(args.log_level)

    state = State(args.window, args.settle)
    REGISTRY.register(PA2Collector(state))
    PA2Reader(state, args.host, args.port, args.password,
              args.watch_all_modules).start()
    serve_metrics(args.listen_addr, args.listen_port)
    log.info("pa2_exporter %s listening on %s:%s, PA2 at %s:%s, window %gs, "
             "settle %gs, watch all modules %s",
             __version__, args.listen_addr, args.listen_port,
             args.host, args.port, args.window, args.settle,
             "on" if args.watch_all_modules else "off")

    # `docker stop` sends SIGTERM; without a handler the default disposition
    # kills us mid-scrape and exits 143. Wake up and leave cleanly instead.
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    stop.wait()
    log.info("shutting down")


if __name__ == "__main__":
    main()
