import logging
import unittest
from typing import Any
from typing import cast
from unittest.mock import Mock

import grpc

import input_pb2
from input_service import HidMouseService
from server import InputMethodsService


class Config:
    cursor_speed = 1.0


class Backend:
    def __init__(self):
        self.reports = []

    def send_mouse_report(self, buttons, x, y, vertical_wheel, horizontal_wheel):
        self.reports.append((buttons, x, y, vertical_wheel, horizontal_wheel))


class AbortedRpc(Exception):
    pass


class Context:
    def __init__(self):
        self.code = None
        self.details = None

    def abort(self, code, details):
        self.code = code
        self.details = details
        raise AbortedRpc


class MouseScrollTest(unittest.TestCase):
    def test_scroll_sends_signed_hid_wheel_report(self):
        backend = Backend()
        service = HidMouseService(
            cast(Any, Config()),
            cast(Any, backend),
            logging.getLogger(__name__),
        )

        service.send_scroll(delta_x=-2, delta_y=3)

        self.assertEqual(backend.reports, [(0, 0, 0, -3, -2)])

    def test_scroll_rejects_values_outside_hid_report_range(self):
        backend = Backend()
        service = HidMouseService(
            cast(Any, Config()),
            cast(Any, backend),
            logging.getLogger(__name__),
        )

        with self.assertRaisesRegex(ValueError, 'between -127 and 127'):
            service.send_scroll(delta_x=0, delta_y=128)

        self.assertEqual(backend.reports, [])


class InputMethodsServiceTest(unittest.TestCase):
    def test_scroll_mouse_forwards_both_deltas(self):
        input_service = Mock()
        service = InputMethodsService(
            config_service=Mock(),
            input_service=input_service,
            logger=logging.getLogger(__name__),
        )

        response = service.ScrollMouse(
            input_pb2.MouseScroll(delta_x=-2, delta_y=3),
            cast(Any, Context()),
        )

        input_service.scroll_mouse.assert_called_once_with(-2, 3)
        self.assertEqual(response.message, 'Ok')

    def test_scroll_mouse_reports_invalid_delta(self):
        input_service = Mock()
        input_service.scroll_mouse.side_effect = ValueError('invalid delta')
        service = InputMethodsService(
            config_service=Mock(),
            input_service=input_service,
            logger=logging.getLogger(__name__),
        )
        context = Context()

        with self.assertRaises(AbortedRpc):
            service.ScrollMouse(
                input_pb2.MouseScroll(delta_y=128),
                cast(Any, context),
            )

        self.assertEqual(context.code, grpc.StatusCode.INVALID_ARGUMENT)
        self.assertEqual(context.details, 'invalid delta')


if __name__ == '__main__':
    unittest.main()
