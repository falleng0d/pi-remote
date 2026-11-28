import glob
import json
import logging
import multiprocessing
import os
import shlex
import struct
import subprocess
import threading
import time
from collections.abc import Iterable
from typing import NoReturn
from typing import Optional

import execute

KEYBOARD_PAGE = 0x07
CONSUMER_PAGE = 0x0C

MOUSE_REPORT_ID = 1
RESOLUTION_MULTIPLIER_REPORT_ID = 2
HI_RES_UNITS_PER_NOTCH = 120
UDC_STATE_GLOB = '/sys/class/udc/*/state'
UDC_SOFT_CONNECT_GLOB = '/sys/class/udc/*/soft_connect'

_MOUSE_REPORT_FORMAT = '<BBbbhh'
_INT8_MAX = 127
_INT16_MAX = 32767
_DEVICE_RETRY_SECONDS = 2.0
_RECONNECT_DELAY_SECONDS = 0.5
_USB_STATE_POLL_SECONDS = 1.0

_hid_lock = multiprocessing.Lock()


def clamp(value: int, limit: int) -> int:
    return max(-limit, min(limit, value))


def build_mouse_report(buttons: int, x: int = 0, y: int = 0, wheel: int = 0,
                       pan: int = 0) -> bytes:
    """Build the 8-byte mouse input report: ID, buttons, X, Y, wheel, AC pan.

    Wheel and pan are little-endian int16; positive wheel scrolls up.
    """
    return struct.pack(
        _MOUSE_REPORT_FORMAT,
        MOUSE_REPORT_ID,
        buttons & 0xFF,
        clamp(x, _INT8_MAX),
        clamp(y, _INT8_MAX),
        clamp(wheel, _INT16_MAX),
        clamp(pan, _INT16_MAX),
    )


def decode_resolution_multipliers(payload: bytes) -> Optional[tuple[bool, bool]]:
    """Decode a resolution multiplier SET_REPORT payload.

    Returns (vertical_hi_res, horizontal_hi_res), or None if the payload is not a
    resolution multiplier feature report.

    Hosts enable all multipliers or none, while Windows sends one SET_REPORT per
    collection with the other field zeroed and f_hid keeps only the latest one, so
    any enabled field means both axes are high resolution.
    """
    if len(payload) < 2 or payload[0] != RESOLUTION_MULTIPLIER_REPORT_ID:
        return None

    hi_res = payload[1] & 0x0F != 0
    return hi_res, hi_res


def _write_soft_connect(paths: list[str], command: str):
    for path in paths:
        with open(path, 'w') as soft_connect:
            soft_connect.write(command)


def _is_usb_link_configured(state_paths: list[str]) -> bool:
    for path in state_paths:
        with open(path) as state_file:
            if state_file.read().strip() == 'configured':
                return True
    return False


class InputBackend:
    max_wheel_value = _INT8_MAX

    def start(self) -> None:
        pass

    def scroll_units_per_notch(self) -> tuple[int, int]:
        """Return the wheel units per notch as (vertical, horizontal)."""
        return 1, 1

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
    """Writes HID reports to the f_hid gadget devices.

    Also tracks the scroll resolution multipliers the host enables through
    SET_REPORT.
    """

    max_wheel_value = _INT16_MAX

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
        self._scroll_lock = threading.Lock()
        self._vertical_hi_res = False
        self._horizontal_hi_res = False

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
                build_mouse_report(buttons, x, y, vertical_wheel, horizontal_wheel),
            ),
            timeout_in_seconds=0.005,
        )

    @property
    def resolution_multipliers(self) -> tuple[bool, bool]:
        with self._scroll_lock:
            return self._vertical_hi_res, self._horizontal_hi_res

    def scroll_units_per_notch(self) -> tuple[int, int]:
        vertical_hi_res, horizontal_hi_res = self.resolution_multipliers
        return (
            HI_RES_UNITS_PER_NOTCH if vertical_hi_res else 1,
            HI_RES_UNITS_PER_NOTCH if horizontal_hi_res else 1,
        )

    def set_resolution_multipliers(self, vertical_hi_res: bool, horizontal_hi_res: bool):
        with self._scroll_lock:
            if (vertical_hi_res, horizontal_hi_res) == (
                self._vertical_hi_res,
                self._horizontal_hi_res,
            ):
                return
            self._vertical_hi_res = vertical_hi_res
            self._horizontal_hi_res = horizontal_hi_res

        self._logger.info(
            'Scroll resolution multipliers: vertical %s, horizontal %s',
            HI_RES_UNITS_PER_NOTCH if vertical_hi_res else 1,
            HI_RES_UNITS_PER_NOTCH if horizontal_hi_res else 1,
        )

    def reset_resolution_multipliers(self):
        self.set_resolution_multipliers(False, False)

    def handle_feature_report(self, payload: bytes):
        multipliers = decode_resolution_multipliers(payload)
        if multipliers is None:
            self._logger.debug('Ignoring HID output payload: %s', payload.hex(' '))
            return
        self.set_resolution_multipliers(*multipliers)

    def start(self) -> None:
        """Start the daemon threads that follow the host's multiplier settings."""
        if self.mouse_path == '/dev/null':
            return

        threading.Thread(
            target=self._read_feature_reports, name='mouse-feature-reader', daemon=True
        ).start()
        threading.Thread(
            target=self._watch_usb_link, name='usb-link-watcher', daemon=True
        ).start()
        threading.Thread(
            target=self._reconnect_usb_host, name='usb-host-reconnect', daemon=True
        ).start()

    def _reconnect_usb_host(self):
        """Make an already connected host enumerate again.

        Hosts send the multiplier SET_REPORT only during enumeration, so a server
        started while the link is up would otherwise stay at 1x while the host
        runs at 120x.
        """
        try:
            if not _is_usb_link_configured(glob.glob(UDC_STATE_GLOB)):
                return
            soft_connect_paths = glob.glob(UDC_SOFT_CONNECT_GLOB)
            if not soft_connect_paths:
                return

            time.sleep(_RECONNECT_DELAY_SECONDS)
            self._logger.info('Reconnecting the USB host to learn its scroll resolution')
            _write_soft_connect(soft_connect_paths, 'disconnect')
            time.sleep(_RECONNECT_DELAY_SECONDS)
            _write_soft_connect(soft_connect_paths, 'connect')
        except Exception:
            self._logger.exception('Reconnecting the USB host failed')

    def _read_feature_reports(self):
        while True:
            try:
                fd = os.open(self.mouse_path, os.O_RDONLY)
            except OSError as e:
                self._logger.warning('Cannot open %s for reading: %s', self.mouse_path, e)
                time.sleep(_DEVICE_RETRY_SECONDS)
                continue

            try:
                while True:
                    payload = os.read(fd, 64)
                    if not payload:
                        time.sleep(_DEVICE_RETRY_SECONDS)
                        continue
                    self.handle_feature_report(payload)
            except Exception:
                self._logger.exception('Reading %s failed', self.mouse_path)
                time.sleep(_DEVICE_RETRY_SECONDS)
            finally:
                os.close(fd)

    def _watch_usb_link(self):
        state_paths = glob.glob(UDC_STATE_GLOB)
        if not state_paths:
            return

        while True:
            try:
                if not _is_usb_link_configured(state_paths):
                    self.reset_resolution_multipliers()
            except Exception:
                self._logger.exception('Reading USB link state failed')
            time.sleep(_USB_STATE_POLL_SECONDS)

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
