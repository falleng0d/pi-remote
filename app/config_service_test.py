import logging
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import mock_open
from unittest.mock import patch

from app.config_service import ConfigService
from app.config_service import PyPreferences


class TestPyPreferences(unittest.TestCase):
    @patch(
        'builtins.open',
        new_callable=mock_open,
        read_data='DEBUG = True\nCURSOR_SPEED = 1.5\n',
    )
    @patch('pathlib.Path.exists', return_value=True)
    def setUp(self, mock_exists, mock_open):
        self.prefs = PyPreferences('test_settings.cfg')

    @patch(
        'builtins.open',
        new_callable=mock_open,
        read_data='DEBUG = True\nCURSOR_SPEED = 1.5\n',
    )
    @patch('pathlib.Path.exists', return_value=True)
    def test_load(self, mock_exists, mock_open):
        self.prefs._load()
        self.assertEqual(self.prefs.data['DEBUG'], True)
        self.assertEqual(self.prefs.data['CURSOR_SPEED'], 1.5)

    @patch('builtins.open', new_callable=mock_open)
    @patch('pathlib.Path.exists', return_value=True)
    def test_save(self, mock_exists, mock_open):
        self.prefs.set('DEBUG', False)
        self.prefs.set('CURSOR_SPEED', 1.0)
        mock_open().write.assert_any_call('DEBUG = False\n')
        mock_open().write.assert_any_call('CURSOR_SPEED = 1.0\n')

    @patch(
        'builtins.open',
        new_callable=mock_open,
        read_data='DEBUG = True\nCURSOR_SPEED = 1.5\n',
    )
    @patch('pathlib.Path.exists', return_value=True)
    def test_get(self, mock_exists, mock_open):
        self.prefs._load()
        self.assertEqual(self.prefs.get('DEBUG'), True)
        self.assertEqual(self.prefs.get('CURSOR_SPEED'), 1.5)
        self.assertEqual(self.prefs.get('NON_EXISTENT_KEY', 'default'), 'default')

    @patch('builtins.open', new_callable=mock_open)
    @patch('pathlib.Path.exists', return_value=True)
    def test_set(self, mock_exists, mock_open):
        self.prefs.set('DEBUG', False)
        self.assertEqual(self.prefs.data['DEBUG'], False)
        self.prefs.set('CURSOR_SPEED', 1.0)
        self.assertEqual(self.prefs.data['CURSOR_SPEED'], 1.0)


class TestConfigServiceScroll(unittest.TestCase):
    def setUp(self):
        self._cwd = os.getcwd()
        self._tmp = tempfile.TemporaryDirectory()
        os.chdir(self._tmp.name)
        self.addCleanup(self._restore_cwd)
        self.cfg = Path('remotecontrol.cfg')

    def _restore_cwd(self):
        os.chdir(self._cwd)
        self._tmp.cleanup()

    def _load(self) -> ConfigService:
        return ConfigService(logger=logging.getLogger(__name__))

    def test_defaults_when_key_missing(self):
        self.cfg.write_text('cursor_speed = 1.5\n')

        config = self._load()

        self.assertEqual(1.0, config.scroll_speed)
        self.assertEqual(1.5, config.cursor_speed)
        self.assertIn('scroll_speed = 1.0', self.cfg.read_text())

    def test_loads_saved_value(self):
        self.cfg.write_text('scroll_speed = 4.0\n')

        self.assertEqual(4.0, self._load().scroll_speed)

    def test_set_persists_value(self):
        self.cfg.write_text('')

        self._load().set_scroll_speed(2.5)

        self.assertEqual(2.5, self._load().scroll_speed)

    def test_rejects_out_of_range_and_keeps_old_value(self):
        self.cfg.write_text('scroll_speed = 2.0\n')
        config = self._load()

        for value in (0.05, 50.1, -1.0):
            with self.assertRaises(ValueError):
                config.set_scroll_speed(value)

        self.assertEqual(2.0, config.scroll_speed)
        config.set_scroll_speed(0.1)
        config.set_scroll_speed(50)
        self.assertEqual(50, config.scroll_speed)

    def test_failed_save_keeps_old_value(self):
        self.cfg.write_text('scroll_speed = 2.0\n')
        config = self._load()

        with patch.object(config._prefs, 'save', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                config.set_scroll_speed(3.0)

        self.assertEqual(2.0, config.scroll_speed)

    def test_acceleration_defaults_when_key_missing(self):
        self.cfg.write_text('scroll_speed = 2.0\n')

        config = self._load()

        self.assertEqual(1.0, config.scroll_acceleration)
        self.assertEqual(2.0, config.scroll_speed)
        self.assertIn('scroll_acceleration = 1.0', self.cfg.read_text())

    def test_acceleration_loads_saved_value(self):
        self.cfg.write_text('scroll_acceleration = 0.0\n')

        self.assertEqual(0.0, self._load().scroll_acceleration)

    def test_acceleration_set_persists_value(self):
        self.cfg.write_text('')

        self._load().set_scroll_acceleration(2.5)

        self.assertEqual(2.5, self._load().scroll_acceleration)

    def test_acceleration_rejects_out_of_range_and_keeps_old_value(self):
        self.cfg.write_text('scroll_acceleration = 2.0\n')
        config = self._load()

        for value in (-0.1, 10.1):
            with self.assertRaises(ValueError):
                config.set_scroll_acceleration(value)

        self.assertEqual(2.0, config.scroll_acceleration)
        config.set_scroll_acceleration(10)
        self.assertEqual(10, config.scroll_acceleration)
        config.set_scroll_acceleration(0)
        self.assertEqual(0, config.scroll_acceleration)

    def test_acceleration_failed_save_keeps_old_value(self):
        self.cfg.write_text('scroll_acceleration = 2.0\n')
        config = self._load()

        with patch.object(config._prefs, 'save', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                config.set_scroll_acceleration(3.0)

        self.assertEqual(2.0, config.scroll_acceleration)


if __name__ == '__main__':
    unittest.main()
