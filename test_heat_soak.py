import json
import os
import tempfile
import unittest
from unittest import mock

import heat_soak


class FakeReactor:
    def __init__(self, start=100.0):
        self.now = float(start)
        self.timers = []
        self.on_pause = None

    def monotonic(self):
        return self.now

    def register_timer(self, cb, waketime):
        timer = [cb, waketime]
        self.timers.append(timer)
        return timer

    def unregister_timer(self, timer):
        if timer in self.timers:
            self.timers.remove(timer)

    def pause(self, waketime):
        self.now = float(waketime)
        if self.on_pause is not None:
            self.on_pause(self.now)
        return self.now


class FakeHeater:
    def __init__(self, temp=25.0, target=0.0):
        self.temp = float(temp)
        self.target = float(target)

    def get_temp(self, eventtime):
        return self.temp, self.target


class FakeHeaters:
    def __init__(self, heater):
        self.heater = heater

    def lookup_heater(self, name):
        return self.heater


class FakeDisplayStatus:
    def __init__(self):
        self.message = None


class FakeGCode:
    def __init__(self):
        self.commands = {}

    def register_command(self, name, func, desc=None):
        self.commands[name] = func


class FakeGCodeCommand:
    def __init__(self, params=None):
        self.params = params or {}
        self.responses = []

    def get_float(self, name, default=None, minval=None):
        if name not in self.params:
            return default
        val = float(self.params[name])
        if minval is not None and val < minval:
            raise ValueError(name)
        return val

    def get_int(self, name, default=None, minval=None, maxval=None):
        if name not in self.params:
            return default
        val = int(self.params[name])
        if minval is not None and val < minval:
            raise ValueError(name)
        if maxval is not None and val > maxval:
            raise ValueError(name)
        return val

    def respond_info(self, msg):
        self.responses.append(msg)


class FakePrinter:
    def __init__(self, reactor, heater):
        self.reactor = reactor
        self.shutdown = False
        self.start_args = {}
        self.events = {}
        self.objects = {
            "gcode": FakeGCode(),
            "heaters": FakeHeaters(heater),
            "display_status": FakeDisplayStatus(),
        }

    def get_reactor(self):
        return self.reactor

    def get_start_args(self):
        return self.start_args

    def is_shutdown(self):
        return self.shutdown

    def lookup_object(self, name, default=None):
        return self.objects.get(name, default)

    def register_event_handler(self, event, cb):
        self.events.setdefault(event, []).append(cb)

    def send_event(self, event):
        for cb in self.events.get(event, []):
            cb()


class FakeConfig:
    def __init__(self, printer, values=None):
        self.printer = printer
        self.values = values or {}

    def get_printer(self):
        return self.printer

    def get(self, name, default=None):
        return self.values.get(name, default)

    def getfloat(self, name, default=None, minval=None, above=None):
        return float(self.values.get(name, default))


class TestSoakHistory(unittest.TestCase):
    def _feed(self, history, start_ts, duration_sec, temp, step=5.0):
        t = start_ts
        end = start_ts + duration_sec
        while t <= end:
            history.record(t, temp)
            t += step
        return end

    def test_preheat_full_soak_skips_wait(self):
        h = heat_soak.SoakHistory()
        t = self._feed(h, 1000.0, 600.0, 110.0)
        self.assertAlmostEqual(h.soak_credit(110.0, 600.0, now=t), 600.0, places=1)
        self.assertAlmostEqual(h.hot_seconds(t), 600.0, places=1)

    def test_preheat_partial_time_at_target(self):
        h = heat_soak.SoakHistory()
        t = self._feed(h, 1000.0, 420.0, 110.0)  # 7 min at 110C
        credit = h.soak_credit(110.0, 600.0, now=t)
        self.assertAlmostEqual(credit, 420.0, places=1)
        self.assertAlmostEqual(600.0 - credit, 180.0, places=1)  # 3 min remaining

    def test_preheat_100c_for_110c_leaves_about_two_minutes(self):
        h = heat_soak.SoakHistory()
        t = self._feed(h, 1000.0, 900.0, 100.0)  # 15 min at 100C
        credit = h.soak_credit(110.0, 600.0, now=t)
        remaining = 600.0 - credit
        # ratio = 75/85 = 0.882 -> cap = 600 * 0.7785 = 467s -> ~133s (~2.2 min) left
        self.assertGreater(remaining, 110.0)
        self.assertLess(remaining, 150.0)

    def test_pla_60c_gives_zero_credit_for_abs_110c(self):
        h = heat_soak.SoakHistory()
        t = self._feed(h, 1000.0, 3600.0, 60.0)  # 1 hour PLA at 60C
        self.assertEqual(h.soak_credit(110.0, 600.0, now=t), 0.0)
        # But full credit for 60C PLA (2 min soak)
        self.assertAlmostEqual(h.soak_credit(60.0, 120.0, now=t), 120.0, places=1)

    def test_abs_gives_full_credit_for_pla(self):
        h = heat_soak.SoakHistory()
        t = self._feed(h, 1000.0, 600.0, 110.0)
        self.assertAlmostEqual(h.soak_credit(60.0, 120.0, now=t), 120.0, places=1)

    def test_cooling_decay_3_to_1_while_warm_and_faster_at_ambient(self):
        h = heat_soak.SoakHistory()
        t = self._feed(h, 1000.0, 600.0, 110.0)
        # 6 min cooling while bed is warm (65C) -> loses 2 min credit
        t = self._feed(h, t + 5.0, 355.0, 65.0)
        credit = h.soak_credit(110.0, 600.0, now=t)
        self.assertAlmostEqual(credit, 480.0, delta=5.0)
        # Another 24 min warm cooling -> reaches 0
        t = self._feed(h, t + 5.0, 1435.0, 45.0)
        self.assertAlmostEqual(h.soak_credit(110.0, 600.0, now=t), 0.0, delta=5.0)

        # Cooling straight to ambient 25C clears faster (1:1)
        h2 = heat_soak.SoakHistory()
        t2 = self._feed(h2, 1000.0, 600.0, 110.0)
        t2 = self._feed(h2, t2 + 5.0, 600.0, 25.0)
        self.assertEqual(h2.soak_credit(110.0, 600.0, now=t2), 0.0)

    def test_zero_target_gives_full_credit(self):
        h = heat_soak.SoakHistory()
        h.record(1000.0, 25.0)
        self.assertEqual(h.soak_credit(0.0, 120.0, now=1000.0), 120.0)

    def test_persist_short_restart_preserves_credit_and_hot_since(self):
        h = heat_soak.SoakHistory()
        t = self._feed(h, 1000.0, 600.0, 110.0)
        saved = h.to_dict()

        h2 = heat_soak.SoakHistory()
        restart_now = t + 15.0  # 15s FIRMWARE_RESTART
        self.assertTrue(h2.load_dict(saved, now=restart_now))
        h2.record(restart_now, 108.5)
        self.assertAlmostEqual(h2.soak_credit(110.0, 600.0, now=restart_now), 600.0, places=1)
        self.assertAlmostEqual(h2.hot_seconds(restart_now), 615.0, places=1)

    def test_persist_long_cold_downtime_clears_credit(self):
        h = heat_soak.SoakHistory()
        t = self._feed(h, 1000.0, 600.0, 110.0)
        saved = h.to_dict()

        h2 = heat_soak.SoakHistory()
        boot_now = t + 1200.0  # 20 min off, now bed is 25C
        self.assertTrue(h2.load_dict(saved, now=boot_now))
        h2.record(boot_now, 25.0)
        self.assertEqual(h2.soak_credit(110.0, 600.0, now=boot_now), 0.0)
        self.assertEqual(h2.hot_seconds(boot_now), 0.0)

    def test_load_dict_rejects_corrupt_or_future_timestamps(self):
        h = heat_soak.SoakHistory()
        self.assertFalse(h.load_dict({"version": 99, "samples": []}, now=1000.0))
        self.assertFalse(
            h.load_dict(
                {"version": 1, "samples": [[999999.0, 110.0]]},
                now=1000.0,
            )
        )

    def test_backward_clock_step_preserves_intervals(self):
        h = heat_soak.SoakHistory()
        h.record(1000.0, 110.0)
        h.record(1300.0, 110.0)  # 5 min
        # Clock jumps backward by 100s
        h.record(1200.0, 110.0)
        h.record(1500.0, 110.0)  # +5 min
        self.assertAlmostEqual(h.soak_credit(110.0, 600.0, now=1500.0), 600.0, places=1)


class TestHeatSoakKlipperIntegration(unittest.TestCase):
    def _make_plugin(self, tmpdir, temp=25.0, target=0.0):
        state_path = os.path.join(tmpdir, "state.json")
        reactor = FakeReactor(start=100.0)
        heater = FakeHeater(temp=temp, target=target)
        printer = FakePrinter(reactor, heater)
        config = FakeConfig(
            printer,
            {
                "state_file": state_path,
                "save_interval": 10.0,
            },
        )
        plugin = heat_soak.load_config(config)
        printer.send_event("klippy:connect")
        printer.send_event("klippy:ready")
        return plugin, reactor, heater, printer, state_path

    def test_wait_skips_when_preheated_and_force_overrides(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            now = [10000.0]
            with mock.patch.object(heat_soak.time, "time", side_effect=lambda: now[0]):
                plugin, reactor, heater, printer, _path = self._make_plugin(
                    tmpdir, temp=110.0, target=110.0
                )
                # Simulate 10 min of preheating
                for _ in range(120):
                    reactor.now += 5.0
                    now[0] += 5.0
                    plugin._sample_event(reactor.now)

                gcmd = FakeGCodeCommand({"TARGET": 110, "DURATION": 10})
                start_t = reactor.now
                plugin.cmd_HEAT_SOAK_WAIT(gcmd)
                self.assertEqual(reactor.now, start_t)
                self.assertIn("skipping wait", gcmd.responses[0])

                # FORCE=1 waits full 1 min
                gcmd_force = FakeGCodeCommand({"TARGET": 110, "DURATION": 1, "FORCE": 1})
                plugin.cmd_HEAT_SOAK_WAIT(gcmd_force)
                self.assertAlmostEqual(reactor.now - start_t, 60.0, places=1)
                self.assertEqual(
                    printer.objects["display_status"].message,
                    "Heat soak complete",
                )
                printer.send_event("klippy:disconnect")

    def test_wait_aborts_if_bed_turned_off(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            now = [10000.0]
            with mock.patch.object(heat_soak.time, "time", side_effect=lambda: now[0]):
                plugin, reactor, heater, printer, _path = self._make_plugin(
                    tmpdir, temp=110.0, target=110.0
                )

                def cut_heater(t):
                    now[0] += 1.0
                    if t >= 103.0:
                        heater.target = 0.0

                reactor.on_pause = cut_heater
                gcmd = FakeGCodeCommand({"TARGET": 110, "DURATION": 5})
                plugin.cmd_HEAT_SOAK_WAIT(gcmd)
                self.assertLess(reactor.now, 110.0)
                self.assertTrue(
                    any("aborted" in r for r in gcmd.responses), gcmd.responses
                )
                self.assertFalse(plugin.is_soaking)
                printer.send_event("klippy:disconnect")

    def test_disk_persistence_across_restart_and_reset(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            now = [20000.0]
            with mock.patch.object(heat_soak.time, "time", side_effect=lambda: now[0]):
                plugin, reactor, heater, printer, state_path = self._make_plugin(
                    tmpdir, temp=110.0, target=110.0
                )
                for _ in range(120):
                    reactor.now += 5.0
                    now[0] += 5.0
                    plugin._sample_event(reactor.now)
                printer.send_event("klippy:disconnect")
                self.assertTrue(os.path.exists(state_path))

                # Restart 10s later with bed still at 109C
                now[0] += 10.0
                plugin2, reactor2, _h2, printer2, _p2 = self._make_plugin(
                    tmpdir, temp=109.0, target=110.0
                )
                status = plugin2.get_status(reactor2.now)
                self.assertGreaterEqual(status["soak_minutes"], 9.9)
                self.assertGreaterEqual(status["hot_minutes"], 10.0)

                qcmd = FakeGCodeCommand()
                plugin2.cmd_QUERY_HEAT_SOAK(qcmd)
                self.assertIn("Hot for:", qcmd.responses[0])
                self.assertIn("0.0 min remaining", qcmd.responses[0])

                rcmd = FakeGCodeCommand()
                plugin2.cmd_RESET_HEAT_SOAK(rcmd)
                self.assertEqual(plugin2.get_status(reactor2.now)["soak_seconds"], 0.0)
                printer2.send_event("klippy:disconnect")

    def test_corrupt_state_file_does_not_crash_startup(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = os.path.join(tmpdir, "state.json")
            with open(state_path, "w", encoding="utf-8") as fh:
                fh.write("{not valid json")
            plugin, reactor, _h, printer, _p = self._make_plugin(tmpdir)
            self.assertEqual(plugin.get_status(reactor.now)["soak_seconds"], 0.0)
            printer.send_event("klippy:disconnect")


if __name__ == "__main__":
    unittest.main()
