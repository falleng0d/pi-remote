import unittest

from main import server_address


class ServerAddressTest(unittest.TestCase):
    def test_karabiner_without_remote_permission_uses_loopback(self):
        self.assertEqual(
            server_address(
                host='0.0.0.0',
                port=9036,
                output_backend='karabiner',
                karabiner_allow_remote=False,
            ),
            '127.0.0.1:9036',
        )

    def test_explicit_karabiner_remote_permission_preserves_all_interfaces(self):
        self.assertEqual(
            server_address(
                host='0.0.0.0',
                port=9036,
                output_backend='karabiner',
                karabiner_allow_remote=True,
            ),
            '[::]:9036',
        )


if __name__ == '__main__':
    unittest.main()
