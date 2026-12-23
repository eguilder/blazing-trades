"""Shared client ID collision handling for TWS and IB Gateway."""

import logging
import os


LOGGER = logging.getLogger(__name__)

_DEFAULT_CLIENT_IDS = {
    "IB_CLIENT_ID": 777,
    "IB_OPTION_GREEKS_CLIENT_ID": 778,
    "IB_MAX_PAIN_CLIENT_ID": 779,
    "IB_STRANGLE_CLIENT_ID": 780,
    "IB_WATCHLIST_CLIENT_ID": 781,
    "IB_HISTORICAL_CLIENT_ID": 782,
    "IB_STRANGLE_SERVICE_CLIENT_ID": 783,
    "IB_CSP_WHEEL_CLIENT_ID": 784,
}


def preferred_client_id(environment_variable):
    """Read one tool's client ID override or use its assigned starting ID."""
    return int(os.getenv(environment_variable, str(_DEFAULT_CLIENT_IDS[environment_variable])))


class ClientIdInUseError(ConnectionError):
    """All configured client IDs were occupied."""


def connect_with_client_id_retry(ib, host, port, client_id, *, timeout=4, readonly=False, attempts=None):
    """Connect an IB instance and return the client ID TWS accepted."""
    if attempts is None:
        attempts = int(os.getenv("IB_CLIENT_ID_ATTEMPTS", "10"))
    last_id = client_id + max(1, attempts) - 1

    for attempt_id in range(client_id, last_id + 1):
        collision = False

        def record_error(req_id, code, message, contract=None):
            nonlocal collision
            if code == 326:
                collision = True

        ib.errorEvent += record_error
        try:
            ib.connect(host, port, clientId=attempt_id, timeout=timeout, readonly=readonly)
            return attempt_id
        except Exception as exc:
            ib.disconnect()
            if not collision and "client id is already in use" not in str(exc).lower():
                raise
            if attempt_id == last_id:
                raise ClientIdInUseError(
                    f"IBKR at {host}:{port} has no free client ID in {client_id}–{last_id}. "
                    "Choose a different starting client ID."
                ) from None
            LOGGER.warning("IBKR client ID %s is already in use. Trying %s.", attempt_id, attempt_id + 1)
        finally:
            ib.errorEvent -= record_error
