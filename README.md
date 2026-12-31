# klipper-heat-soak

A Klipper extra (`[heat_soak]`) that continuously tracks how long your heated bed has been hot so `PRINT_START` only waits for the **remaining** heat-soak time instead of forcing a full fixed delay every time.

Built for enclosed printers without a chamber thermistor (such as a Voron 0.1 printing ABS/ASA), it handles manual preheating while slicing, back-to-back prints, cancelled prints, and Klipper restarts.

## Why use it

- **Preheating while slicing counts:** warm up the bed in Mainsail, Fluidd, or KlipperScreen while slicing, and `PRINT_START` deducts the time already spent at temperature.
- **Cancelled and back-to-back prints count:** works purely from `heater_bed` temperature history, with no fragile macro variables in `PRINT_END` or `CANCEL_PRINT`.
- **Temperature-aware credit:** printing PLA at 60 °C does not skip the heat soak for ABS at 110 °C, while preheating at 100 °C for a 110 °C print credits most of the soak and still leaves a couple of minutes to stabilize.
- **Gradual cooling decay:** turning the bed off decays credit smoothly instead of wiping it out immediately.
- **Survives `FIRMWARE_RESTART`:** persists recent samples atomically to disk on a background thread (never blocking Klipper's reactor, with zero writes while idle and cold).

## How the soak model works

The plugin samples `heater_bed` every 5 seconds into a rolling 60-minute history. When `HEAT_SOAK_WAIT TARGET=<C> DURATION=<min>` runs after `M190`, it replays the history for that specific target temperature:

| Bed temperature during interval | Effect on soak credit |
| --- | --- |
| `>= target - temp_tolerance` (default `target - 2 °C`) | Accumulates 1:1 up to 100% of `DURATION`. |
| Between `target - partial_margin` and `target - temp_tolerance` (default `target - 20 °C` .. `target - 2 °C`) | Accumulates proportionally up to a temperature-limited cap (`ratio^2`), leaving a short stabilization soak when preheating below target. |
| Below `target - partial_margin` and warm (`> ambient + 5 °C`) | Decays at `1 / cool_ratio` (default `1:3`, so a 10 min soak clears over 30 min of cooling). |
| Near room temperature (`<= ambient + 5 °C`) | Decays 1:1 so a fully cooled bed clears credit promptly. |

### Typical examples (10 min ABS soak at 110 °C)

- Cold start -> waits ~9–10 min.
- Preheated at 110 °C for 7 min while slicing -> waits ~3 min.
- Preheated at 110 °C for 10+ min -> skips wait immediately.
- Preheated at 100 °C for 15 min -> waits ~2 min at 110 °C.
- Back-to-back print after 3 min part removal -> waits ~1 min.
- PLA print at 60 °C followed by ABS at 110 °C -> waits full ~9–10 min.

## Installation

Clone the repository on your printer host and run the install script:

```bash
cd ~
git clone https://github.com/kevinpita/klipper-heat-soak.git
~/klipper-heat-soak/install.sh
```

The script symlinks `heat_soak.py` into `~/klipper/klippy/extras/` (or `klippy/plugins/` if present) and adds it to `~/klipper/.git/info/exclude` so Klipper's git repository stays clean.

### Moonraker `update_manager`

Add this block to `moonraker.conf` to receive updates through Mainsail or Fluidd:

```ini
[update_manager klipper-heat-soak]
type: git_repo
path: ~/klipper-heat-soak
origin: https://github.com/kevinpita/klipper-heat-soak.git
managed_services: klipper
primary_branch: main
```

Restart Klipper and Moonraker after adding the configuration below.

## Configuration

Add `[heat_soak]` to `printer.cfg`:

```ini
[heat_soak]
default_target: 100
default_duration: 10
```

All options are optional:

| Option | Default | Description |
| --- | --- | --- |
| `heater` | `heater_bed` | Heater object to monitor. |
| `sample_interval` | `5.0` | Sampling period in seconds (minimum `1.0`). |
| `history_window` | `3600.0` | Rolling history duration kept in seconds (60 min). |
| `ambient_temp` | `25.0` | Ambient baseline temperature in °C. |
| `hot_temp` | `50.0` | Threshold in °C for the continuous `hot_minutes` counter and disk persistence trigger. |
| `temp_tolerance` | `2.0` | Degrees below target still counted as full-rate soaking. |
| `partial_margin` | `20.0` | Band in °C below target that earns capped partial credit. |
| `cool_ratio` | `3.0` | Cooling decay divisor (`3.0` = 1 min of credit lost per 3 min cooling). |
| `default_target` | `100.0` | Default target temperature in °C for status reporting and `QUERY_HEAT_SOAK` when the bed is off. |
| `default_duration` | `10.0` | Default soak duration in minutes for status reporting and commands. |
| `save_interval` | `30.0` | Minimum interval in seconds between disk writes while warm. |
| `state_file` | `~/printer_data/database/heat_soak_state.json` | Path for persisted state. Set empty (`state_file:`) to disable disk persistence. |

## `PRINT_START` integration

Call `HEAT_SOAK_WAIT` right after `M190 S{target_bed}`:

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
> Passing `SOAK=<minutes>` sets `FORCE=1`, giving you an unconditional wait (or `SOAK=0` to skip completely) whenever you want to override the tracker.

## G-code commands

| Command | Parameters | Description |
| --- | --- | --- |
| `QUERY_HEAT_SOAK` | `[TARGET=<C>] [DURATION=<min>]` | Prints current bed temperature, continuous hot time, accumulated soak credit, and remaining soak time to the console. |
| `HEAT_SOAK_WAIT` | `[TARGET=<C>] [DURATION=<min>] [FORCE=<0\|1>]` | Waits only for the remaining heat-soak time (or the full `DURATION` when `FORCE=1`), updating the display status every 10 s. Aborts automatically if the bed heater is turned off. |
| `RESET_HEAT_SOAK` | — | Clears stored temperature history and resets the persisted state file. |

> [!NOTE]
> `HEAT_SOAK_WAIT` checks for a turned-off bed (`target == 0`) or Klipper shutdown every second while waiting, and records temperature samples normally during the wait.

## Klipper status object

Available in Jinja macros and via Moonraker (`/printer/objects/query?heat_soak`) under `printer.heat_soak`:

- `bed_temp` — latest sampled bed temperature (°C)
- `hot_seconds`, `hot_minutes` — continuous time above `hot_temp`
- `soak_seconds`, `soak_minutes` — current soak credit for `reference_target` / `reference_duration`
- `reference_target`, `reference_duration` — active bed target (or `default_target` when idle) and `default_duration`
- `is_soaking`, `remaining_seconds` — live state while `HEAT_SOAK_WAIT` is running

## Development & tests

The thermal model and Klipper command integration are tested with Python's standard `unittest` (no external dependencies):

```bash
python3 -m unittest discover -v
```
