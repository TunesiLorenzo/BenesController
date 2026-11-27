import unittest

from benes.hardware.visa_resources import (close_default_resource_managers,
                                           remember_default_resource_manager)


class FakeManager:
    def __init__(self, error=None):
        self.close_calls = 0
        self.error = error

    def close(self):
        self.close_calls += 1
        if self.error is not None:
            raise self.error


class VisaResourceLifetimeTests(unittest.TestCase):
    def tearDown(self):
        close_default_resource_managers()

    def test_shared_manager_is_kept_until_shutdown_and_closed_once(self):
        manager = FakeManager()
        remember_default_resource_manager(manager)
        remember_default_resource_manager(manager)
        self.assertEqual(manager.close_calls, 0)
        self.assertEqual(close_default_resource_managers(), [])
        self.assertEqual(manager.close_calls, 1)
        self.assertEqual(close_default_resource_managers(), [])

    def test_shutdown_reports_close_error_and_forgets_bad_manager(self):
        manager = FakeManager(RuntimeError("invalid VISA session"))
        remember_default_resource_manager(manager)
        self.assertEqual(close_default_resource_managers(), ["invalid VISA session"])
        self.assertEqual(manager.close_calls, 1)
        self.assertEqual(close_default_resource_managers(), [])


if __name__ == "__main__":
    unittest.main()
