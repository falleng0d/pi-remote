import io
import json
import logging
import threading
import unittest

import execute
from input_backend import UsbGadgetBackend
from input_backend import KarabinerBackend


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
        self.assertEqual(captured['args'], ('/dev/null', (1, 2, 253, 4, 251)))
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


if __name__ == '__main__':
    unittest.main()
