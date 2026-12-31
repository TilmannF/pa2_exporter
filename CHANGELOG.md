# Changelog

All notable changes to this project are documented here.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).
While the project is pre-1.0, metric names and labels may still change in a
minor release; every such change is called out under **Changed** with the query
you need to update.

## [Unreleased]

### Changed

- Dashboard: the settings audit is a row of its own at the bottom. It shows
  how many audited settings are off the stored preset, whether the stored
  values are known, edits and recalls in the range, the time of the last edit,
  a timeline per setting of when it differed from the stored preset, and edits
  per module. A new, collapsed **Preset settings** row has every audited
  setting live next to its stored value in a table, the limiter maximum input
  level and crossover low-pass against their stored values, and the switches
  and filter types as a timeline. Edits counted by the device are marked as
  annotations.

### Fixed

- Dashboard: the per-module edit panels no longer count preset recalls as
  edits, and the output trim panel no longer claims to show the stored value.
- Dashboard: the preset recall annotation could miss a recall whose counter
  step fell between two of its one-minute windows. Its windows now overlap.

## [0.5.0] — 2026-12-30

### Added

- **Settings audit.** Limiter (threshold, OverEasy, maximum input level) and
  crossover (high-/low-pass frequency and type, gain, polarity) settings are
  exported as gauges: `pa2_limiter_threshold_db{band}`,
  `pa2_crossover_gain_db{band}` and so on. Crossover bands are labelled by the
  device's number (`1`, `2`, `3`), since which band feeds which box depends on
  the wiring.
- **Stored-preset comparison.** Whenever the device reports the loaded preset
  unedited, the exporter remembers its values and exports them as
  `…_reference` series, with `pa2_setting_deviates{module,parameter}` marking
  every setting that differs and `pa2_reference_known` saying whether a
  reference exists. Kept in memory only.
- **Edit log.** Every edit to an audited setting is logged at INFO with the
  preset, old value, new value and stored value, one line per slider gesture.
  Recalls and preset commands are logged, and a store that changes the stored
  values logs a warning.
- `pa2_device_edits_total`: edits the device itself counted (its `StoreCount`,
  with the step every recall adds taken out), in every module, audited or
  not. It keeps counting after `pa2_preset_modified` has latched on the first
  edit, and each step is logged.
- `PA2_WATCH_ALL_MODULES` / `--watch-all-modules` (off by default): also count
  and log edits in the EQs, delays, mixer, compressor, subharmonic synth and
  signal generator, through module-wide subscriptions.
- `PA2_SETTLE_SECONDS` / `--settle` (default 2): quiet time before edits are
  resolved and a reference is taken.
- Alert rules `PA2SettingDeviatesFromPreset` and `PA2SettingsEdited`, with
  tests.
- The mock PA2 serves the audited settings with per-preset stored values,
  latches `Changed` and counts edits like the device, and recalls and answers
  module-wide subscriptions the way firmware 1.2.0.1 does.

### Changed

- **Python 3.10 or newer is required.** 3.9 reached end of life in October
  2025, the current releases of prometheus-client, pytest and setuptools no
  longer support it, and GitHub's runners no longer offer it.
- The container image runs on Python 3.15 (was 3.14).
- Dependency floors raised to the versions tested: prometheus-client 0.27,
  pytest 9.2, ruff 0.17, setuptools 84. CI and the documented `promtool`
  command use Prometheus 3.17.
- Limiter on/off edits are counted in `pa2_settings_changes_total{module="Limiter"}`
  once the device has been quiet for the settle time, one per gesture.
- `pa2_settings_changes_total` has a new `module="Crossover"` series, and with
  `PA2_WATCH_ALL_MODULES` one per watched module.

### Fixed

- **After a preset recall the exporter was blind for a minute.** The device
  drops every `\\Preset` subscription when it loads a preset and sends
  nothing more; the exporter only noticed the silence after 60 s and
  reconnected. It now recognises the recall by those `unsub` lines and
  subscribes again 6 s later, once the load is over.
- `PA2PresetUnsaved` said unsaved edits are lost on a reboot. The PA2 restores
  its last state on power-up, edits included; only a recall discards them.

## [0.4.0] — 2026-08-29

### Fixed

- `--log-level debug` now actually traces the protocol. It was advertised, and
  the bug report template asked for it, but the module contained no debug
  records at all, so it was identical to `info`. The password is masked in the
  `connect` line, since debug output gets pasted into public issues.
- `PA2SettingsChangedOffHours` no longer pages for a legitimate change made
  shortly before the off-hours boundary. `increase()` asks about a past range
  while `hour()` asks about now, so a 15-minute lookback meant a change at 22:59
  fired at 23:00; the lookback is a minute, and `keep_firing_for` stops a change
  at 07:59 from vanishing the instant the clock reaches 8.
- `--version` and `pa2_exporter_build_info` report the version of the code
  that is running, rather than of whatever happens to be installed. The version
  now lives in `pa2_exporter.__version__` and packaging reads it back from
  there; previously a checkout ahead of an older install on `sys.path` — or
  merely a stale `*.egg-info` in the repo root — made a 0.4.0 checkout advertise
  0.3.0, in exactly the from-a-checkout workflow the bug report template asks
  people to run. A checkout with no packaging metadata at all now reports its
  real version instead of `unknown`.
- `--version` and `--help` work when the environment is broken. Both used to
  raise before argparse could answer them, because defaults such as
  `PA2_PASSWORD_FILE` and `PA2_PORT` were resolved while the parser was being
  built — so the diagnostics failed in exactly the situation that prompts
  someone to run them. A malformed environment now fails with one readable
  line naming the variable, rather than a traceback.

### Added

- Example alerting rules in `examples/alerts.yml`, covering exporter and device
  availability, session flapping, input clipping, sustained limiter activity,
  off-hours settings changes and unsaved front-panel edits.
  Every rule has a `promtool` test in `examples/alerts_test.yml`, negative cases
  included, and CI runs them.
- `examples/prometheus.yml`, a minimal scrape configuration that loads the
  rules, checked by `promtool check config` in CI so the README snippet cannot
  drift into something that does not load.
- `CHANGELOG.md`, `CONTRIBUTING.md`, `SECURITY.md`, issue templates and a pull
  request template.
- The `DCO` file, and sign-off instructions in `CONTRIBUTING.md`, the README and
  the pull request template. Sign-off was already enforced by a bot but written
  down nowhere, so the first a contributor heard of it was a blocked pull
  request.
- Tagging a release now creates the GitHub release from that version's
  changelog section.
- `pa2_exporter_build_info{version}`, reported even while the device is
  unreachable — that is exactly when somebody needs to know which version is
  running.
- `--version`, and a landing page at `/` linking to `/metrics`.
- `--log-level` / `PA2_LOG_LEVEL` (`debug`, `info`, `warning`, `error`).
- `contrib/pa2_exporter.service`, a hardened systemd unit for non-container
  deployments, taking the device password from systemd's credential store.

### Changed

- Log lines now carry a level: `2026-08-29T14:03:37 INFO connected to ...`.
  The timestamp format is unchanged.
- **Only `/metrics` serves the exposition now.** `prometheus_client`'s WSGI app
  answers every path with the full metrics text, so `/` used to return a wall
  of text in a browser and a typo'd scrape path used to succeed silently. Other
  paths now return 404. If you scrape something other than `/metrics`, fix the
  path.

## [0.3.0] — 2026-08-08

### Changed

- **Default metrics port moved from 10048 to 10049.** 10049 is this exporter's
  allocation in the [Prometheus default port allocation registry](https://github.com/prometheus/prometheus/wiki/Default-port-allocations);
  10048 was free when 0.2.x shipped but has since been allocated to another
  exporter.

  *Upgrade note:* if you deployed 0.2.1 or earlier, either pin
  `PA2_EXPORTER_PORT=10048` or move your scrape target when you upgrade.

## [0.2.1] — 2026-08-08

### Added

- The release workflow can be dry-run on demand, so an action upgrade is
  testable before a release depends on it.

### Changed

- CI now also runs the tests on the Python version the container image ships,
  so a base-image bump cannot ship an untested interpreter.
- The Grafana provisioning example uses a service account token rather than
  basic auth.
- Container base image moved to `python:3.14-alpine`.

## [0.2.0] — 2026-08-08

### Added

- Grafana dashboard covering levels, dynamics, routing and the settings audit
  trail, including a front-panel row that mirrors the hardware.
- `tools/mock_pa2.py`, a fake PA2 that speaks the console protocol with
  show-like dynamics, so the exporter and dashboard can be driven with no
  hardware present.
- Images are published to Docker Hub alongside GHCR.

### Changed

- **Breaking: `pa2_limiter_state` and `pa2_compressor_state` now carry a `stat`
  label.** Queries need `stat="max"` for the last-known state. The device's
  `ThresholdMeter` pushes at ~3.5 Hz, so storing it as a plain gauge kept one
  arbitrary sample per scrape; it now goes through the same rolling window as
  the level meters, and `stat="avg"` becomes a real measure of how hard a
  limiter is working.
- Session state starts from a clean slate on every reconnect. Blocks that a
  preset does not use (the mid limiter under a 2-way preset) send nothing at
  all, and their values from an earlier session were lingering indefinitely.
  Cumulative counters still survive a reconnect.

### Fixed

- `pa2_limiter_gain_reduction_db` is documented as unreliable and no longer
  graphed. The device's `GainReductionMeter` is latched: it answers the initial
  subscription and then never updates, by push or by poll. The metric is kept
  because it is what the device reports, but nothing should be built on it.

## [0.1.0] — 2026-07-28

### Added

- Initial release. Prometheus exporter for the dbx DriveRack PA2, verified
  against firmware 1.2.0.1.
- Read-only by design: the exporter only ever sends `connect`, `get`, `ls` and
  `sub`, never `set`.
- Rolling-window `min`/`avg`/`max` statistics for the fluid meters, so 13 Hz
  meter pushes are not aliased away by a 15 s scrape.
- Multi-arch container image (amd64 + arm64) published to GHCR on a version
  tag, plus a compose example.
- `pa2_poc.py`, a stdlib-only protocol explorer for finding parameter paths on
  your own unit.
- CI: ruff, pytest across the supported Python range, `gitleaks` over full
  history, and a container smoke test against an unreachable device.

[Unreleased]: https://github.com/TilmannF/pa2_exporter/compare/v0.5.0...HEAD
[0.5.0]: https://github.com/TilmannF/pa2_exporter/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/TilmannF/pa2_exporter/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/TilmannF/pa2_exporter/compare/v0.2.1...v0.3.0
[0.2.1]: https://github.com/TilmannF/pa2_exporter/compare/v0.2.0...v0.2.1
[0.2.0]: https://github.com/TilmannF/pa2_exporter/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/TilmannF/pa2_exporter/releases/tag/v0.1.0
