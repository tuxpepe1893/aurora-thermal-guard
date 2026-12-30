# aurora-thermal-guard

Active thermal protection daemon for fanless Apple Silicon Macs running Aurora Fedora.

`aurora-thermal-guard` is a standalone, zero-dependency Python 3 (`#!/usr/bin/python3 -I`) systemd service that monitors SoC die, battery, and board temperatures alongside kernel SMC thermal-pressure sleep events, applies a 5-tier hysteresis state machine with CPU frequency QoS caps and power-profile demotion, and cooperates cleanly with `aurora-power-budget`.

## Problem Statement

On fanless MacBook Air models running Linux, sustained heavy CPU/GPU workloads can push the SoC, battery, or board temperatures far above comfortable or safe envelopes before passive thermal limits engage. Without an active userspace thermal policy, the first hard protection event is often an abrupt kernel-initiated SMC thermal-pressure sleep (`SMC Thermal pressure initiated Sleep`).

## J715 (MacBook Air 15-inch, M4, 2025) Root Cause Analysis

On `apple,j715` / `apple,t8132` running kernel `7.4.0-95.fc45.aurora.sprr.aarch64`:

- **No active cooling:** Zero `fan*_input` channels exist under `/sys/class/hwmon/hwmon*/`.
- **Disabled SoC thermal zone:** `thermal_zone1` (`macsmc_soc_die`) is exposed with `mode=disabled`.
- **High passive trip points:** `thermal_zone2` (`apple-pmp-die`) uses `step_wise` with trip points at **106 / 110 / 120 °C**, leaving no proactive margin for battery soak or board components (`Charge Regulator Temp`, `NAND Flash Temperature`, `WiFi/BT Module Temp`).
- **Boost OPP mismatch:** `policy0` (P-cores, CPUs `0,7,8,9`) reports `cpuinfo_max_freq = 4464000` kHz while `scaling_available_frequencies` tops out at `4104000` kHz. Snapping ratios against `cpuinfo_max_freq` guarantees predictable, valid OPPs.
- **Faulty PMP channels:** `apple_pmp` channels `temp5_input` (`Tp000m`) and `temp6_input` (`Tp001m`) return `ENODATA` (`No data available`) and must be skipped gracefully without breaking telemetry.
- **Performance profile risk:** `apple-clpc` exposes `low-power balanced performance`. Running `performance` on a fanless chassis accelerates heat soak unnecessarily, so `aurora-thermal-guard` demotes it to `balanced` when enabled.

## Architecture & 5-Tier State Machine

- **Auto-detection:** Activates in `mode = auto` only on Apple Silicon (`apple,arm-platform`) machines whose `/proc/device-tree/compatible` matches the explicit fanless Mac allowlist (`apple,j313`, `apple,j413`, `apple,j415`, `apple,j613`, `apple,j615`, `apple,j700`, `apple,j713`, `apple,j715`, `apple,j813`, `apple,j815`) and that expose zero `fan*_input` hwmon sensors. Fan-cooled MacBook Pros stay inactive even if `macsmc-hwmon` has not finished probing when the service starts. Exits cleanly (`0`) on fan-cooled Macs, desktops, and non-Apple hardware. Installs `80-aurora-thermal-guard.preset` ahead of Fedora's `90-default.preset`.
- **Polling:** `1.0 s` in `NORMAL`, `0.5 s` in Tier >= 1.
- **Escalation vs. Release:** Jumps immediately **up** to `CRITICAL`/`EMERGENCY` (and during the `rebound_bypass_s` window after a recent `WARM → NORMAL` release); debounces `WARM` (`5.0 s`) and `HOT` (`2.0 s`) entries so brief macOS-like PL2 bursts handled by kernel `apple-pmp-thermal` do not trip early caps. Steps **down** one tier at a time after release thresholds (including SMC `mTPL`) remain satisfied for the hold duration, keeping `WARM` caps active while CPU busy >= `release_max_cpu_busy_pct` (`65%`) while still allowing a latched `power-saver` hold to release after `profile_restore_cooldown_s` (`15 s`) once stepped down to `WARM`/`NORMAL`.
- **SMC Thermal Pressure (`mTPL`) & Kernel Log Watcher:** Reads `macsmc_hwmon`'s `thermal_pressure_level` (`mTPL`: `0` Nominal, `1` Moderate, `2` Heavy, `3` Trapping, `4` Sleeping) alongside a background thread tailing `journalctl -k -f -n 0 -o cat` for `SMC Thermal pressure initiated Sleep` and `systemctl: sleep OS (1)` using `smc_event_cooldown_s`.
- **Power profiles and CPU limits**
  - Never writes `/sys/class/platform-profile/.../profile` directly; all profile changes go through `powerprofilesctl`.
  - The `Performance` power profile cannot be chosen on supported fanless Macs while the guard runs, even when cool (`disallow_performance_on_fanless = true` demotes it back to `Balanced`).
  - Default `profile_method = hold` enforces `power-saver` via PPD native `HoldProfile` (`powerprofilesctl launch`) starting at `power_saver_min_tier = 3` (`CRITICAL`, keeping `HOT` in `balanced` so sustained workloads are not crushed to `apple-clpc`'s 5 W low-power floor), and releases the hold after `profile_restore_cooldown_s` (`15 s`) once cooled down to `WARM`/`NORMAL`. Releasing only drops the hold (never forces `balanced`), preserving underlying battery `power-saver`. Detects and re-acquires stale holds if another client (`battery-profile.py`, user) calls `powerprofilesctl set`. Demotes `performance` to `balanced` before holding.
  - The daemon keeps sampling while a profile query or performance demotion is pending. It applies urgent caps before starting those requests.
  - At `HOT` or above the guard checks `scaling_max_freq` each sample, including during cooldown. Another writer can remove a cap without changing the power profile. Unchanged limits require no new writes. Steady `WARM` operation uses `cap_verify_interval_s` (`5 s`).
  - Each applied CPU limit and displaced pre-guard baseline is persisted atomically (`0600`) to `/run/aurora-thermal-guard/applied-limits.json` before writing `scaling_max_freq`, and `aurora-thermal-guard.service` sets `RuntimeDirectoryPreserve=restart`. Caps temporarily masked beneath a tighter kernel QoS ceiling (such as `apple-clpc: low-power` or `apple-pmp-thermal`) are retained in `masked_policies` and released once the kernel ceiling lifts (and `cleanup()` always drops the `power-saver` hold before verifying and releasing CPU caps). If the daemon is killed (`SIGKILL`/OOM) while throttling, the restarted instance adopts any policy still at the exact recorded limit and restores it once cool, while leaving policies modified by another writer alone.
  - During release it checks the last displaced limit and both CPU and GPU headroom limits in `/run/aurora-power-budget/status.json`. It leaves a changed observed limit alone.
- **Sensor recovery** The guard retries primary readings every sample. If an SMC zone fails, its hwmon mirror can still trigger protection. A missing previously seen primary (including `thermal_pressure_level`) blocks cooldown. Unavailable auxiliary PMP channels are retried after 30 seconds or sooner when an aggregate fails. Status updates follow semantic changes and the `status_write_interval_s` heartbeat (`5 s`).

| Tier | Name | Trigger (OR) | Release (AND) + Hold | P-core Cap (M4 J715) | E-core Cap (M4 J715) | Profile & Actions |
|---:|---|---|---|---|---|---|
| 0 | `NORMAL` | — | — | None | None | User profile (`performance` demoted to `balanced`) |
| 1 | `WARM` | Die >= 94 °C, Bat >= 43 °C, Board >= 65 °C, mTPL >= 1 | Die < 88 °C, Bat < 41 °C, Board < 60 °C, mTPL < 1 (10 s) | `<= 0.75 * max` (`3300000` kHz) | None | Unchanged (`performance` still demoted) |
| 2 | `HOT` | Die >= 98 °C, Bat >= 45 °C, Board >= 70 °C, mTPL >= 2 | Die < 92 °C, Bat < 43 °C, Board < 65 °C, mTPL < 2 (12 s) | `<= 0.59 * max` (`2616000` kHz) | `<= 0.76 * max` (`2172000` kHz) | Unchanged (`balanced`; configurable via `power_saver_min_tier`) |
| 3 | `CRITICAL` | Die >= 102 °C, Bat >= 47 °C, Board >= 75 °C, mTPL >= 3 | Die < 94 °C, Bat < 44 °C, Board < 68 °C, mTPL < 3 (15 s) | `<= 0.41 * max` (`1800000` kHz) | `<= 0.52 * max` (`1476000` kHz) | Holds `power-saver` (`apple-clpc: low-power`), rate-limited desktop alert (60 s) |
| 4 | `EMERGENCY` | Die >= 106 °C, mTPL >= 4, or SMC sleep event | Die < 96 °C, Bat < 44 °C, Board < 68 °C, mTPL < 4, no SMC event (20 s) | `cpuinfo_min_freq` (`912000` kHz) | `cpuinfo_min_freq` (`900000` kHz) | Keeps `power-saver`, clean `systemctl suspend` backstop after 15 s SMC sleep / mTPL >= 4 or 10 s die >= 110 °C |

> **Note on OPP snapping:** `policy0` on M4 reports `cpuinfo_max_freq = 4464000` kHz while `scaling_available_frequencies` ends at `4104000` kHz. Ratios (`0.75`, `0.59`, `0.41`) are multiplied against `cpuinfo_max_freq` and snapped down to the highest available OPP `<= target`.

## CLI Usage

```bash
aurora-thermal-guard --check-config       # Validate /etc/aurora/thermal-guard.conf
aurora-thermal-guard --once --dry-run     # Evaluate one read-only tick and print JSON
aurora-thermal-guard --status             # Pretty-print /run/aurora-thermal-guard/status.json
aurora-thermal-guard --dry-run            # Run control loop without mutating sysfs/profiles
```

## Configuration

Default config path: `/etc/aurora/thermal-guard.conf` (see [`thermal-guard.conf`](thermal-guard.conf) for all documented keys and defaults). Key options:

- `mode`: `auto` (default), `always`, or `off`
- `poll_interval_normal_s` (`1.0`), `poll_interval_active_s` (`0.5`)
- `disallow_performance_on_fanless` (`true`)
- `profile_method` (`hold` default; `set` legacy fallback), `power_saver_min_tier` (`3` CRITICAL default; `0` disables `power-saver` switching), `profile_retry_cooldown_s` (`5.0`), `profile_restore_cooldown_s` (`15.0`)
- `release_max_cpu_busy_pct` (`65.0`), `rebound_bypass_s` (`15.0`), `cap_verify_interval_s` (`5.0`), `status_write_interval_s` (`5.0`)
- `power_budget_status_file` (`/run/aurora-power-budget/status.json`)
- `tier{1..4}_*`: die/battery/board/`mTPL` trigger thresholds, release thresholds, entry debounce (`tier1_enter_debounce_s = 5.0`, `tier2_enter_debounce_s = 2.0`), hold timers, and OPP ratios
- `emergency_suspend` (`true`), `smc_sleep_grace_s` (`15.0`), `emergency_die_suspend_c` (`110.0`), `emergency_die_suspend_s` (`10.0`)
- `notify_enabled` (`true`), `notify_cooldown_s` (`60.0`)
- `enable_journal_watcher` (`true`)

## Installation

From the repository root (as root):

```bash
sudo ./install.sh
```

Or via `make`:

```bash
sudo make install
sudo systemctl daemon-reload
sudo systemctl enable --now aurora-thermal-guard.service
```

## Running Tests & Building RPM

```bash
pytest -v
make dist
rpmbuild -bb aurora-thermal-guard.spec
```

## Stress-Test Telemetry (J715, Verified 2026-12-25)

Measured live on `Apple MacBook Air (15-inch, M4, 2025)` (`apple,j715`, `apple,t8132`) running Aurora Fedora Remix 45 (`7.4.0-95.fc45.aurora.sprr.aarch64`, SELinux `Enforcing`, `aurora-thermal-guard` v0.1.0 active):

| Metric | Before (`Boot -1`, no guard, `performance`) | After (10-core native C FP burn, 100 s + 50 s cooldown) |
| --- | ---: | ---: |
| Peak SoC die temp (sampler / transition log) | 111.0 °C | **94.0 °C** (2 s poll) / 94.8 °C (transition spike) |
| Steady-state SoC die avg (last 20 s of burn) | 106–109 °C sustained | **67.2 °C** |
| Peak battery / board temp | — | 38.2 °C (+0.3 °C) / 47.06 °C |
| Max SMC `thermal_pressure_level` (`mTPL`) | — | **0** |
| Minimum CPU cap (`policy0` / `policy1`) | Uncapped above PMP 106 °C | **1260000 / 1080000 kHz** (with `apple-clpc: low-power`) |
| `SMC Thermal pressure initiated Sleep` events | **114** (followed by hard power-cut) | **0** |
| SELinux AVC denials | — | **0** |
| Outcome | Abrupt hardware power-cut | Clean step-down `CRITICAL → HOT → WARM → NORMAL`, `balanced` restored, caps released (`4464000 / 2892000 kHz`) |

**Performance-mode demotion check:** Running `powerprofilesctl set performance` was automatically demoted back to `balanced` within ~3 s with a journal warning and incremented `performance_demotions`.

> **Resolved in v0.2.0:** `aurora-thermal-guard` v0.2.0 fixes the rebound spikes observed above via PPD native `HoldProfile`, latched `power-saver` cooldown (`profile_restore_cooldown_s`), load-aware `WARM → NORMAL` release (`release_max_cpu_busy_pct`), entry debounce, rebound bypass, edge-triggered `scaling_max_freq` writes with read-back verification, and cooperative `aurora-power-budget` release.

## Upstream Links

- Repository: https://github.com/tuxpepe1893/aurora-thermal-guard
- Aurora Platform Power Management: https://github.com/aurora-silicon/aurora-platform/blob/main/power/README.md

## License

MIT — see [`LICENSE`](LICENSE).
