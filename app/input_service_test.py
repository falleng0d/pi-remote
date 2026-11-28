import logging
import struct
import threading
import types
import unittest
from typing import Any
from typing import cast
from unittest.mock import patch

import execute
import input_service
from button import Button
from input_backend import InputBackend
from input_backend import KarabinerBackend
from input_backend import UsbGadgetBackend
from input_service import HidMouseService
from key import ButtonActionType


class Config:
    cursor_speed = 1.0
    key_press_interval = 0


class Backend:
    def __init__(self):
        self.reports = []

    def send_mouse_report(self, buttons, x, y, vertical_wheel, horizontal_wheel):
        self.reports.append((buttons, x, y, vertical_wheel, horizontal_wheel))


class FakeBackend(InputBackend):
    max_wheel_value = 32767

    def __init__(self):
        self.units = (1, 1)
        self.reports = []

    def scroll_units_per_notch(self) -> tuple[int, int]:
        return self.units

    def send_mouse_report(self, buttons, x, y, vertical_wheel, horizontal_wheel):
        self.reports.append((buttons, x, y, vertical_wheel, horizontal_wheel))


class HidMouseServiceTest(unittest.TestCase):
    def test_mouse_press_sends_down_then_up(self):
        backend = Backend()
        service = HidMouseService(
            cast(Any, Config()),
            cast(Any, backend),
            logging.getLogger(__name__),
        )

        service.send_button_state(Button.LEFT, ButtonActionType.PRESS)

        self.assertEqual(
            backend.reports,
            [
                (1, 0, 0, 0, 0),
                (0, 0, 0, 0, 0),
            ],
        )


class HidMouseServiceScrollTest(unittest.TestCase):

    def setUp(self):
        self.config = types.SimpleNamespace(
            scroll_speed=1.0,
            scroll_acceleration=0.0,
            cursor_speed=1.0,
            cursor_acceleration=1.0,
        )
        self.backend = FakeBackend()
        self.service = HidMouseService(
            config_service=cast(Any, self.config),
            backend=self.backend,
            logger=logging.getLogger(__name__),
        )

    def reports(self) -> list[tuple[int, ...]]:
        return self.backend.reports

    def test_movement_uses_existing_scaling(self):
        self.service.send_movement(1.0, -1.0)

        self.assertEqual([(0, 5, -5, 0, 0)], self.reports())

    def test_scroll_down_sends_negative_wheel_and_right_sends_positive_pan(self):
        self.service.send_scroll(40.0, 40.0)

        self.assertEqual([(0, 0, 0, -1, 1)], self.reports())

    def test_scroll_accumulates_remainder_at_1x(self):
        self.service.send_scroll(0.0, 20.0)
        self.assertEqual([], self.reports())

        self.service.send_scroll(0.0, 20.0)
        self.assertEqual([(0, 0, 0, -1, 0)], self.reports())

    def test_scroll_ignores_float_noise_in_remainder(self):
        for _ in range(10):
            self.service.send_scroll(0.0, 4.0)
        self.assertEqual([(0, 0, 0, -1, 0)], self.reports())

        self.service.send_scroll(0.0, -40.0)
        self.assertEqual([(0, 0, 0, -1, 0), (0, 0, 0, 1, 0)], self.reports())

    def test_scroll_accumulates_negative_remainder(self):
        self.service.send_scroll(-30.0, -30.0)
        self.assertEqual([], self.reports())

        self.service.send_scroll(-30.0, -30.0)
        self.assertEqual([(0, 0, 0, 1, -1)], self.reports())

    def test_scroll_applies_scroll_speed(self):
        self.config.scroll_speed = 2.0

        self.service.send_scroll(0.0, 20.0)

        self.assertEqual([(0, 0, 0, -1, 0)], self.reports())

    def test_scroll_at_120x_sends_hi_res_units(self):
        self.backend.units = (120, 120)

        self.service.send_scroll(0.0, 1.0)

        self.assertEqual([(0, 0, 0, -3, 0)], self.reports())

    def test_scroll_accumulates_remainder_at_120x(self):
        self.backend.units = (120, 120)

        for _ in range(3):
            self.service.send_scroll(0.1, 0.0)
        self.assertEqual([], self.reports())

        self.service.send_scroll(0.1, 0.0)
        self.assertEqual([(0, 0, 0, 0, 1)], self.reports())

    def test_scroll_units_apply_per_axis(self):
        self.backend.units = (120, 1)

        self.service.send_scroll(40.0, 40.0)

        self.assertEqual([(0, 0, 0, -120, 1)], self.reports())

    def test_scroll_without_acceleration_is_linear(self):
        self.backend.units = (120, 120)

        self.service.send_scroll(0.0, 20.0)
        self.service.send_scroll(0.0, 40.0)

        self.assertEqual([(0, 0, 0, -60, 0), (0, 0, 0, -120, 0)], self.reports())

    def test_scroll_acceleration_gain_grows_with_drag_length(self):
        self.config.scroll_acceleration = 1.0
        self.backend.units = (120, 120)

        self.service.send_scroll(0.0, 20.0)

        self.assertEqual([(0, 0, 0, -180, 0)], self.reports())

    def test_scroll_acceleration_uses_same_gain_on_both_axes(self):
        self.config.scroll_acceleration = 1.0
        self.backend.units = (120, 120)

        self.service.send_scroll(6.0, 8.0)

        self.assertEqual([(0, 0, 0, -48, 36)], self.reports())

    def test_scroll_acceleration_combines_with_scroll_speed(self):
        self.config.scroll_acceleration = 0.5
        self.config.scroll_speed = 2.0
        self.backend.units = (120, 120)

        self.service.send_scroll(0.0, -20.0)

        self.assertEqual([(0, 0, 0, 240, 0)], self.reports())

    def test_scroll_clamps_to_backend_max_wheel_value(self):
        self.backend.units = (120, 120)

        self.service.send_scroll(-20000.0, 20000.0)

        self.assertEqual([(0, 0, 0, -32767, -32767)], self.reports())

    def test_scroll_keeps_button_state(self):
        self.service.send_button_state(Button.LEFT, ButtonActionType.DOWN)
        self.backend.reports.clear()

        self.service.send_scroll(0.0, 40.0)

        self.assertEqual([(1, 0, 0, -1, 0)], self.reports())

    def test_switching_to_120x_clears_remainders(self):
        self.service.send_scroll(0.0, 30.0)
        self.backend.units = (120, 120)

        self.service.send_scroll(0.0, 0.1)

        self.assertEqual([], self.reports())

    def test_switching_to_1x_clears_remainders(self):
        self.backend.units = (120, 120)
        self.service.send_scroll(0.0, 0.25)
        self.backend.units = (1, 1)

        self.service.send_scroll(0.0, 10.0)

        self.assertEqual([], self.reports())


class UsbGadgetScrollTest(unittest.TestCase):

    def setUp(self):
        self.backend = UsbGadgetBackend(
            keyboard_path='/dev/null',
            mouse_path='/dev/hidg1',
            media_path='/dev/null',
            logger=logging.getLogger(__name__),
        )
        self.service = HidMouseService(
            config_service=cast(Any, types.SimpleNamespace(
                scroll_speed=1.0, scroll_acceleration=0.0, cursor_speed=1.0
            )),
            backend=self.backend,
            logger=logging.getLogger(__name__),
        )
        self.reports = []
        patcher = patch.object(
            execute,
            'with_timeout_t',
            lambda function, args, timeout_in_seconds: self.reports.append(
                struct.unpack('<BBbbhh', args[1])
            ),
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_scroll_down_at_1x_sends_one_negative_wheel_notch(self):
        self.service.send_scroll(-40.0, 40.0)

        self.assertEqual([(1, 0, 0, 0, -1, -1)], self.reports)

    def test_host_enabled_multiplier_sends_hi_res_units(self):
        self.backend.handle_feature_report(bytes([0x02, 0x05]))

        self.service.send_scroll(0.0, 1.0)

        self.assertEqual([(1, 0, 0, 0, -3, 0)], self.reports)

    def test_multiplier_reset_returns_to_whole_notches(self):
        self.backend.handle_feature_report(bytes([0x02, 0x05]))
        self.service.send_scroll(0.0, 1.0)
        self.backend.reset_resolution_multipliers()

        self.service.send_scroll(0.0, 40.0)

        self.assertEqual([(1, 0, 0, 0, -3, 0), (1, 0, 0, 0, -1, 0)], self.reports)


class KarabinerScrollTest(unittest.TestCase):

    def setUp(self):
        backend = KarabinerBackend.__new__(KarabinerBackend)
        backend._device_hash = 0
        backend._lock = threading.RLock()
        backend._mouse_buttons = 0
        self.sent = []
        backend._send = self.sent.append
        self.config = types.SimpleNamespace(
            scroll_speed=1.0, scroll_acceleration=0.0, cursor_speed=1.0
        )
        self.service = HidMouseService(
            config_service=cast(Any, self.config),
            backend=backend,
            logger=logging.getLogger(__name__),
        )

    def wheels(self) -> list[tuple[int, int]]:
        return [
            (message['vertical_wheel'], message['horizontal_wheel'])
            for message in self.sent
        ]

    def test_scroll_emits_whole_notches(self):
        self.service.send_scroll(0.0, 1.0)
        self.assertEqual([], self.sent)

        self.service.send_scroll(60.0, 39.0)

        self.assertEqual([(-1, 1)], self.wheels())

    def test_scroll_clamps_to_int8(self):
        self.config.scroll_speed = 50.0

        self.service.send_scroll(-1000.0, 1000.0)

        self.assertEqual([(-127, -127)], self.wheels())


class InputServiceTest(unittest.TestCase):
    def test_scroll_mouse_forwards_pixels(self):
        mouse = types.SimpleNamespace(scrolls=[])
        mouse.send_scroll = lambda x, y: mouse.scrolls.append((x, y))
        keyboard = types.SimpleNamespace(unpress_all_keys=lambda: None)
        service = input_service.InputService(
            hid_service=cast(Any, keyboard),
            mouse_service=cast(Any, mouse),
            config_service=cast(Any, Config()),
            logger=logging.getLogger(__name__),
        )

        service.scroll_mouse(1.5, -2.25)

        self.assertEqual([(1.5, -2.25)], mouse.scrolls)


if __name__ == '__main__':
    unittest.main()
