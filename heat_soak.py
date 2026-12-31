# Bed heat-soak tracker and wait command for Klipper
#
# Copyright (C) 2026 Kevin Pita
#
# This file may be distributed under the terms of the GNU GPLv3 license.
#
# Tracks heater_bed temperature history over time (with optional disk
# persistence across Klipper restarts) so PRINT_START only waits for the
# remaining heat-soak time needed for the requested bed temperature.

import json
import logging
import os
import threading
import time

STATE_VERSION = 1
MAX_INTERPOLATION_GAP = 120.0
NTP_JUMP_THRESHOLD = 30.0
FUTURE_SKEW_TOLERANCE = 60.0
AMBIENT_COOL_BAND = 5.0


def step_credit(
    credit,
    dt,
    temp,
    target,
    duration,
    ambient_temp=25.0,
    temp_tolerance=2.0,
    partial_margin=20.0,
    cool_ratio=3.0,
):
    """Advance soak credit (seconds) across a single time interval dt."""
    if dt <= 0.0 or duration <= 0.0:
        return max(0.0, min(duration, credit))
    if target <= ambient_temp:
        return duration
    if temp >= target - temp_tolerance:
        return min(duration, credit + dt)
    if temp >= target - partial_margin:
        ratio = max(
            0.0,
            min(1.0, (temp - ambient_temp) / (target - ambient_temp)),
        )
        cap = duration * (ratio * ratio)
        if credit < cap:
            return min(cap, credit + dt * ratio)
        return max(cap, credit - dt / cool_ratio)
    if temp <= ambient_temp + AMBIENT_COOL_BAND:
        return max(0.0, credit - dt)
    return max(0.0, credit - dt / cool_ratio)


def format_duration(seconds):
    """Format seconds as M:SS for display messages."""
    total = max(0, int(round(seconds)))
    mins, secs = divmod(total, 60)
    return "%d:%02d" % (mins, secs)


class SoakHistory:
    """Pure temperature-history tracker for bed heat-soak credit."""

    def __init__(
        self,
        history_window=3600.0,
        ambient_temp=25.0,
        hot_temp=50.0,
        temp_tolerance=2.0,
        partial_margin=20.0,
        cool_ratio=3.0,
        max_interpolation_gap=MAX_INTERPOLATION_GAP,
    ):
        self.history_window = float(history_window)
        self.ambient_temp = float(ambient_temp)
        self.hot_temp = float(hot_temp)
        self.temp_tolerance = float(temp_tolerance)
        self.partial_margin = float(partial_margin)
        self.cool_ratio = float(cool_ratio)
        self.max_interpolation_gap = float(max_interpolation_gap)
        self.samples = []  # list of [wall_ts, temp]
        self.hot_since = None

    def record(self, now, temp):
        """Record a temperature sample at wall-clock timestamp `now`."""
        now = float(now)
        temp = float(round(temp, 1))
        if temp <= 0.0:
            return
        if self.samples:
            last_ts, _last_temp = self.samples[-1]
            if now < last_ts:
                self.shift_timestamps(now - last_ts)
                last_ts = self.samples[-1][0]
            if (now - last_ts) > self.max_interpolation_gap:
                self.hot_since = None
        if temp >= self.hot_temp:
            if self.hot_since is None:
                self.hot_since = now
        else:
            self.hot_since = None
        self.samples.append([now, temp])
        self.prune(now)

    def shift_timestamps(self, delta):
        """Shift stored timestamps to keep intervals monotonic across NTP steps."""
        if delta == 0.0:
            return
        for sample in self.samples:
            sample[0] += delta
        if self.hot_since is not None:
            self.hot_since += delta

    def prune(self, now):
        """Drop samples older than history_window while keeping one anchor before it."""
        cutoff = float(now) - self.history_window
        if len(self.samples) <= 1:
            return
        idx = 0
        limit = len(self.samples) - 1
        while idx < limit and self.samples[idx + 1][0] < cutoff:
            idx += 1
        if idx > 0:
            del self.samples[:idx]

    def reset(self):
        self.samples = []
        self.hot_since = None

    def hot_seconds(self, now):
        if self.hot_since is None:
            return 0.0
        return max(0.0, float(now) - self.hot_since)

    def soak_credit(self, target, duration, now=None):
        """Compute accumulated soak credit (seconds) for `target` (C) and `duration` (s)."""
        duration = float(duration)
        target = float(target)
        if duration <= 0.0:
            return 0.0
        if target <= self.ambient_temp:
            return duration
        if not self.samples:
            return 0.0

        credit = 0.0
        for i in range(1, len(self.samples)):
            t0, temp0 = self.samples[i - 1]
            t1, temp1 = self.samples[i]
            dt = t1 - t0
            if dt <= 0.0:
                continue
            if dt <= self.max_interpolation_gap:
                effective_temp = 0.5 * (temp0 + temp1)
            else:
                effective_temp = min(temp0, temp1)
            credit = step_credit(
                credit,
                dt,
                effective_temp,
                target,
                duration,
                ambient_temp=self.ambient_temp,
                temp_tolerance=self.temp_tolerance,
                partial_margin=self.partial_margin,
                cool_ratio=self.cool_ratio,
            )

        if now is not None:
            last_ts, last_temp = self.samples[-1]
            tail_dt = float(now) - last_ts
            if tail_dt > 0.0:
                tail_temp = (
                    last_temp
                    if tail_dt <= self.max_interpolation_gap
                    else self.ambient_temp
                )
                credit = step_credit(
                    credit,
                    tail_dt,
                    tail_temp,
                    target,
                    duration,
                    ambient_temp=self.ambient_temp,
                    temp_tolerance=self.temp_tolerance,
                    partial_margin=self.partial_margin,
                    cool_ratio=self.cool_ratio,
                )
        return credit

    def to_dict(self):
        return {
            "version": STATE_VERSION,
            "hot_since": self.hot_since,
            "samples": self.samples,
        }

    def load_dict(self, data, now):
        """Restore persisted samples, discarding stale or clock-skewed data."""
        if not isinstance(data, dict) or data.get("version") != STATE_VERSION:
            return False
        raw_samples = data.get("samples")
        if not isinstance(raw_samples, list):
            return False
        now = float(now)
        cutoff = now - self.history_window
        cleaned = []
        last_ts = None
        for entry in raw_samples:
            if not isinstance(entry, (list, tuple)) or len(entry) != 2:
                continue
            try:
                ts = float(entry[0])
                temp = float(entry[1])
            except (TypeError, ValueError):
                continue
            if ts > now + FUTURE_SKEW_TOLERANCE or temp <= 0.0:
                continue
            if last_ts is not None and ts < last_ts:
                continue
            cleaned.append([ts, round(temp, 1)])
            last_ts = ts
        if not cleaned or cleaned[-1][0] < cutoff:
            self.reset()
            return False
        self.samples = cleaned
        self.prune(now)
        hot_since = data.get("hot_since")
        if (
            isinstance(hot_since, (int, float))
            and hot_since <= now + FUTURE_SKEW_TOLERANCE
            and (now - self.samples[-1][0]) <= self.max_interpolation_gap
            and self.samples[-1][1] >= self.hot_temp
        ):
            self.hot_since = float(hot_since)
        else:
            self.hot_since = None
        return True


class AtomicStateWriter:
    """Single-slot background JSON file writer that never blocks the reactor."""

    def __init__(self, path):
        self.path = path
        self._lock = threading.Lock()
        self._event = threading.Event()
        self._pending = None
        self._stopped = False
        self._thread = threading.Thread(
            target=self._worker,
            name="heat_soak_io",
            daemon=True,
        )
        self._thread.start()

    def schedule_write(self, payload_str):
        with self._lock:
            if self._stopped:
                return
            self._pending = payload_str
            self._event.set()

    def flush_and_close(self, payload_str=None, timeout=2.0):
        with self._lock:
            if payload_str is not None:
                self._pending = payload_str
            self._stopped = True
            self._event.set()
        self._thread.join(timeout=timeout)

    def _write_atomic(self, payload_str):
        parent = os.path.dirname(self.path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp_path = self.path + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as fh:
            fh.write(payload_str)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, self.path)

    def _worker(self):
        while True:
            self._event.wait()
            with self._lock:
                payload = self._pending
                self._pending = None
                stopped = self._stopped
                self._event.clear()
            if payload is not None:
                try:
                    self._write_atomic(payload)
                except Exception:
                    logging.exception(
                        "heat_soak: failed to persist state to %s", self.path
                    )
            if stopped:
                return


class HeatSoak:
    """Klipper extra tracking bed heat-soak history and providing wait commands."""

    def __init__(self, config):
        self.printer = config.get_printer()
        self.reactor = self.printer.get_reactor()

        self.heater_name = config.get("heater", "heater_bed")
        self.sample_interval = config.getfloat("sample_interval", 5.0, minval=1.0)
        self.history_window = config.getfloat("history_window", 3600.0, minval=60.0)
        self.ambient_temp = config.getfloat("ambient_temp", 25.0, minval=0.0)
        self.hot_temp = config.getfloat("hot_temp", 50.0, minval=0.0)
        self.temp_tolerance = config.getfloat("temp_tolerance", 2.0, minval=0.0)
        self.partial_margin = config.getfloat("partial_margin", 20.0, minval=0.0)
        self.cool_ratio = config.getfloat("cool_ratio", 3.0, above=0.0)
        self.default_target = config.getfloat("default_target", 100.0, minval=0.0)
        self.default_duration = config.getfloat("default_duration", 10.0, minval=0.0)
        self.save_interval = config.getfloat("save_interval", 30.0, minval=5.0)
        raw_state_file = config.get(
            "state_file",
            "~/printer_data/database/heat_soak_state.json",
        ).strip()
        self.state_file = os.path.expanduser(raw_state_file) if raw_state_file else ""

        self.history = SoakHistory(
            history_window=self.history_window,
            ambient_temp=self.ambient_temp,
            hot_temp=self.hot_temp,
            temp_tolerance=self.temp_tolerance,
            partial_margin=self.partial_margin,
            cool_ratio=self.cool_ratio,
        )

        self.heater = None
        self.display_status = None
        self.sample_timer = None
        self.writer = None
        self._last_eventtime = None
        self._last_wall = None
        self._last_save_eventtime = 0.0
        self._state_dirty = False
        self._persisted_cold = False

        self.is_soaking = False
        self.remaining_seconds = 0.0

        self.printer.register_event_handler("klippy:connect", self._handle_connect)
        self.printer.register_event_handler("klippy:ready", self._handle_ready)
        self.printer.register_event_handler("klippy:shutdown", self._handle_shutdown)
        self.printer.register_event_handler(
            "klippy:disconnect", self._handle_disconnect
        )

        gcode = self.printer.lookup_object("gcode")
        gcode.register_command(
            "QUERY_HEAT_SOAK",
            self.cmd_QUERY_HEAT_SOAK,
            desc=self.cmd_QUERY_HEAT_SOAK_help,
        )
        gcode.register_command(
            "HEAT_SOAK_WAIT",
            self.cmd_HEAT_SOAK_WAIT,
            desc=self.cmd_HEAT_SOAK_WAIT_help,
        )
        gcode.register_command(
            "RESET_HEAT_SOAK",
            self.cmd_RESET_HEAT_SOAK,
            desc=self.cmd_RESET_HEAT_SOAK_help,
        )

    def _wall_now(self, eventtime):
        wall_now = time.time()
        if self._last_eventtime is not None and self._last_wall is not None:
            dt_mono = eventtime - self._last_eventtime
            dt_wall = wall_now - self._last_wall
            jump = dt_wall - dt_mono
            if abs(jump) > NTP_JUMP_THRESHOLD:
                logging.info(
                    "heat_soak: adjusting history for %.1fs clock step", jump
                )
                self.history.shift_timestamps(jump)
        self._last_eventtime = eventtime
        self._last_wall = wall_now
        return wall_now

    def _estimated_wall(self, eventtime):
        if self._last_eventtime is not None and self._last_wall is not None:
            return self._last_wall + max(0.0, eventtime - self._last_eventtime)
        return time.time()

    def _handle_connect(self):
        pheaters = self.printer.lookup_object("heaters")
        self.heater = pheaters.lookup_heater(self.heater_name)
        self.display_status = self.printer.lookup_object("display_status", None)

    def _load_state(self, now):
        if not self.state_file or not os.path.exists(self.state_file):
            return
        try:
            with open(self.state_file, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if self.history.load_dict(data, now):
                logging.info(
                    "heat_soak: restored %d samples from %s",
                    len(self.history.samples),
                    self.state_file,
                )
        except Exception:
            logging.exception(
                "heat_soak: ignoring unreadable state file %s", self.state_file
            )

    def _handle_ready(self):
        eventtime = self.reactor.monotonic()
        now = self._wall_now(eventtime)
        self._load_state(now)
        if self.state_file and self.writer is None:
            self.writer = AtomicStateWriter(self.state_file)
        _now, temp, _target = self._record_sample(eventtime)
        first_delay = 1.0 if temp <= 0.0 else self.sample_interval
        self.sample_timer = self.reactor.register_timer(
            self._sample_event, eventtime + first_delay
        )

    def _handle_shutdown(self):
        try:
            self._record_sample(self.reactor.monotonic())
        except Exception:
            pass
        self._flush_state_async(force=True)

    def _handle_disconnect(self):
        if self.sample_timer is not None:
            self.reactor.unregister_timer(self.sample_timer)
            self.sample_timer = None
        try:
            self._record_sample(self.reactor.monotonic())
        except Exception:
            pass
        if self.writer is not None:
            payload = (
                json.dumps(self.history.to_dict(), separators=(",", ":"))
                if self._state_dirty
                else None
            )
            self.writer.flush_and_close(payload_str=payload)
            self.writer = None
            self._state_dirty = False

    def _get_heater_temp(self, eventtime):
        if self.heater is None:
            return 0.0, 0.0
        return self.heater.get_temp(eventtime)

    def _record_sample(self, eventtime):
        temp, target = self._get_heater_temp(eventtime)
        now = self._wall_now(eventtime)
        if temp <= 0.0:
            return now, temp, target
        self.history.record(now, temp)
        is_warm = temp >= self.hot_temp or target > 0.0
        if is_warm:
            self._state_dirty = True
            self._persisted_cold = False
        elif not self._persisted_cold and self.history.samples:
            self._state_dirty = True
        if (
            self._state_dirty
            and (eventtime - self._last_save_eventtime) >= self.save_interval
        ):
            self._flush_state_async(force=False, eventtime=eventtime)
            if not is_warm:
                self._persisted_cold = True
        return now, temp, target

    def _flush_state_async(self, force=False, eventtime=None):
        if self.writer is None:
            return
        if not force and not self._state_dirty:
            return
        payload = json.dumps(self.history.to_dict(), separators=(",", ":"))
        self.writer.schedule_write(payload)
        self._state_dirty = False
        if eventtime is not None:
            self._last_save_eventtime = eventtime

    def _sample_event(self, eventtime):
        self._record_sample(eventtime)
        return eventtime + self.sample_interval

    def _set_display(self, msg):
        if self.display_status is not None:
            self.display_status.message = msg

    def _reference_params(
        self, target_override=None, duration_override=None, bed_target=0.0
    ):
        if target_override is not None:
            target = float(target_override)
        elif bed_target > 0.0:
            target = float(bed_target)
        else:
            target = self.default_target
        if duration_override is not None:
            duration_min = float(duration_override)
        else:
            duration_min = self.default_duration
        return target, duration_min

    def get_status(self, eventtime):
        temp, bed_target = self._get_heater_temp(eventtime)
        now = self._estimated_wall(eventtime)
        ref_target, ref_duration_min = self._reference_params(bed_target=bed_target)
        ref_duration_sec = ref_duration_min * 60.0
        hot_sec = self.history.hot_seconds(now)
        soak_sec = self.history.soak_credit(ref_target, ref_duration_sec, now=now)
        return {
            "bed_temp": round(temp, 1),
            "hot_seconds": round(hot_sec, 1),
            "hot_minutes": round(hot_sec / 60.0, 1),
            "soak_seconds": round(soak_sec, 1),
            "soak_minutes": round(soak_sec / 60.0, 1),
            "reference_target": ref_target,
            "reference_duration": ref_duration_min,
            "is_soaking": self.is_soaking,
            "remaining_seconds": round(self.remaining_seconds, 1),
        }

    cmd_QUERY_HEAT_SOAK_help = "Report bed hot time and accumulated heat-soak credit"

    def cmd_QUERY_HEAT_SOAK(self, gcmd):
        eventtime = self.reactor.monotonic()
        now, temp, bed_target = self._record_sample(eventtime)
        target_param = gcmd.get_float("TARGET", None, minval=0.0)
        duration_param = gcmd.get_float("DURATION", None, minval=0.0)
        target, duration_min = self._reference_params(
            target_override=target_param,
            duration_override=duration_param,
            bed_target=bed_target,
        )
        duration_sec = duration_min * 60.0
        hot_min = self.history.hot_seconds(now) / 60.0
        credit_sec = self.history.soak_credit(target, duration_sec, now=now)
        remaining_sec = max(0.0, duration_sec - credit_sec)
        gcmd.respond_info(
            "Bed: %.1fC (target %.0fC) | Hot for: %.1f min | "
            "Soak for %.0fC: %.1f/%.1f min (%.1f min remaining)"
            % (
                temp,
                bed_target,
                hot_min,
                target,
                credit_sec / 60.0,
                duration_min,
                remaining_sec / 60.0,
            )
        )

    cmd_HEAT_SOAK_WAIT_help = "Wait for remaining bed heat-soak time"

    def cmd_HEAT_SOAK_WAIT(self, gcmd):
        target = gcmd.get_float("TARGET", self.default_target, minval=0.0)
        duration_min = gcmd.get_float("DURATION", self.default_duration, minval=0.0)
        force = gcmd.get_int("FORCE", 0, minval=0, maxval=1)
        duration_sec = duration_min * 60.0

        eventtime = self.reactor.monotonic()
        now, _temp, _bed_target = self._record_sample(eventtime)

        if duration_sec <= 0.0:
            gcmd.respond_info("Heat soak: 0 min requested, skipping wait")
            return

        if force:
            credit_sec = 0.0
            remaining_sec = duration_sec
            gcmd.respond_info(
                "Heat soak forced: waiting %.1f min at %.0fC" % (duration_min, target)
            )
        else:
            credit_sec = self.history.soak_credit(target, duration_sec, now=now)
            remaining_sec = max(0.0, duration_sec - credit_sec)
            if remaining_sec < 1.0:
                gcmd.respond_info(
                    "Heat soak ready for %.0fC (%.1f/%.1f min credited), skipping wait"
                    % (target, credit_sec / 60.0, duration_min)
                )
                return
            gcmd.respond_info(
                "Heat soak for %.0fC: %.1f/%.1f min credited, waiting %.1f min"
                % (target, credit_sec / 60.0, duration_min, remaining_sec / 60.0)
            )

        if self.printer.get_start_args().get("debugoutput") is not None:
            return

        end_time = eventtime + remaining_sec
        self.is_soaking = True
        self.remaining_seconds = remaining_sec
        last_display_update = -1e9
        try:
            while not self.printer.is_shutdown():
                rem = end_time - eventtime
                if rem <= 0.0:
                    break
                self.remaining_seconds = rem
                _cur_temp, cur_target = self._get_heater_temp(eventtime)
                if target > self.ambient_temp and cur_target <= 0.0:
                    gcmd.respond_info("Heat soak aborted: bed heater turned off")
                    self._set_display("Heat soak aborted")
                    return
                if (eventtime - last_display_update) >= 10.0 or rem <= 10.0:
                    self._set_display("Heat soak: %s left" % format_duration(rem))
                    last_display_update = eventtime
                step = min(1.0, rem)
                eventtime = self.reactor.pause(eventtime + step)
        finally:
            self.is_soaking = False
            self.remaining_seconds = 0.0
            self._record_sample(self.reactor.monotonic())
            self._flush_state_async(force=True)
        if not self.printer.is_shutdown():
            self._set_display("Heat soak complete")

    cmd_RESET_HEAT_SOAK_help = "Clear recorded bed heat-soak history"

    def cmd_RESET_HEAT_SOAK(self, gcmd):
        self.history.reset()
        self._state_dirty = True
        self._persisted_cold = True
        self._flush_state_async(force=True, eventtime=self.reactor.monotonic())
        gcmd.respond_info("Heat soak history reset")


def load_config(config):
    return HeatSoak(config)
