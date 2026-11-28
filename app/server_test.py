import logging
import os
import tempfile
import unittest
from unittest.mock import Mock
from unittest.mock import patch

import input_pb2
from config_service import ConfigService
from server import InputMethodsService


class InputMethodsServiceTest(unittest.TestCase):

    def setUp(self):
        self._cwd = os.getcwd()
        self._tmp = tempfile.TemporaryDirectory()
        os.chdir(self._tmp.name)
        open('remotecontrol.cfg', 'w').close()
        self.addCleanup(self._restore_cwd)

        self.config = ConfigService(logger=logging.getLogger(__name__))
        self.input = Mock()
        self.server = InputMethodsService(
            config_service=self.config,
            input_service=self.input,
            logger=logging.getLogger(__name__),
        )

    def _restore_cwd(self):
        os.chdir(self._cwd)
        self._tmp.cleanup()

    def test_scroll_mouse_forwards_pixels(self):
        response = self.server.ScrollMouse(input_pb2.MouseScroll(x=1.5, y=-2.0), None)

        self.input.scroll_mouse.assert_called_once_with(1.5, -2.0)
        self.assertEqual('Ok', response.message)

    def test_get_config_includes_scroll_settings(self):
        config = self.server.GetConfig(input_pb2.Empty(), None)

        self.assertEqual(1.0, config.scroll_speed)
        self.assertEqual(1.0, config.scroll_acceleration)

    def test_set_config_only_sets_present_fields(self):
        config = self.server.SetConfig(input_pb2.Config(scroll_speed=2.5), None)

        self.assertAlmostEqual(2.5, config.scroll_speed)
        self.assertEqual(1.0, config.cursor_speed)
        self.assertEqual(1.0, config.cursor_acceleration)
        self.assertEqual(1.0, config.scroll_acceleration)

    def test_set_config_sets_scroll_acceleration(self):
        config = self.server.SetConfig(input_pb2.Config(scroll_acceleration=0.5), None)

        self.assertEqual(0.5, config.scroll_acceleration)
        self.assertEqual(0.5, self.config.scroll_acceleration)
        self.assertEqual(1.0, config.scroll_speed)

    def test_set_config_applies_zero_scroll_acceleration(self):
        config = self.server.SetConfig(input_pb2.Config(scroll_acceleration=0.0), None)

        self.assertEqual(0.0, config.scroll_acceleration)

    def test_set_config_applies_zero_values(self):
        config = self.server.SetConfig(input_pb2.Config(cursor_speed=0.0), None)

        self.assertEqual(0.0, config.cursor_speed)

    def test_set_config_keeps_previous_value_when_out_of_range(self):
        self.server.SetConfig(input_pb2.Config(scroll_speed=3.0), None)

        config = self.server.SetConfig(
            input_pb2.Config(
                scroll_speed=60.0, scroll_acceleration=11.0, cursor_speed=1.5
            ),
            None,
        )

        self.assertEqual(3.0, config.scroll_speed)
        self.assertEqual(1.0, config.scroll_acceleration)
        self.assertEqual(1.5, config.cursor_speed)

    def test_set_config_keeps_previous_value_when_save_fails(self):
        with patch.object(self.config._prefs, 'save', side_effect=OSError('disk full')):
            config = self.server.SetConfig(input_pb2.Config(scroll_speed=3.0), None)

        self.assertEqual(1.0, config.scroll_speed)

    def test_set_config_accepts_max_scroll_speed(self):
        config = self.server.SetConfig(input_pb2.Config(scroll_speed=50.0), None)

        self.assertEqual(50.0, config.scroll_speed)


if __name__ == '__main__':
    unittest.main()
