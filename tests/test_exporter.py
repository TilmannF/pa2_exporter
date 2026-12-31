"""Tests for the PA2 exporter.

No hardware needed: the reader is driven by feeding it protocol lines
recorded from a real PA2 (firmware 1.2.0.1), and its socket is a stub that
only records what the exporter would have sent back.
"""

import logging

import pytest

import pa2_exporter as ex


class FakeSocket:
    """Captures sent lines; the exporter only writes during these tests."""

    def __init__(self):
        self.sent = []

    def sendall(self, data):
        self.sent.append(data.decode("ascii").rstrip("\r\n"))


@pytest.fixture
def clock(monkeypatch):
    """Controllable time source, so window expiry is testable without sleeping."""
    now = [1_000_000.0]
    monkeypatch.setattr(ex.time, "time", lambda: now[0])
    return now


@pytest.fixture
def reader(clock):
    state = ex.State(window=15.0)
    state.connected = True    # collect() emits device state only while up
    r = ex.PA2Reader(state, "192.0.2.10", 19272, "secret")
    r.sock = FakeSocket()
    return r


def collect(state):
    """Flatten a collector pass into {(metric, frozenset(labels)): value}."""
    out = {}
    for fam in ex.PA2Collector(state).collect():
        for sample in fam.samples:
            out[(sample.name, frozenset(sample.labels.items()))] = sample.value
    return out


def value(state, metric, /, **labels):
    # Positional-only: label names like `name=` would otherwise collide.
    return collect(state)[(metric, frozenset(labels.items()))]


# --- protocol parsing -------------------------------------------------------

def test_subr_line_populates_window(reader):
    reader.handle_line(
        r'subr "\\Preset\InputMeters\SV\LeftInput\*" "-97.7dB" "-97.717674" '
        r'"18.568605%" "-97.717674"')
    assert value(reader.state, "pa2_input_level_db",
                 channel="left", stat="avg") == pytest.approx(-97.717674)


def test_paths_with_spaces_parse(reader):
    """Node names like "High Outputs Limiter" contain spaces; quoting matters."""
    reader.handle_line(
        r'set "\\Preset\High Outputs Limiter\SV\GainReductionMeter\*" "-3.0dB" '
        r'"-3.0" "50%" "-3.0"')
    assert value(reader.state, "pa2_limiter_gain_reduction_db",
                 band="high", stat="max") == pytest.approx(-3.0)


def test_non_numeric_value_is_ignored(reader):
    reader.handle_line(
        r'set "\\Preset\InputMeters\SV\LeftInput\*" "n/a" "n/a" "0%" "n/a"')
    assert reader.state.windows == {}


def test_unknown_path_is_ignored(reader):
    reader.handle_line(r'set "\\Preset\Nonsense\SV\Whatever\*" "1" "1" "100%" "1"')
    assert reader.state.windows == {} and reader.state.gauges == {}


def test_device_info_from_get(reader):
    reader.handle_line(r'get "\\Node\AT\Instance_Name" "My DriveRack"')
    reader.handle_line(r'get "\\Node\AT\Software_Version" "1.2.0.1"')
    assert reader.state.instance_name == "My DriveRack"
    assert reader.state.firmware == "1.2.0.1"


# --- rolling window ---------------------------------------------------------

def push_level(reader, val):
    reader.handle_line(
        rf'set "\\Preset\InputMeters\SV\LeftInput\*" "{val}dB" "{val}" "0%" "{val}"')


def test_min_avg_max_over_window(reader):
    for v in (-20.0, -10.0, -30.0):
        push_level(reader, v)
    st = reader.state
    assert value(st, "pa2_input_level_db", channel="left", stat="min") == -30.0
    assert value(st, "pa2_input_level_db", channel="left", stat="max") == -10.0
    assert value(st, "pa2_input_level_db", channel="left", stat="avg") == -20.0


def test_samples_older_than_window_drop_out(reader, clock):
    push_level(reader, -60.0)
    clock[0] += 20            # older than the 15 s window
    push_level(reader, -10.0)
    st = reader.state
    assert value(st, "pa2_input_level_db", channel="left", stat="min") == -10.0


def test_quiet_meter_falls_back_to_last_value(reader, clock):
    """Meters parked at a constant stop pushing; the series must not vanish."""
    push_level(reader, -12.5)
    clock[0] += 300
    st = reader.state
    assert value(st, "pa2_input_level_db", channel="left", stat="avg") == -12.5


# --- clip counter -----------------------------------------------------------

def push_clip(reader, val):
    reader.handle_line(
        rf'set "\\Preset\InputMeters\SV\LeftInputClip\*" "{val}" "{val}" "0%" "{val}"')


def test_clip_counts_rising_edge_only(reader):
    push_clip(reader, 0)
    push_clip(reader, 1)
    push_clip(reader, 1)      # still clipping — same event
    assert value(reader.state, "pa2_input_clip_total", channel="left") == 1
    push_clip(reader, 0)
    push_clip(reader, 1)      # new event
    assert value(reader.state, "pa2_input_clip_total", channel="left") == 2


def test_clip_counters_start_at_zero(reader):
    """Pre-seeded so rate() works before the first clip ever happens."""
    for ch in ("left", "right"):
        assert value(reader.state, "pa2_input_clip_total", channel=ch) == 0


# --- settings changes -------------------------------------------------------

MUTE = r'\\Preset\OutputGains\SV\HighLeftOutputMute'


def test_initial_subr_is_not_a_settings_change(reader):
    """subr is the initial read-back, not somebody touching the device."""
    reader.handle_line(rf'subr "{MUTE}\*" "On" "1" "100%" "1"')
    assert value(reader.state, "pa2_settings_changes_total", module="OutputGains") == 0
    assert value(reader.state, "pa2_output_muted", band="high", channel="left") == 1


def test_set_counts_as_settings_change(reader):
    reader.handle_line(rf'subr "{MUTE}\*" "On" "1" "100%" "1"')
    reader.handle_line(rf'set "{MUTE}\*" "Off" "0" "0%" "0"')
    st = reader.state
    assert value(st, "pa2_settings_changes_total", module="OutputGains") == 1
    assert value(st, "pa2_output_muted", band="high", channel="left") == 0


# --- preset tracking --------------------------------------------------------

PRESET = r"\\Storage\Presets\SV\CurrentPreset"


def test_preset_recall_counts_and_fetches_name(reader):
    reader.handle_line(rf'subr "{PRESET}\*" "66" "66" "65%" "66"')
    assert reader.state.preset_changes == 0        # initial read-back
    assert any("Name_66" in line for line in reader.sock.sent)

    reader.sock.sent.clear()
    reader.handle_line(rf'set "{PRESET}\*" "12" "12" "12%" "12"')
    st = reader.state
    assert st.preset_changes == 1
    assert value(st, "pa2_preset_number") == 12
    assert st.preset_name is None                  # stale name dropped
    assert any("Name_12" in line for line in reader.sock.sent)

    reader.handle_line(r'get "\\Storage\Presets\SV\Name_12" "Jazz Night"')
    assert value(st, "pa2_preset_info", number="12", name="Jazz Night") == 1


def test_stale_preset_name_reply_is_ignored(reader):
    """A Name_<n> reply that lost the race with a newer recall must not stick."""
    reader.handle_line(rf'subr "{PRESET}\*" "12" "12" "12%" "12"')
    reader.handle_line(r'get "\\Storage\Presets\SV\Name_66" "Old Preset"')
    assert reader.state.preset_name is None


# --- limiter threshold state ------------------------------------------------

THRESHOLD = r"\\Preset\{} Outputs Limiter\SV\ThresholdMeter"
WORDS = {0: "Under", 1: "Knee", 2: "Over"}


def push_threshold(reader, val, band="High"):
    reader.handle_line(
        rf'set "{THRESHOLD.format(band)}\*" "{WORDS[val]}" "{val}" '
        rf'"{val * 50}%" "{val}"')


def test_limiter_state_is_windowed(reader):
    """The device pushes this ~3.5 Hz; a scrape must summarise, not sample."""
    for val in (0, 1, 1, 2, 0):
        push_threshold(reader, val)
    st = reader.state
    assert value(st, "pa2_limiter_state", band="high", stat="min") == 0.0
    assert value(st, "pa2_limiter_state", band="high", stat="max") == 2.0
    assert value(st, "pa2_limiter_state", band="high", stat="avg") == 0.8


def test_limiter_state_max_survives_a_transient(reader):
    """A limiter that touched knee between scrapes must not report 'under'.

    This is the bug that made the front-panel lamp a coin flip: the last
    pushed value happened to be 0, but the band was at knee for most of the
    window.
    """
    for val in (1, 1, 1, 1, 0):
        push_threshold(reader, val)
    st = reader.state
    assert value(st, "pa2_limiter_state", band="high", stat="max") == 1.0
    assert value(st, "pa2_limiter_state", band="high", stat="avg") == 0.8


# --- session-scoped state ---------------------------------------------------

def test_reconnect_forgets_paths_the_device_stops_serving(reader):
    """A band the current preset does not use must not linger in the metrics.

    The device answers every `sub` with a `subr`, so whatever a new session
    still serves comes straight back. What it no longer serves — here, the
    mid limiter — must disappear rather than report a value from an earlier
    preset.
    """
    push_threshold(reader, 1, band="Mid")
    reader.handle_line(
        r'subr "\\Preset\Mid Outputs Limiter\SV\Limiter\*" "On" "1" "100%" "1"')
    push_threshold(reader, 1, band="High")
    assert value(reader.state, "pa2_limiter_enabled", band="mid") == 1

    with reader.state.lock:
        reader.state.forget_device_state()
    push_threshold(reader, 2, band="High")      # only high comes back

    snapshot = collect(reader.state)
    bands = {dict(lbls).get("band") for (name, lbls) in snapshot
             if name == "pa2_limiter_state"}
    assert bands == {"high"}
    assert ("pa2_limiter_enabled", frozenset({("band", "mid")})) not in snapshot


def test_reconnect_keeps_cumulative_counters(reader):
    """Counters describe the exporter's history, not the device's state."""
    push_clip(reader, 0)
    push_clip(reader, 1)
    reader.handle_line(rf'set "{MUTE}\*" "On" "1" "100%" "1"')

    with reader.state.lock:
        reader.state.forget_device_state()

    assert value(reader.state, "pa2_input_clip_total", channel="left") == 1
    assert value(reader.state, "pa2_settings_changes_total",
                 module="OutputGains") == 1


# --- connection state -------------------------------------------------------

def test_disconnected_drops_device_state_but_keeps_counters(reader):
    push_level(reader, -20.0)
    reader.handle_line(rf'subr "{MUTE}\*" "On" "1" "100%" "1"')
    reader.handle_line(rf'subr "{PRESET}\*" "66" "66" "65%" "66"')
    assert value(reader.state, "pa2_input_level_db",
                 channel="left", stat="avg") == -20.0

    with reader.state.lock:
        reader.state.connected = False
    snapshot = collect(reader.state)
    names = {name for name, _ in snapshot}
    assert snapshot[("pa2_up", frozenset())] == 0
    # Stale readings would be indistinguishable from live ones on a dashboard.
    assert not {"pa2_input_level_db", "pa2_output_muted", "pa2_preset_number"} & names
    # Counters are cumulative; they must survive the outage.
    assert {"pa2_input_clip_total", "pa2_settings_changes_total",
            "pa2_preset_changes_total", "pa2_reconnects_total"} <= names


# --- password resolution ----------------------------------------------------

def test_password_defaults_to_factory(monkeypatch):
    monkeypatch.delenv("PA2_PASSWORD", raising=False)
    monkeypatch.delenv("PA2_PASSWORD_FILE", raising=False)
    assert ex.default_password() == ex.DEFAULT_PASSWORD


def test_password_from_env(monkeypatch):
    monkeypatch.delenv("PA2_PASSWORD_FILE", raising=False)
    monkeypatch.setenv("PA2_PASSWORD", "from-env")
    assert ex.default_password() == "from-env"


def test_password_file_wins_and_strips_newline(monkeypatch, tmp_path):
    secret = tmp_path / "pw"
    secret.write_text("from-file\n")
    monkeypatch.setenv("PA2_PASSWORD", "from-env")
    monkeypatch.setenv("PA2_PASSWORD_FILE", str(secret))
    assert ex.default_password() == "from-file"


# --- HTTP surface -----------------------------------------------------------

def request(app, path):
    """Drive a WSGI app by hand; returns (status, headers dict, body bytes)."""
    captured = {}

    def start_response(status, headers):
        captured["status"] = status
        captured["headers"] = dict(headers)

    body = b"".join(app({"PATH_INFO": path, "REQUEST_METHOD": "GET"},
                        start_response))
    return captured["status"], captured["headers"], body


@pytest.fixture
def app():
    # An empty registry: these tests are about routing, not about content.
    from prometheus_client import CollectorRegistry
    return ex.make_app(CollectorRegistry())


def test_root_serves_a_landing_page(app):
    status, headers, body = request(app, "/")
    assert status.startswith("200")
    assert headers["Content-Type"].startswith("text/html")
    assert b"/metrics" in body


def test_metrics_path_serves_the_exposition(app):
    status, headers, _ = request(app, "/metrics")
    assert status.startswith("200")
    assert "text/plain" in headers["Content-Type"]


def test_unknown_path_is_not_silently_metrics(app):
    # prometheus_client's own WSGI app answers every path with the exposition,
    # so a typo'd scrape path would succeed and hide the mistake.
    status, _, body = request(app, "/metric")
    assert status.startswith("404")
    assert b"/metrics" in body


# --- version reporting ------------------------------------------------------

def test_build_info_survives_the_device_going_dark(reader):
    with reader.state.lock:
        reader.state.connected = False
    snapshot = collect(reader.state)
    assert snapshot[("pa2_exporter_build_info",
                     frozenset({("version", ex.__version__)}))] == 1.0


def test_version_comes_from_the_running_module(monkeypatch):
    """Not from importlib.metadata, which reports whatever is *installed*.

    A checkout ahead of an older install on sys.path — or just a stale
    *.egg-info in the repo root — used to make --version and build_info
    advertise a release that is not the code being executed.
    """
    import importlib.metadata

    def wrong(_name):
        return "9.9.9-not-what-is-running"

    monkeypatch.setattr(importlib.metadata, "version", wrong)
    assert ex.__version__ != "9.9.9-not-what-is-running"
    assert ex.__version__.strip()


def test_packaging_metadata_matches_the_module():
    """pyproject reads the version back from the module; keep that wired up."""
    from importlib.metadata import version as installed_version
    assert installed_version("pa2_exporter") == ex.__version__


# --- argument parsing under a broken environment ----------------------------

BROKEN_ENV = [
    ("PA2_PASSWORD_FILE", "/nonexistent/pa2-password"),
    ("PA2_PORT", "notanumber"),
    ("PA2_EXPORTER_PORT", "notanumber"),
    ("PA2_WINDOW_SECONDS", "abc"),
    ("PA2_LOG_LEVEL", "bogus"),
    ("PA2_SETTLE_SECONDS", "abc"),
    ("PA2_WATCH_ALL_MODULES", "maybe"),
]


@pytest.mark.parametrize("var,value", BROKEN_ENV)
@pytest.mark.parametrize("flag", ["--version", "--help"])
def test_diagnostic_flags_survive_a_broken_environment(monkeypatch, capsys,
                                                       var, value, flag):
    """--version and --help are what you reach for when a deploy is broken.

    Resolving these defaults while building the parser made them raise before
    argparse could answer, so the diagnostics failed exactly when needed.
    """
    monkeypatch.setenv("PA2_HOST", "192.0.2.10")
    monkeypatch.setenv(var, value)
    monkeypatch.setattr("sys.argv", ["pa2-exporter", flag])

    with pytest.raises(SystemExit) as exit_info:
        ex.main()

    assert exit_info.value.code == 0
    assert capsys.readouterr().out.strip()


@pytest.mark.parametrize("var,value", BROKEN_ENV)
def test_broken_environment_fails_with_one_readable_line(monkeypatch, capsys,
                                                         var, value):
    monkeypatch.setenv("PA2_HOST", "192.0.2.10")
    monkeypatch.setenv(var, value)
    monkeypatch.setattr("sys.argv", ["pa2-exporter"])

    with pytest.raises(SystemExit) as exit_info:
        ex.main()

    message = str(exit_info.value.code)
    assert var in message
    assert "Traceback" not in message


def test_flags_win_over_a_broken_environment(monkeypatch):
    """An explicit flag must not be poisoned by a bad env var it overrides."""
    monkeypatch.setenv("PA2_PORT", "notanumber")
    monkeypatch.setenv("PA2_HOST", "192.0.2.10")
    monkeypatch.delenv("PA2_PASSWORD_FILE", raising=False)
    monkeypatch.setattr("sys.argv", ["pa2-exporter", "--port", "19999",
                                     "--version"])

    with pytest.raises(SystemExit) as exit_info:
        ex.main()

    assert exit_info.value.code == 0


# --- debug logging ----------------------------------------------------------

def test_debug_level_traces_the_protocol(reader, caplog):
    """--log-level debug is advertised, and the bug template asks for it."""
    with caplog.at_level(logging.DEBUG, logger="pa2_exporter"):
        reader.send_line('get "\\\\Node\\AT\\Software_Version"')
        reader.handle_line(
            r'subr "\\Preset\InputMeters\SV\LeftInput\*" "-20.0dB" "-20.0" '
            r'"50%" "-20.0"')

    assert "> get" in caplog.text
    assert "< subr" in caplog.text


def test_info_level_stays_quiet(reader, caplog):
    with caplog.at_level(logging.INFO, logger="pa2_exporter"):
        reader.send_line('get "\\\\Node\\AT\\Software_Version"')
    assert caplog.text == ""


def test_debug_never_logs_the_password(reader, caplog):
    """Debug output gets pasted into public issues."""
    with caplog.at_level(logging.DEBUG, logger="pa2_exporter"):
        reader.send_line('connect administrator "hunter2"')

    assert "hunter2" not in caplog.text
    assert "********" in caplog.text
    assert "connect administrator" in caplog.text   # still diagnosable


def test_redact_leaves_ordinary_lines_alone():
    line = r'sub "\\Preset\InputMeters\SV\LeftInput\*"'
    assert ex.redact(line) == line


# --- settings audit ---------------------------------------------------------
#
# Lines below are shaped like those recorded from a real PA2 on 2026-12-28:
# per-parameter subscriptions answer in four fields (display, raw, percent,
# raw), module-wide ones push the display form only.

THRESH = r"\\Preset\Low Outputs Limiter\SV\Threshold"
HPF = r"\\Preset\Crossover\SV\Band_2_HPFrequency"
CHANGED = r"\\Storage\Presets\SV\Changed"
RECALL = r"\\Storage\Presets\SV\Recall"


def push(reader, cmd, path, display, raw):
    reader.handle_line(
        rf'{cmd} "{path}\*" "{display}" "{raw}" "50%" "{raw}"')


def flag(reader, cmd, changed):
    push(reader, cmd, CHANGED, "Changed" if changed else "Unchanged",
         1 if changed else 0)


def start_session(reader, changed=False):
    push(reader, "subr", PRESET, "12", 12)
    flag(reader, "subr", changed)
    push(reader, "subr", THRESH, "-21.0dB", -21.0)
    push(reader, "subr", HPF, "40Hz", 40.000002)


def settle(clock, reader):
    clock[0] += 3
    collect(reader.state)          # a scrape resolves whatever has settled


def names(state):
    return {name for name, _ in collect(state)}


def test_audited_settings_are_exported_live(reader):
    start_session(reader)
    st = reader.state
    assert value(st, "pa2_limiter_threshold_db", band="low") == -21.0
    assert value(st, "pa2_crossover_hp_frequency_hz",
                 band="2") == pytest.approx(40.0, abs=1e-3)
    assert value(st, "pa2_settings_changes_total", module="Limiter") == 0


def test_reference_is_taken_only_once_things_are_quiet(reader, clock):
    start_session(reader)
    clock[0] += 1
    assert value(reader.state, "pa2_reference_known") == 0
    settle(clock, reader)
    st = reader.state
    assert value(st, "pa2_reference_known") == 1
    assert value(st, "pa2_limiter_threshold_reference_db", band="low") == -21.0
    assert value(st, "pa2_setting_deviates", module="Low Outputs Limiter",
                 parameter="Threshold") == 0


def test_edit_is_counted_logged_and_flagged(reader, clock, caplog):
    start_session(reader)
    settle(clock, reader)
    with caplog.at_level(logging.INFO, logger="pa2_exporter"):
        push(reader, "set", THRESH, "-20.5dB", -20.5)
        flag(reader, "set", True)
        assert value(reader.state, "pa2_settings_changes_total",
                     module="Limiter") == 0          # not settled yet
        settle(clock, reader)
    st = reader.state
    assert value(st, "pa2_settings_changes_total", module="Limiter") == 1
    assert ('setting changed: preset=12 module="Low Outputs Limiter" '
            'parameter=Threshold old=-21.0dB new=-20.5dB reference=-21.0dB'
            in caplog.text)
    assert value(st, "pa2_setting_deviates", module="Low Outputs Limiter",
                 parameter="Threshold") == 1
    # The edit must not have leaked into the reference.
    assert value(st, "pa2_limiter_threshold_reference_db", band="low") == -21.0


def test_edit_before_the_capture_settles_abandons_it(reader, clock):
    """The edited value arrives before `Changed` flips; it must not become
    the reference just because the flag still read Unchanged for a moment."""
    start_session(reader)
    clock[0] += 1
    push(reader, "set", THRESH, "-20.5dB", -20.5)
    flag(reader, "set", True)
    settle(clock, reader)
    assert value(reader.state, "pa2_reference_known") == 0


def test_a_slider_drag_is_one_edit(reader, clock, caplog):
    start_session(reader)
    settle(clock, reader)
    with caplog.at_level(logging.INFO, logger="pa2_exporter"):
        for v in (-20.9, -20.7, -20.5):
            push(reader, "set", THRESH, f"{v}dB", v)
            clock[0] += 0.2
        settle(clock, reader)
    assert value(reader.state, "pa2_settings_changes_total",
                 module="Limiter") == 1
    assert "old=-21.0dB new=-20.5dB reference=-21.0dB steps=3" in caplog.text


def test_clearing_the_flag_retakes_the_reference(reader, clock, caplog):
    """Changed going back to Unchanged without new values is a store: the
    stored preset now holds the edited values, and that is worth a warning."""
    start_session(reader)
    settle(clock, reader)
    push(reader, "set", THRESH, "-20.5dB", -20.5)
    flag(reader, "set", True)
    settle(clock, reader)
    with caplog.at_level(logging.INFO, logger="pa2_exporter"):
        flag(reader, "set", False)
        settle(clock, reader)
    st = reader.state
    assert value(st, "pa2_limiter_threshold_reference_db", band="low") == -20.5
    assert value(st, "pa2_setting_deviates", module="Low Outputs Limiter",
                 parameter="Threshold") == 0
    assert ('stored preset differs from its last reference: preset=12 '
            'module="Low Outputs Limiter" parameter=Threshold old=-21.0dB '
            'new=-20.5dB' in caplog.text)


def test_session_starting_modified_has_no_reference(reader, clock):
    start_session(reader, changed=True)
    settle(clock, reader)
    snapshot = names(reader.state)
    assert value(reader.state, "pa2_reference_known") == 0
    assert "pa2_setting_deviates" not in snapshot
    assert "pa2_limiter_threshold_reference_db" not in snapshot
    assert "pa2_limiter_threshold_db" in snapshot


def test_reference_survives_a_reconnect(reader, clock):
    """It describes the device's storage, not the session."""
    start_session(reader)
    settle(clock, reader)
    with reader.state.lock:
        reader.state.forget_device_state()
    push(reader, "subr", PRESET, "12", 12)
    flag(reader, "subr", True)
    push(reader, "subr", THRESH, "-20.5dB", -20.5)
    settle(clock, reader)
    assert value(reader.state, "pa2_setting_deviates",
                 module="Low Outputs Limiter", parameter="Threshold") == 1


def test_pending_edits_are_resolved_when_the_session_drops(reader):
    start_session(reader)
    push(reader, "set", THRESH, "-20.5dB", -20.5)
    with reader.state.lock:
        reader.state.forget_device_state()
    assert value(reader.state, "pa2_settings_changes_total",
                 module="Limiter") == 1


def test_disconnected_hides_audited_settings(reader, clock):
    start_session(reader)
    settle(clock, reader)
    with reader.state.lock:
        reader.state.connected = False
    assert not {"pa2_limiter_threshold_db", "pa2_setting_deviates",
                "pa2_reference_known"} & names(reader.state)


def test_limiter_switched_off_is_an_audited_edit(reader, clock):
    path = r"\\Preset\High Outputs Limiter\SV\Limiter"
    push(reader, "subr", path, "On", 1)
    push(reader, "set", path, "Off", 0)
    settle(clock, reader)
    st = reader.state
    assert value(st, "pa2_limiter_enabled", band="high") == 0
    assert value(st, "pa2_settings_changes_total", module="Limiter") == 1


STORE_COUNT = r"\\Storage\Presets\SV\StoreCount"


def test_a_refused_subscription_drops_cached_meters_and_states(reader):
    """After a recall to a preset without a Mid band the device refuses the
    Mid subscriptions; the old preset's Mid limiter must not linger."""
    mid_meter = THRESHOLD.format("Mid")
    mid_on = r"\\Preset\Mid Outputs Limiter\SV\Limiter"
    reader.handle_line(rf'subr "{mid_meter}\*" "Over" "2" "100%" "2"')
    push(reader, "subr", mid_on, "On", 1)
    def mid_series():
        return {name for name, labels in collect(reader.state)
                if ("band", "mid") in labels}

    assert {"pa2_limiter_state", "pa2_limiter_enabled"} <= mid_series()
    reader.handle_line(rf'error "{mid_meter}\*"')
    reader.handle_line(rf'error "{mid_on}\*"')
    assert mid_series() == set()


def test_a_watched_value_is_forgotten_on_a_recall(reader, clock, caplog):
    """Module-wide subscriptions bring no values after a recall, so the old
    preset's value must not make the first edit look like a re-send."""
    geq = r"\\Preset\StereoGEQ\SV\Band_2_Gain"
    start_session(reader)
    reader.handle_line(f'set "{geq}" "-3.0dB"')
    settle(clock, reader)
    recall(reader, clock, 66, [(THRESH, "-20.0dB", -20.0)],
           changed_before=False)
    settle(clock, reader)
    with caplog.at_level(logging.INFO, logger="pa2_exporter"):
        reader.handle_line(f'set "{geq}" "-3.0dB"')      # stored 0 in 66
        settle(clock, reader)
    assert value(reader.state, "pa2_settings_changes_total",
                 module="StereoGEQ") == 2
    assert "parameter=Band_2_Gain old=? new=-3.0dB" in caplog.text


STORE = r"\\Storage\Presets\SV\Store"


def test_a_recall_right_after_a_store_keeps_the_reference_unknown(
        reader, clock):
    """The store may have rewritten the preset; its Changed clear must not
    pass for the recall's own and bring the pre-store reference back."""
    start_session(reader)
    settle(clock, reader)
    push(reader, "set", THRESH, "-20.5dB", -20.5)
    flag(reader, "set", True)
    settle(clock, reader)
    push(reader, "set", STORE, "12", 12)
    flag(reader, "set", False)                       # the store's clear
    clock[0] += 0.5
    reader.handle_line(rf'unsub "{THRESH}\*"')     # a recall right after
    assert value(reader.state, "pa2_reference_known") == 0


def test_a_late_recall_after_a_clear_does_not_restore(reader, clock):
    """Without a Store push, only the device's timing tells a recall's clear
    from a store's: the unsub burst follows within a second."""
    start_session(reader)
    settle(clock, reader)
    push(reader, "set", THRESH, "-20.5dB", -20.5)
    flag(reader, "set", True)
    settle(clock, reader)
    flag(reader, "set", False)                       # a store, unannounced
    clock[0] += 1.5
    reader.handle_line(rf'unsub "{THRESH}\*"')
    assert value(reader.state, "pa2_reference_known") == 0


def test_device_counted_edits_leave_out_recalls(reader, clock, caplog):
    """StoreCount steps once per edit gesture and once per recall; only the
    edits count. The session's first value is a baseline, not edits."""
    start_session(reader)
    push(reader, "subr", STORE_COUNT, "7", 7)
    settle(clock, reader)
    with caplog.at_level(logging.INFO, logger="pa2_exporter"):
        push(reader, "set", STORE_COUNT, "8", 8)          # an edit
        recall(reader, clock, 12, [(THRESH, "-21.0dB", -21.0)])
        reader.state.reloading = True                     # still loading
        push(reader, "set", STORE_COUNT, "9", 9)          # the recall
        reader.state.reloading = False
        push(reader, "set", STORE_COUNT, "10", 10)        # another edit
    assert value(reader.state, "pa2_device_edits_total") == 2
    assert "edit counted by the device: preset=12 count=10" in caplog.text


def test_preset_command_is_logged(reader, caplog):
    with caplog.at_level(logging.INFO, logger="pa2_exporter"):
        push(reader, "subr", r"\\Storage\Presets\SV\Store", "1", 1)
        assert caplog.text == ""                     # initial read-back
        push(reader, "set", r"\\Storage\Presets\SV\Store", "12", 12)
    assert "preset command: Store=12" in caplog.text


def test_watched_module_edit_is_counted(reader, clock, caplog):
    with caplog.at_level(logging.INFO, logger="pa2_exporter"):
        reader.handle_line(r'set "\\Preset\StereoGEQ\SV\Band_5_Gain" "-1.0dB"')
        # Meters inside a watched module are not edits.
        reader.handle_line(r'set "\\Preset\Compressor\SV\ThresholdMeter" "Over"')
        settle(clock, reader)
    assert value(reader.state, "pa2_settings_changes_total",
                 module="StereoGEQ") == 1
    assert ("setting changed: preset=None module=StereoGEQ parameter=Band_5_Gain"
            " old=? new=-1.0dB" in caplog.text)
    assert ("pa2_settings_changes_total",
            frozenset({("module", "Compressor")})) in collect(reader.state)
    assert value(reader.state, "pa2_settings_changes_total",
                 module="Compressor") == 0


class ScriptedConnection(FakeSocket):
    """A socket that replays a greeting and login, then hangs up."""

    def __init__(self, lines):
        super().__init__()
        self.script = [line.encode() + b"\r\n" for line in lines]

    def settimeout(self, _):
        pass

    def recv(self, _):
        return self.script.pop(0) if self.script else b""

    def close(self):
        pass


@pytest.mark.parametrize("watch", [False, True])
def test_module_wide_subscriptions_are_opt_in(monkeypatch, watch):
    conn = ScriptedConnection(["HiQnet Console",
                               "connect logged in as administrator"])
    monkeypatch.setattr(ex.socket, "create_connection", lambda *a, **k: conn)
    r = ex.PA2Reader(ex.State(window=15.0), "192.0.2.10", 19272, "secret",
                     watch_all_modules=watch)
    with pytest.raises(ConnectionError):
        r.session()
    wildcard = [s for s in conn.sent if s.endswith('\\SV\\*"')]
    assert bool(wildcard) is watch
    assert not any("RoomEQ" in s or "Meters" in s for s in wildcard)
    # The audited settings are subscribed either way.
    assert f'sub "{THRESH}\\*"' in conn.sent


def recall(reader, clock, number, values, changed_before=True):
    """What the device does: Recall (only if the number differs), Changed
    cleared, an unsub per subscription, a silent load of about four seconds,
    CurrentPreset (only if it differs). Then the exporter subscribes again
    and gets the loaded values as subr."""
    st = reader.state
    if number != st.preset_number:
        push(reader, "set", RECALL, str(number), number)
    if changed_before:
        flag(reader, "set", False)
    reader.handle_line(rf'unsub "{THRESH}\*"')
    reader.handle_line(rf'unsub "{HPF}\*"')
    clock[0] += 4
    if number != st.preset_number:
        push(reader, "set", PRESET, str(number), number)
    reader.send_line = lambda line: None
    reader.resubscribe()
    for path, display, raw in values:
        push(reader, "subr", path, display, raw)


def test_a_recall_is_not_an_edit(reader, clock, caplog):
    """A recall pushes no values; they come back as subr once the exporter
    subscribes again, and are the new preset's reference, not edits."""
    start_session(reader)
    settle(clock, reader)
    with caplog.at_level(logging.INFO, logger="pa2_exporter"):
        recall(reader, clock, 66, [(THRESH, "-20.0dB", -20.0),
                                   (HPF, "45Hz", 45.0)], changed_before=False)
        settle(clock, reader)
    st = reader.state
    assert value(st, "pa2_settings_changes_total", module="Limiter") == 0
    assert value(st, "pa2_settings_changes_total", module="Crossover") == 0
    assert "setting changed" not in caplog.text
    assert "preset recall: loading, was preset=12" in caplog.text
    assert "preset recall: preset=66 previous=12" in caplog.text
    assert value(st, "pa2_limiter_threshold_reference_db", band="low") == -20.0


def test_recalling_the_loaded_preset_again_restores_it(reader, clock, caplog):
    """Same number: no Recall and no CurrentPreset push, only Changed and the
    unsubs. The edit stays in the trail, the reference survives the
    recall, and the reloaded values match it."""
    start_session(reader)
    settle(clock, reader)
    push(reader, "set", THRESH, "-16.0dB", -16.0)
    flag(reader, "set", True)
    settle(clock, reader)
    with caplog.at_level(logging.INFO, logger="pa2_exporter"):
        recall(reader, clock, 12, [(THRESH, "-21.0dB", -21.0),
                                   (HPF, "40Hz", 40.000002)])
        st = reader.state
        assert value(st, "pa2_reference_known") == 1   # not set aside
        settle(clock, reader)
    assert value(st, "pa2_settings_changes_total", module="Limiter") == 1
    assert value(st, "pa2_setting_deviates", module="Low Outputs Limiter",
                 parameter="Threshold") == 0
    assert "stored preset differs" not in caplog.text
    assert "reference captured: preset=12" in caplog.text


def test_an_edit_just_before_a_recall_stays_in_the_trail(reader, clock,
                                                         caplog):
    start_session(reader)
    settle(clock, reader)
    with caplog.at_level(logging.INFO, logger="pa2_exporter"):
        push(reader, "set", THRESH, "-16.0dB", -16.0)
        flag(reader, "set", True)
        clock[0] += 0.5
        recall(reader, clock, 12, [(THRESH, "-21.0dB", -21.0)])
        settle(clock, reader)
    assert value(reader.state, "pa2_settings_changes_total",
                 module="Limiter") == 1
    assert "old=-21.0dB new=-16.0dB reference=-21.0dB" in caplog.text


def test_a_value_re_sent_unchanged_is_not_an_edit(reader, clock):
    start_session(reader)
    settle(clock, reader)
    push(reader, "set", THRESH, "-21.0dB", -21.0)
    settle(clock, reader)
    assert value(reader.state, "pa2_settings_changes_total",
                 module="Limiter") == 0


def test_an_edit_the_display_rounds_away_is_still_an_edit(reader, clock,
                                                        caplog):
    """Same display, different number: an edit, not a re-send."""
    start_session(reader)
    settle(clock, reader)
    with caplog.at_level(logging.INFO, logger="pa2_exporter"):
        push(reader, "set", HPF, "40Hz", 40.3)
        settle(clock, reader)
    assert value(reader.state, "pa2_settings_changes_total",
                 module="Crossover") == 1
    assert "old=40Hz(40) new=40Hz(40.3)" in caplog.text


def test_a_float_wobble_on_a_re_send_is_not_an_edit(reader, clock):
    start_session(reader)
    settle(clock, reader)
    push(reader, "set", HPF, "40Hz", 40.0)            # was 40.000002
    settle(clock, reader)
    assert value(reader.state, "pa2_settings_changes_total",
                 module="Crossover") == 0


def test_an_edit_stored_right_away_is_still_an_edit(reader, clock, caplog):
    """A store clears `Changed` just as a recall does, but it is not one: the
    edit it saved must still be counted and logged, not folded into a
    recall and dropped."""
    start_session(reader)
    settle(clock, reader)
    with caplog.at_level(logging.INFO, logger="pa2_exporter"):
        push(reader, "set", THRESH, "-20.5dB", -20.5)
        flag(reader, "set", True)
        clock[0] += 1                                 # inside the settle time
        flag(reader, "set", False)                    # stored
        settle(clock, reader)
    st = reader.state
    assert value(st, "pa2_settings_changes_total", module="Limiter") == 1
    assert ("parameter=Threshold old=-21.0dB new=-20.5dB reference=-21.0dB"
            in caplog.text)
    assert "stored preset differs from its last reference" in caplog.text
    assert value(st, "pa2_limiter_threshold_reference_db", band="low") == -20.5


def test_a_session_lost_mid_recall_takes_no_reference(reader, clock):
    """Values from a recall that was cut off half way are not the preset."""
    start_session(reader)
    settle(clock, reader)
    push(reader, "set", PRESET, "66", 66)
    push(reader, "set", THRESH, "-20.0dB", -20.0)   # HPF never arrives
    with reader.state.lock:
        reader.state.connected = False
    settle(clock, reader)                            # scrapes continue
    assert 66 not in reader.state.references


def test_a_store_interrupted_by_an_edit_leaves_no_stale_reference(reader, clock):
    """After a store the old reference may be wrong. If an edit beats the new
    capture, the stored values are unknown — and must read as unknown rather
    than as the pre-store values, which would hide a real difference."""
    start_session(reader)
    settle(clock, reader)                                # reference -21.0
    push(reader, "set", THRESH, "-20.5dB", -20.5)
    flag(reader, "set", True)
    settle(clock, reader)
    flag(reader, "set", False)                           # stored -20.5
    clock[0] += 1
    push(reader, "set", THRESH, "-21.0dB", -21.0)        # edited back at once
    flag(reader, "set", True)
    settle(clock, reader)
    snapshot = collect(reader.state)
    assert snapshot[("pa2_reference_known", frozenset())] == 0
    assert not any(name == "pa2_setting_deviates" for name, _ in snapshot)
