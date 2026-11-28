import logging
import threading
import time
from math import floor
from math import hypot

from button import Button
from button import button_to_hid
from config_service import ConfigService
from hid import keycodes
from hid.keycodes import modifier_keycodes
from input_backend import InputBackend
from input_backend import clamp
from key import ButtonActionType
from key import HotkeyOptions
from key import Key
from key import KeyActionType
from key import KeyOptions
from key_utils import is_media_key
from key_utils import is_modifier_key
from key_utils import key_to_keycode


class HidKeyboardService:
    """Service for sending keyboard/consumer input events through an input backend."""

    _backend: InputBackend
    _logger: logging.Logger
    _pressed_keys: tuple[int, ...]
    _active_modifiers: dict[int, bool]
    _modifiers_byte: int

    def _send_key_hid_state(self):
        self._backend.send_keyboard_report(self._modifiers_byte, self._pressed_keys)

    def _send_media_hid_state(self, media_key: int):
        self._backend.send_consumer_report(media_key)

    def __init__(self, backend: InputBackend, logger: logging.Logger):
        self._backend = backend
        self._logger = logger
        self._pressed_keys = (0, 0, 0, 0, 0, 0)
        self._modifiers_byte = 0
        self._active_modifiers = {
            keycodes.MODIFIER_LEFT_CTRL: False,
            keycodes.MODIFIER_LEFT_SHIFT: False,
            keycodes.MODIFIER_LEFT_ALT: False,
            keycodes.MODIFIER_LEFT_META: False,
            keycodes.MODIFIER_RIGHT_CTRL: False,
            keycodes.MODIFIER_RIGHT_SHIFT: False,
            keycodes.MODIFIER_RIGHT_ALT: False,
            keycodes.MODIFIER_RIGHT_META: False,
        }

    def _recalculate_modifiers_byte(self):
        modifier_bitmask = 0

        for modifier, value in self._active_modifiers.items():
            if value:
                modifier_bitmask |= modifier

        self._modifiers_byte = modifier_bitmask

    def _set_modifier_state(self, modifier: int, state: bool):
        if modifier not in self._active_modifiers:
            raise ValueError(f'Key {modifier} is not a modifier key')

        self._active_modifiers[modifier] = state
        self._recalculate_modifiers_byte()

    def _set_key_state(self, keyCode: int, state: bool):
        if state and keyCode not in self._pressed_keys:
            try:
                free_index = self._pressed_keys.index(0)
                self._pressed_keys = tuple(
                    keyCode if i == free_index else k
                    for i, k in enumerate(self._pressed_keys)
                )
            except ValueError as e:
                raise ValueError('Cannot press more than 6 keys at once') from e
        else:
            self._pressed_keys = tuple(
                0 if k == keyCode else k for k in self._pressed_keys
            )

    def is_modifier(self, keyCode: int) -> bool:
        return keyCode in modifier_keycodes

    def is_modifier_pressed(self, keyCode: int) -> bool:
        return keyCode in self._active_modifiers

    def is_key_pressed(self, keyCode: int) -> bool:
        return keyCode in self._pressed_keys[2:]

    def send_key_state(self, keyCode: int, action: KeyActionType):
        self._set_key_state(keyCode, action == KeyActionType.DOWN)
        self._send_key_hid_state()

    def send_key_press(self, keyCode: int, interval: int = 30):
        self.send_key_state(keyCode, KeyActionType.DOWN)
        time.sleep(interval / 1000)
        self.send_key_state(keyCode, KeyActionType.UP)

    def send_media_key_state(self, keyCode: int, action: KeyActionType):
        self._send_media_hid_state(keyCode if action == KeyActionType.DOWN else 0)

    def send_media_key_press(self, keyCode: int, interval: int = 30):
        self._send_media_hid_state(keyCode)
        time.sleep(interval / 1000)
        self._send_media_hid_state(0)

    def send_modifier_state(self, modifier: int, action: KeyActionType):
        if not self.is_modifier(modifier):
            raise ValueError(f'Key {modifier} is not a modifier key')

        self._set_modifier_state(modifier, action == KeyActionType.DOWN)

        self._send_key_hid_state()

    def send_modifier_press(self, modifier: int, interval: int = 30):
        if not self.is_modifier(modifier):
            raise ValueError(f'Key {modifier} is not a modifier key')

        self.send_modifier_state(modifier, KeyActionType.DOWN)
        time.sleep(interval / 1000)
        self.send_modifier_state(modifier, KeyActionType.UP)

    def unpress_all_keys(self):
        self._pressed_keys = (0, 0, 0, 0, 0, 0, 0, 0)

        for modifier in self._active_modifiers:
            self._active_modifiers[modifier] = False

        self._recalculate_modifiers_byte()
        self._send_key_hid_state()
        self._send_media_hid_state(0)


PIXELS_PER_NOTCH = 40
ACCELERATION_REFERENCE_PX = 10


def _truncate_units(value: float) -> int:
    # Round off float noise first so 10 x 0.1 notch adds up to a whole unit.
    return int(round(value, 6))


class HidMouseService:
    """Service for sending mouse input events through an input backend.

    Keeps track of the state of the buttons and sends the appropriate events.
    Also keeps the fractional scroll left over between calls.
    """

    _backend: InputBackend
    _logger: logging.Logger
    _button_state: int
    _config_service: ConfigService

    def __init__(self, config_service: ConfigService, backend: InputBackend, logger: logging.Logger):
        self._backend = backend
        self._logger = logger
        self._button_state = 0
        self._config_service = config_service
        self._scroll_lock = threading.Lock()
        self._units_per_notch = (1, 1)
        self._vertical_remainder = 0.0
        self._horizontal_remainder = 0.0

    @property
    def acceleration(self):
        return self._config_service.cursor_acceleration

    @property
    def speed(self):
        return self._config_service.cursor_speed

    def _send(self, x: int = 0, y: int = 0, wheel: int = 0, pan: int = 0):
        self._backend.send_mouse_report(self._button_state, x, y, wheel, pan)

    def send_button_state(self, button: Button, action: ButtonActionType):
        """Update button state and send the mouse event."""
        button_mask = button_to_hid(button)

        if action == ButtonActionType.DOWN:
            self._button_state |= button_mask
            self._send()
        elif action == ButtonActionType.UP:
            self._button_state &= ~button_mask
            self._send()
        else:  # PRESS or MOVE (click)
            self.send_button_press(button)

    def send_button_press(self, button: Button):
        """Send a mouse button press event."""
        self.send_button_state(button, ButtonActionType.DOWN)
        time.sleep(0.15)
        self.send_button_state(button, ButtonActionType.UP)

    def send_movement(self, delta_x: float, delta_y: float):
        """Send a mouse movement event."""
        self._send(
            x=floor(delta_x * self.speed * 5), y=floor(delta_y * self.speed * 5)
        )

    def send_scroll(self, px_x: float, px_y: float):
        """Scroll by the pixels dragged on the client.

        Positive px_y scrolls down and positive px_x scrolls right. Faster drags
        scroll further: both axes share a gain that grows with the length of this
        update, scaled by scroll_acceleration.
        """
        gain = 1 + (
            self._config_service.scroll_acceleration
            * hypot(px_x, px_y)
            / ACCELERATION_REFERENCE_PX
        )
        notches_per_px = self._config_service.scroll_speed * gain / PIXELS_PER_NOTCH
        units_per_notch = self._backend.scroll_units_per_notch()
        vertical_scale, horizontal_scale = units_per_notch
        limit = self._backend.max_wheel_value

        with self._scroll_lock:
            if units_per_notch != self._units_per_notch:
                self._units_per_notch = units_per_notch
                self._vertical_remainder = 0.0
                self._horizontal_remainder = 0.0

            vertical = px_y * notches_per_px * vertical_scale + self._vertical_remainder
            horizontal = (
                px_x * notches_per_px * horizontal_scale + self._horizontal_remainder
            )

            vertical_units = _truncate_units(vertical)
            horizontal_units = _truncate_units(horizontal)
            self._vertical_remainder = vertical - vertical_units
            self._horizontal_remainder = horizontal - horizontal_units

        if vertical_units or horizontal_units:
            self._send(
                wheel=clamp(-vertical_units, limit), pan=clamp(horizontal_units, limit)
            )

    def release_all_buttons(self):
        """Release all mouse buttons."""
        self._button_state = 0
        self._send()


class InputService:
    """Service for orchestrating input events."""

    _logger: logging.Logger
    _kb_service: HidKeyboardService
    _mouse_service: HidMouseService
    _config_service: ConfigService

    def __init__(
        self,
        hid_service: HidKeyboardService,
        mouse_service: HidMouseService,
        config_service: ConfigService,
        logger: logging.Logger,
    ):
        self._kb_service = hid_service
        self._mouse_service = mouse_service
        self._config_service = config_service
        self._logger = logger

        self._kb_service.unpress_all_keys()

    def _press_key(self, key_code: int, action_type: KeyActionType, _: KeyOptions):
        if action_type == KeyActionType.PRESS:
            self._kb_service.send_key_press(
                key_code, self._config_service.key_press_interval
            )
        else:
            self._kb_service.send_key_state(key_code, action_type)

    def _press_modifier(self, key_code: int, action_type: KeyActionType):
        if action_type == KeyActionType.PRESS:
            self._kb_service.send_modifier_press(
                key_code, self._config_service.key_press_interval
            )
        else:
            self._kb_service.send_modifier_state(key_code, action_type)

    def _press_media_key(self, key_code: int, action_type: KeyActionType):
        if action_type == KeyActionType.PRESS:
            self._kb_service.send_media_key_press(
                key_code, self._config_service.key_press_interval
            )
        else:
            self._kb_service.send_media_key_state(key_code, action_type)

    def press_key(self, key: Key, action_type: KeyActionType, options: KeyOptions):
        key_code = key_to_keycode(key)
        self._logger.info(
            f'Pressing {action_type.name} {key.name}({key_code}) {options}'
        )
        if is_modifier_key(key):
            self._kb_service.send_modifier_state(key_code, action_type)
        elif is_media_key(key):
            self._press_media_key(key_code, action_type)
        else:
            self._press_key(key_code, action_type, options)

    def move_mouse(self, delta_x: float, delta_y: float):
        self._logger.debug(f'Moving mouse by {delta_x}, {delta_y}')
        self._mouse_service.send_movement(delta_x, delta_y)

    def scroll_mouse(self, px_x: float, px_y: float):
        self._logger.debug(f'Scrolling mouse by {px_x}, {px_y}')
        self._mouse_service.send_scroll(px_x, px_y)

    def press_mouse_key(self, button: Button, action_type: ButtonActionType):
        self._logger.debug(f'Pressing mouse {action_type.name} {button.name}')
        self._mouse_service.send_button_state(button, action_type)

    def press_hotkey(
        self, hotkey_steps, action_type: KeyActionType, options: HotkeyOptions
    ):
        self._logger.info(
            f'Processing hotkey with {len(hotkey_steps)} steps, action: {action_type.name}'
        )

        if action_type == KeyActionType.UP:
            return

        # Default speed if not specified
        default_speed = (
            options.speed
            if options and options.speed is not None
            else self._config_service.key_press_interval
        )

        # Process each step in the sequence
        for step in hotkey_steps:
            key_code = step.key_code
            step_action = step.action_type

            if step.wait:
                time.sleep(step.wait / 1000)

            key = Key(key_code)

            # Use step-specific speed or default
            speed = step.speed if step.speed is not None else default_speed

            key_options = KeyOptions(
                no_repeat=True,
                disable_unwanted_modifiers=options.disable_unwanted_modifiers if options else False
            )

            self.press_key(key, step_action, key_options)

            if step_action == KeyActionType.PRESS:
                time.sleep(speed / 1000)
