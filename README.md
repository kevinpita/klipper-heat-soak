<div align="center">
  <img src="docs/logo.png" width="116" alt="klipper-heat-soak logo" />

  <h1>klipper-heat-soak</h1>

  <p><em>Track heated bed time in Klipper so <code>PRINT_START</code> waits only for the remaining heat soak.</em></p>

  <p>
    <a href="https://github.com/kevinpita/klipper-heat-soak/blob/main/LICENSE"><img src="https://img.shields.io/badge/license-GPLv3-blue?style=flat-square" alt="License GPLv3" /></a>
    <img src="https://img.shields.io/badge/Klipper-extra-f97316?style=flat-square" alt="Klipper Extra" />
    <img src="https://img.shields.io/badge/Python-3.8%2B-3776ab?style=flat-square" alt="Python 3.8+" />
    <img src="https://img.shields.io/badge/dependencies-stdlib%20only-22c55e?style=flat-square" alt="Python stdlib only" />
  </p>

  <p>
    <a href="#features">Features</a> |
    <a href="#how-it-works">How it works</a> |
    <a href="#installation">Installation</a> |
    <a href="#configuration">Configuration</a> |
    <a href="#print_start-integration">PRINT_START</a> |
    <a href="#commands">Commands</a>
  </p>
</div>

**klipper-heat-soak** is a Klipper extra (`[heat_soak]`) for enclosed 3D printers without a chamber thermistor, such as a Voron 0 printing ABS or ASA. It records `heater_bed` temperature history in the background so preheating while slicing, back-to-back prints, and cancelled jobs count toward the heat soak.

<p align="center">
  <img src="docs/soak-behavior.svg" alt="Heat-soak tracking curve across preheat, print, part swap, and cooldown" width="100%" />
</p>

<p align="center">
  <img src="docs/console-preview.svg" alt="Mainsail console output for QUERY_HEAT_SOAK and PRINT_START" width="100%" />
</p>

## Features

- **Counts preheating while slicing.** Heat the bed from Mainsail, Fluidd, or KlipperScreen before starting a job, and `PRINT_START` deducts that elapsed time.
- **Handles cancelled and back-to-back prints.** Credit comes directly from `heater_bed` temperature samples, so `PRINT_END` and `CANCEL_PRINT` need no tracking variables.
- **Matches soak credit to the target temperature.** A 60 °C PLA print adds zero credit for a 110 °C ABS print. Preheating at 100 °C for a 110 °C print credits about 8 minutes and leaves roughly 2 minutes to stabilize.
- **Decays gradually during cooldown.** Turning the bed off reduces credit at a 1:3 ratio while the bed stays warm, and 1:1 once it reaches room temperature.
- **Survives `FIRMWARE_RESTART`.** A background thread writes recent samples atomically to disk every 30 seconds while warm, with zero disk writes while idle and cold.
- **Uses Python standard library only.** Installs with one symlink and updates through Moonraker `update_manager`.

## How it works

The module samples `heater_bed` every 5 seconds into a rolling 60-minute window. When `HEAT_SOAK_WAIT TARGET=<C> DURATION=<min>` runs after `M190`, it replays that history against the requested target temperature.

| Bed temperature during interval | Effect on soak credit |
| --- | --- |
| At or above `target - temp_tolerance` (default `target - 2 °C`) | Adds credit 1:1 up to 100% of `DURATION`. |
| Between `target - partial_margin` and `target - temp_tolerance` (default `target - 20 °C` to `target - 2 °C`) | Adds partial credit up to a temperature cap (`ratio²`), leaving a short stabilization soak when preheating below target. |
| Below `target - partial_margin` and above `ambient + 5 °C` | Decays at `1 / cool_ratio`. With the default `3.0`, a 10 min soak clears over 30 min of cooling. |
| At or below `ambient + 5 °C` | Decays 1:1 so a bed at room temperature clears credit in 10 min. |

| Scenario for a 10 min soak at 110 °C | Remaining wait |
| --- | --- |
| Cold printer | 9 to 10 min |
| Preheated at 110 °C for 7 min while slicing | 2 to 3 min |
| Preheated at 110 °C for 10 min or more | 0 min (skipped) |
| Preheated at 100 °C for 15 min | About 2 min |
| Back-to-back print after a 5 min part swap | About 1.5 min |
| 1-hour PLA print at 60 °C followed by ABS at 110 °C | 9 to 10 min |

## Installation

SSH into your printer host, clone the repository, and run the install script:

```bash
cd ~
git clone https://github.com/kevinpita/klipper-heat-soak.git
~/klipper-heat-soak/install.sh
```

`install.sh` symlinks `heat_soak.py` into `~/klipper/klippy/extras/` (or `klippy/plugins/` if present) and excludes it in `~/klipper/.git/info/exclude` so Klipper stays clean for updates.

### Moonraker update manager

Add this section to `moonraker.conf` to update from Mainsail or Fluidd:

```ini
[update_manager klipper-heat-soak]
type: git_repo
path: ~/klipper-heat-soak
origin: https://github.com/kevinpita/klipper-heat-soak.git
managed_services: klipper
primary_branch: main
```

Restart Klipper and Moonraker after editing your config files.

## Configuration

Add `[heat_soak]` to `printer.cfg`:

```ini
[heat_soak]
default_target: 100
default_duration: 10
```

Every option is optional:

| Option | Default | Description |
| --- | --- | --- |
| `heater` | `heater_bed` | Heater object to monitor. |
| `sample_interval` | `5.0` | Sampling interval in seconds (minimum `1.0`). |
| `history_window` | `3600.0` | Rolling history duration kept in seconds (60 min). |
| `ambient_temp` | `25.0` | Ambient baseline temperature in °C. |
| `hot_temp` | `50.0` | Temperature threshold in °C for the `hot_minutes` counter and disk writes. |
| `temp_tolerance` | `2.0` | Degrees below target still counted as full-rate soaking. |
| `partial_margin` | `20.0` | Band in °C below target that earns capped partial credit. |
| `cool_ratio` | `3.0` | Cooling decay divisor (`3.0` loses 1 min per 3 min cooling). |
| `default_target` | `100.0` | Reference target in °C used when the bed heater is off. |
| `default_duration` | `10.0` | Default soak duration in minutes for status queries and commands. |
| `save_interval` | `30.0` | Minimum interval in seconds between disk writes while warm. |
| `state_file` | `~/printer_data/database/heat_soak_state.json` | Persisted state file path. Leave empty (`state_file:`) to disable disk persistence. |

## `PRINT_START` integration

Keep your slicer start G-code unchanged and pass `BED` and `EXTRUDER`:

```gcode
PRINT_START EXTRUDER=[first_layer_temperature] BED=[first_layer_bed_temperature]
```

In `PRINT_START`, replace any fixed `G4` soak loop with `HEAT_SOAK_WAIT` right after `M190`:

```ini
[gcode_macro PRINT_START]
gcode:
    {% set target_bed = params.BED|int %}
    {% set target_extruder = params.EXTRUDER|int %}
    {% set full_soak = 10 if target_bed > 90 else 2 %}
    {% if params.SOAK is defined %}
        {% set soak = params.SOAK|float %}
        {% set force_soak = 1 %}
    {% else %}
        {% set soak = full_soak %}
        {% set force_soak = 0 %}
    {% endif %}

    G28
    M104 S{[150, target_extruder]|min}
    M190 S{target_bed}
    HEAT_SOAK_WAIT TARGET={target_bed} DURATION={soak} FORCE={force_soak}

    G28 Z
    M109 S{target_extruder}
```

> [!TIP]
> Pass `SOAK=<minutes>` (for example `PRINT_START BED=100 EXTRUDER=250 SOAK=0` or `SOAK=5`) to override the tracker with an unconditional wait.

## Commands

| Command | Parameters | Description |
| --- | --- | --- |
| `QUERY_HEAT_SOAK` | `[TARGET=<C>] [DURATION=<min>]` | Reports current bed temperature, continuous hot time, soak credit, and remaining wait. |
| `HEAT_SOAK_WAIT` | `[TARGET=<C>] [DURATION=<min>] [FORCE=<0\|1>]` | Waits for the remaining heat-soak time (or the full duration when `FORCE=1`) and updates `M117` every 10 seconds. |
| `RESET_HEAT_SOAK` | None | Clears stored temperature history and resets the persisted state file. |

> [!NOTE]
> `HEAT_SOAK_WAIT` checks every second whether the bed heater was turned off (`target == 0`) or Klipper shut down, and aborts cleanly instead of hanging.

### Status object (`printer.heat_soak`)

Exposed to Jinja macros and Moonraker (`/printer/objects/query?heat_soak`):

| Field | Description |
| --- | --- |
| `bed_temp` | Latest sampled bed temperature in °C. |
| `hot_seconds`, `hot_minutes` | Continuous time above `hot_temp`. |
| `soak_seconds`, `soak_minutes` | Soak credit for `reference_target` and `reference_duration`. |
| `reference_target`, `reference_duration` | Active bed target (or `default_target` when idle) and `default_duration`. |
| `is_soaking`, `remaining_seconds` | Live wait status while `HEAT_SOAK_WAIT` runs. |

## Tests

```bash
python3 -m unittest discover -v
```
