import json
import logging
import multiprocessing
import shlex
import subprocess
import threading
from typing import NoReturn
from collections.abc import Iterable

import execute


KEYBOARD_PAGE = 0x07
CONSUMER_PAGE = 0x0C

_hid_lock = multiprocessing.Lock()


class InputBackend:
    def send_keyboard_report(self, modifiers: int, keys: tuple[int, ...]) -> None:
        raise NotImplementedError

    def send_consumer_report(self, usage: int) -> None:
        raise NotImplementedError

    def send_mouse_report(
        self,
        buttons: int,
        x: int,
        y: int,
        vertical_wheel: int,
        horizontal_wheel: int,
    ) -> None:
        raise NotImplementedError

    def close(self) -> None:
        raise NotImplementedError


class UsbGadgetBackend(InputBackend):
    def __init__(
        self,
        keyboard_path: str,
        mouse_path: str,
        media_path: str,
        logger: logging.Logger,
    ):
        self.keyboard_path = keyboard_path
        self.mouse_path = mouse_path
        self.media_path = media_path
        self._logger = logger

    def _write_to_hid(self, hid_path: str, buffer: Iterable[int]) -> None:
        if self._logger.getEffectiveLevel() == logging.DEBUG:
            self._logger.debug(
                'writing to HID interface %s: %s',
                hid_path,
                ' '.join([f'{x:#04x}' for x in buffer]),
            )

        try:
            with _hid_lock:
                with open(hid_path, 'ab+') as hid_handle:
                    hid_handle.write(bytearray(buffer))
        except BlockingIOError:
            self._logger.error(
                'Failed to write to HID interface: %s. Is USB cable connected?', hid_path
            )

    def send_keyboard_report(self, modifiers: int, keys: tuple[int, ...]) -> None:
        self._write_to_hid(self.keyboard_path, (modifiers, 0, *keys))

    def send_consumer_report(self, usage: int) -> None:
        self._write_to_hid(self.media_path, (usage & 0xFF, usage >> 8))

    def send_mouse_report(
        self,
        buttons: int,
        x: int,
        y: int,
        vertical_wheel: int,
        horizontal_wheel: int,
    ) -> None:
        execute.with_timeout_t(
            self._write_to_hid,
            args=(
                self.mouse_path,
                (
                    buttons,
                    x & 0xFF,
                    y & 0xFF,
                    vertical_wheel & 0xFF,
                    horizontal_wheel & 0xFF,
                ),
            ),
            timeout_in_seconds=0.005,
        )

    def close(self) -> None:
        pass


class KarabinerBackend(InputBackend):
    def __init__(
        self,
        helper_command: str,
        logger: logging.Logger,
        device_hash: int = 0,
    ):
        if not helper_command:
            raise ValueError('karabiner_helper_command must be set')

        self._logger = logger
        self._helper_command = helper_command
        self._device_hash = device_hash
        # gRPC serves requests from a thread pool; serialize all helper access so
        # concurrent key/mouse events cannot interleave writes or races a restart.
        self._lock = threading.RLock()
        self._keys_down: set[int] = set()
        self._modifiers_down = 0
        self._consumer_down = 0
        self._mouse_buttons = 0
        self._closed = False
        self._process = self._spawn()

    def _spawn(self) -> subprocess.Popen:
        return subprocess.Popen(
            shlex.split(self._helper_command),
            stdin=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

    def _send(self, message: dict[str, object]) -> None:
        with self._lock:
            if self._closed:
                raise RuntimeError('Karabiner backend is closed')
            try:
                self._write_message(message)
            except RuntimeError as first_error:
                # The helper died (e.g. it gave up after persistent ENOBUFS).
                # Restart it, replay currently-held state, then retry once.
                self._logger.warning(
                    'Karabiner helper failed (%s); restarting and replaying state', first_error
                )
                self._restart()
                self._write_message(message)

    def _write_message(self, message: dict[str, object]) -> None:
        stdin = self._process.stdin
        if stdin is None or self._process.poll() is not None:
            self._raise_helper_not_running()

        try:
            stdin.write(json.dumps(message, separators=(',', ':')) + '\n')
            stdin.flush()
        except BrokenPipeError:
            self._raise_helper_not_running()

    def _restart(self) -> None:
        self._close_process()
        self._process = self._spawn()
        for bit in range(8):
            if self._modifiers_down & (1 << bit):
                self._write_message(self._key_message(KEYBOARD_PAGE, 0xE0 + bit, 1))
        for key in self._keys_down:
            self._write_message(self._key_message(KEYBOARD_PAGE, key, 1))
        if self._consumer_down:
            self._write_message(self._key_message(CONSUMER_PAGE, self._consumer_down, 1))
        if self._mouse_buttons:
            self._write_message(
                {
                    'type': 'mouse',
                    'buttons': self._mouse_buttons,
                    'x': 0,
                    'y': 0,
                    'vertical_wheel': 0,
                    'horizontal_wheel': 0,
                    'device_hash': self._device_hash,
                }
            )

    def _close_process(self) -> None:
        if self._process.stdin is not None:
            try:
                self._process.stdin.close()
            except OSError:
                pass
        self._process.terminate()
        try:
            self._process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self._process.kill()

    def _raise_helper_not_running(self) -> NoReturn:
        detail = self._process.stderr.read().strip() if self._process.stderr else ''
        if detail:
            raise RuntimeError(f'Karabiner helper is not running: {detail}')
        raise RuntimeError('Karabiner helper is not running')

    def _key_message(self, page: int, code: int, value: int) -> dict[str, object]:
        return {
            'type': 'key',
            'page': page,
            'code': code,
            'value': value,
            'device_hash': self._device_hash,
        }

    def _send_key_event(self, page: int, code: int, value: int) -> None:
        self._send(self._key_message(page, code, value))

    def _set_consumer_key(self, usage: int, value: int) -> None:
        self._send_key_event(CONSUMER_PAGE, usage, value)

    def send_keyboard_report(self, modifiers: int, keys: tuple[int, ...]) -> None:
        with self._lock:
            previous_keys = self._keys_down
            next_keys = {key for key in keys if key}
            previous_modifiers = self._modifiers_down

            self._modifiers_down = modifiers
            self._keys_down = next_keys

            changed_modifiers = previous_modifiers ^ modifiers
            for bit in range(8):
                modifier = 1 << bit
                if changed_modifiers & modifier:
                    self._send_key_event(
                        KEYBOARD_PAGE,
                        0xE0 + bit,
                        1 if modifiers & modifier else 0,
                    )

            for key in previous_keys - next_keys:
                self._send_key_event(KEYBOARD_PAGE, key, 0)
            for key in next_keys - previous_keys:
                self._send_key_event(KEYBOARD_PAGE, key, 1)

    def send_consumer_report(self, usage: int) -> None:
        with self._lock:
            previous_usage = self._consumer_down
            self._consumer_down = usage

            if previous_usage and previous_usage != usage:
                self._set_consumer_key(previous_usage, 0)
            if usage and usage != previous_usage:
                self._set_consumer_key(usage, 1)

    def send_mouse_report(
        self,
        buttons: int,
        x: int,
        y: int,
        vertical_wheel: int,
        horizontal_wheel: int,
    ) -> None:
        with self._lock:
            self._mouse_buttons = buttons
            self._send(
                {
                    'type': 'mouse',
                    'buttons': buttons,
                    'x': x,
                    'y': y,
                    'vertical_wheel': vertical_wheel,
                    'horizontal_wheel': horizontal_wheel,
                    'device_hash': self._device_hash,
                }
            )

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._keys_down.clear()
            self._modifiers_down = 0
            self._consumer_down = 0
            self._mouse_buttons = 0
            # Closing stdin makes the helper release all HID state (its run loop
            # ends and terminates the virtual devices) before we stop it.
            self._close_process()
