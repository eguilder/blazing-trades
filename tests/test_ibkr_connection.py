import unittest
from unittest.mock import call, patch

from ibkr_connection import ClientIdInUseError, connect_with_client_id_retry
from ibkr_historical import IB


class ClientIdRetryTests(unittest.TestCase):
    def setUp(self):
        self.ib = IB()

    def reject_client_id(self, *args, **kwargs):
        self.ib.errorEvent.emit(-1, 326, "Client ID is already in use", None)
        raise TimeoutError()

    def test_retries_an_occupied_client_id_on_the_same_connection(self):
        def attempt(*args, **kwargs):
            if kwargs["clientId"] == 780:
                self.reject_client_id()

        with (
            patch.object(self.ib, "connect", side_effect=attempt) as connect,
            patch.object(self.ib, "disconnect") as disconnect,
        ):
            actual = connect_with_client_id_retry(
                self.ib, "localhost", 7496, 780, readonly=True, attempts=2
            )

        self.assertEqual(actual, 781)
        self.assertEqual(connect.call_args_list, [
            call("localhost", 7496, clientId=780, timeout=4, readonly=True),
            call("localhost", 7496, clientId=781, timeout=4, readonly=True),
        ])
        disconnect.assert_called_once_with()

    def test_surfaces_exhaustion_after_the_configured_number_of_attempts(self):
        with (
            patch.object(self.ib, "connect", side_effect=self.reject_client_id) as connect,
            patch.dict("os.environ", {"IB_CLIENT_ID_ATTEMPTS": "2"}),
        ):
            with self.assertRaisesRegex(ClientIdInUseError, "780–781"):
                connect_with_client_id_retry(self.ib, "localhost", 7496, 780)
        self.assertEqual(connect.call_count, 2)

    def test_does_not_retry_an_unrelated_timeout(self):
        with patch.object(self.ib, "connect", side_effect=TimeoutError) as connect:
            with self.assertRaises(TimeoutError):
                connect_with_client_id_retry(self.ib, "localhost", 7496, 780)
        self.assertEqual(connect.call_count, 1)
