import io
import json
import logging
import os
import struct
import tempfile
import threading
import unittest
from unittest.mock import patch

import execute
import input_backend
from input_backend import KarabinerBackend
from input_backend import UsbGadgetBackend


class FakePipe:
    def __init__(self):
        self.lines: list[str] = []
        self.broken = False
        self.closed = False

    def write(self, data):
        if self.broken:
            raise BrokenPipeError()
        self.lines.append(data)

    def flush(self):
        pass

    def close(self):
        self.closed = True


class FakeProcess:
    def __init__(self, returncode=None, stderr=''):
        self.stdin = FakePipe()
        self.stderr = io.StringIO(stderr)
        self._returncode = returncode
        self.terminated = False
        self.killed = False

    def poll(self):
        return self._returncode

    def terminate(self):
        self.terminated = True

    def wait(self, timeout=None):
        return 0

    def kill(self):
        self.killed = True


def _bare_karabiner_backend(spawn):
    backend = KarabinerBackend.__new__(KarabinerBackend)
    backend._logger = logging.getLogger(__name__)
    backend._device_hash = 0
    backend._lock = threading.RLock()
    backend._keys_down = set()
    backend._modifiers_down = 0
    backend._consumer_down = 0
    backend._mouse_buttons = 0
    backend._closed = False
    backend._helper_command = 'unused'
    backend._spawn = spawn
    backend._process = spawn()
    return backend


class KarabinerBackendTest(unittest.TestCase):
    def test_usb_gadget_consumer_report_is_little_endian_16_bit_usage(self):
        backend = UsbGadgetBackend.__new__(UsbGadgetBackend)
        backend.media_path = '/dev/null'
        backend._logger = logging.getLogger(__name__)
        writes = []

        def write_to_hid(hid_path, buffer):
            writes.append((hid_path, buffer))

        backend._write_to_hid = write_to_hid

        backend.send_consumer_report(0x0224)

        self.assertEqual(writes, [('/dev/null', (0x24, 0x02))])

    def test_usb_mouse_report_uses_short_timeout(self):
        backend = UsbGadgetBackend.__new__(UsbGadgetBackend)
        backend.mouse_path = '/dev/null'
        backend._logger = logging.getLogger(__name__)
        captured = {}

        original_with_timeout = execute.with_timeout_t
        execute.with_timeout_t = lambda function, args, timeout_in_seconds: captured.update(
            function=function,
            args=args,
            timeout_in_seconds=timeout_in_seconds,
        )
        try:
            backend.send_mouse_report(1, 2, -3, 4, -5)
        finally:
            execute.with_timeout_t = original_with_timeout

        self.assertIs(captured['function'].__self__, backend)
        self.assertIs(captured['function'].__func__, UsbGadgetBackend._write_to_hid)
        self.assertEqual(
            captured['args'],
            ('/dev/null', bytes([0x01, 0x01, 0x02, 0xFD, 0x04, 0x00, 0xFB, 0xFF])),
        )
        self.assertEqual(captured['timeout_in_seconds'], 0.005)

    def test_keyboard_report_sends_state_transitions(self):
        backend = KarabinerBackend.__new__(KarabinerBackend)
        backend._device_hash = 0
        backend._lock = threading.RLock()
        backend._keys_down = set()
        backend._modifiers_down = 0
        backend._consumer_down = 0
        backend._mouse_buttons = 0

        sent = []

        def send(message: dict[str, object]) -> None:
            sent.append(message)

        backend._send = send

        backend.send_keyboard_report(1, (4, 0, 0, 0, 0, 0))
        backend.send_keyboard_report(0, (0, 0, 0, 0, 0, 0))

        self.assertEqual(
            sent,
            [
                {'type': 'key', 'page': 7, 'code': 224, 'value': 1, 'device_hash': 0},
                {'type': 'key', 'page': 7, 'code': 4, 'value': 1, 'device_hash': 0},
                {'type': 'key', 'page': 7, 'code': 224, 'value': 0, 'device_hash': 0},
                {'type': 'key', 'page': 7, 'code': 4, 'value': 0, 'device_hash': 0},
            ],
        )

    def test_send_restarts_helper_and_replays_held_state(self):
        processes: list[FakeProcess] = []

        def spawn():
            process = FakeProcess()
            processes.append(process)
            return process

        backend = _bare_karabiner_backend(spawn)

        # Press a modifier and a key so there is state to replay.
        backend.send_keyboard_report(0x02, (4, 0, 0, 0, 0, 0))
        self.assertEqual(len(processes), 1)

        # The helper's pipe breaks (helper died, e.g. gave up on ENOBUFS).
        processes[0].stdin.broken = True

        # Next event must restart the helper, replay held state, then deliver it.
        backend.send_keyboard_report(0x02, (4, 5, 0, 0, 0, 0))

        self.assertEqual(len(processes), 2)
        self.assertTrue(processes[0].terminated)

        replayed = [json.loads(line) for line in processes[1].stdin.lines]
        # Replayed: right-shift modifier (0xE1) down, key 4 down; then the new key 5 down.
        self.assertIn({'type': 'key', 'page': 7, 'code': 0xE1, 'value': 1, 'device_hash': 0}, replayed)
        self.assertIn({'type': 'key', 'page': 7, 'code': 4, 'value': 1, 'device_hash': 0}, replayed)
        self.assertEqual(replayed[-1], {'type': 'key', 'page': 7, 'code': 5, 'value': 1, 'device_hash': 0})

    def test_send_raises_with_helper_stderr_when_restart_also_fails(self):
        def spawn():
            return FakeProcess(returncode=1, stderr='socket missing')

        backend = _bare_karabiner_backend(spawn)

        with self.assertRaisesRegex(RuntimeError, 'socket missing'):
            backend._send({'type': 'key'})

    def test_send_restarts_helper_and_replays_held_button_state(self):
        processes: list[FakeProcess] = []

        def spawn():
            process = FakeProcess()
            processes.append(process)
            return process

        backend = _bare_karabiner_backend(spawn)
        backend.send_mouse_report(1, 8, -4, 0, 0)
        processes[0].stdin.broken = True

        backend.send_mouse_report(1, 2, 3, 0, 0)

        replayed = [json.loads(line) for line in processes[1].stdin.lines]
        self.assertEqual(
            replayed[0],
            {
                'type': 'mouse',
                'buttons': 1,
                'x': 0,
                'y': 0,
                'vertical_wheel': 0,
                'horizontal_wheel': 0,
                'device_hash': 0,
            },
        )
        self.assertEqual(
            replayed[-1],
            {
                'type': 'mouse',
                'buttons': 1,
                'x': 2,
                'y': 3,
                'vertical_wheel': 0,
                'horizontal_wheel': 0,
                'device_hash': 0,
            },
        )

    def test_restart_replays_the_desired_keyboard_state_after_partial_delivery(self):
        processes: list[FakeProcess] = []

        def spawn():
            process = FakeProcess()
            processes.append(process)
            return process

        backend = _bare_karabiner_backend(spawn)
        backend.send_keyboard_report(0, (4, 0, 0, 0, 0, 0))

        original_write = processes[0].stdin.write
        writes_remaining = 1

        def write(data):
            nonlocal writes_remaining
            if writes_remaining == 0:
                raise BrokenPipeError()
            writes_remaining -= 1
            original_write(data)

        processes[0].stdin.write = write
        backend.send_keyboard_report(0, (5, 0, 0, 0, 0, 0))

        replayed = [json.loads(line) for line in processes[1].stdin.lines]
        self.assertNotIn(
            {'type': 'key', 'page': 7, 'code': 4, 'value': 1, 'device_hash': 0},
            replayed,
        )
        self.assertEqual(
            replayed[0],
            {'type': 'key', 'page': 7, 'code': 5, 'value': 1, 'device_hash': 0},
        )

    def test_scrolls_in_whole_int8_notches(self):
        backend = KarabinerBackend.__new__(KarabinerBackend)

        self.assertEqual((1, 1), backend.scroll_units_per_notch())
        self.assertEqual(127, backend.max_wheel_value)


def _unpack(report: bytes) -> tuple[int, ...]:
    return struct.unpack('<BBbbhh', report)


class BuildMouseReportTest(unittest.TestCase):

    def test_layout_is_id_buttons_xy_then_little_endian_wheel_and_pan(self):
        report = input_backend.build_mouse_report(0x01, x=5, y=-3, wheel=-2, pan=300)

        self.assertEqual(
            bytes([0x01, 0x01, 0x05, 0xFD, 0xFE, 0xFF, 0x2C, 0x01]), report
        )

    def test_clamps_to_descriptor_ranges(self):
        report = input_backend.build_mouse_report(
            0, x=500, y=-500, wheel=40000, pan=-40000
        )

        self.assertEqual((1, 0, 127, -127, 32767, -32767), _unpack(report))


class DecodeResolutionMultipliersTest(unittest.TestCase):

    def test_any_enabled_field_enables_both_axes(self):
        decode = input_backend.decode_resolution_multipliers
        self.assertEqual((True, True), decode(bytes([0x02, 0x05])))
        self.assertEqual((True, True), decode(bytes([0x02, 0x01])))
        self.assertEqual((True, True), decode(bytes([0x02, 0x04])))
        self.assertEqual((False, False), decode(bytes([0x02, 0x00])))
        self.assertEqual((False, False), decode(bytes([0x02, 0xF0])))

    def test_rejects_other_payloads(self):
        decode = input_backend.decode_resolution_multipliers
        self.assertIsNone(decode(bytes([0x01, 0x05])))
        self.assertIsNone(decode(bytes([0x02])))
        self.assertIsNone(decode(b''))


def _usb_backend(mouse_path: str = '/dev/hidg1') -> UsbGadgetBackend:
    return UsbGadgetBackend(
        keyboard_path='/dev/null',
        mouse_path=mouse_path,
        media_path='/dev/null',
        logger=logging.getLogger(__name__),
    )


class UsbGadgetResolutionMultiplierTest(unittest.TestCase):

    def setUp(self):
        self.backend = _usb_backend()

    def test_starts_at_1x_with_int16_wheel(self):
        self.assertEqual((1, 1), self.backend.scroll_units_per_notch())
        self.assertEqual(32767, self.backend.max_wheel_value)

    def test_feature_report_sets_multipliers(self):
        self.backend.handle_feature_report(bytes([0x02, 0x05]))

        self.assertEqual((True, True), self.backend.resolution_multipliers)
        self.assertEqual((120, 120), self.backend.scroll_units_per_notch())

    def test_multipliers_apply_per_axis(self):
        self.backend.set_resolution_multipliers(True, False)

        self.assertEqual((120, 1), self.backend.scroll_units_per_notch())

    def test_unknown_payload_is_ignored(self):
        self.backend.handle_feature_report(bytes([0x02, 0x01]))

        self.backend.handle_feature_report(bytes([0x07, 0x00]))

        self.assertEqual((True, True), self.backend.resolution_multipliers)

    def test_reset_returns_to_1x(self):
        self.backend.handle_feature_report(bytes([0x02, 0x05]))

        self.backend.reset_resolution_multipliers()

        self.assertEqual((False, False), self.backend.resolution_multipliers)
        self.assertEqual((1, 1), self.backend.scroll_units_per_notch())

    def test_start_skips_null_device(self):
        backend = _usb_backend(mouse_path='/dev/null')

        with patch.object(input_backend.threading, 'Thread') as thread:
            backend.start()

        thread.assert_not_called()

    def test_start_launches_host_listeners(self):
        with patch.object(input_backend.threading, 'Thread') as thread:
            self.backend.start()

        self.assertEqual(
            ['mouse-feature-reader', 'usb-link-watcher', 'usb-host-reconnect'],
            [call.kwargs['name'] for call in thread.call_args_list],
        )


class UsbLinkStateTest(unittest.TestCase):

    def _state_file(self, directory: str, name: str, state: str) -> str:
        path = os.path.join(directory, name)
        with open(path, 'w') as state_file:
            state_file.write(state + '\n')
        return path

    def test_configured_state(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self._state_file(directory, 'state', 'configured')
            self.assertTrue(input_backend._is_usb_link_configured([path]))

    def test_other_states_are_not_configured(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = [
                self._state_file(directory, 'a', 'not attached'),
                self._state_file(directory, 'b', 'suspended'),
            ]
            self.assertFalse(input_backend._is_usb_link_configured(paths))


class ReconnectUsbHostTest(unittest.TestCase):

    def _run(self, state: str) -> list[str]:
        with tempfile.TemporaryDirectory() as directory:
            state_path = os.path.join(directory, 'state')
            with open(state_path, 'w') as state_file:
                state_file.write(state + '\n')
            written = []
            with patch.object(input_backend, 'UDC_STATE_GLOB', state_path), \
                    patch.object(input_backend, 'UDC_SOFT_CONNECT_GLOB', state_path), \
                    patch.object(input_backend, '_RECONNECT_DELAY_SECONDS', 0), \
                    patch.object(input_backend, '_write_soft_connect',
                                 lambda _paths, command: written.append(command)):
                _usb_backend()._reconnect_usb_host()
            return written

    def test_reconnects_a_configured_link(self):
        self.assertEqual(['disconnect', 'connect'], self._run('configured'))

    def test_leaves_a_link_that_is_not_configured(self):
        self.assertEqual([], self._run('not attached'))


if __name__ == '__main__':
    unittest.main()
