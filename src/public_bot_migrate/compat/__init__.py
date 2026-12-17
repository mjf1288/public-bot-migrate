"""Drop-in schwab-py compatibility surface."""

from public_bot_migrate.compat.client import (
    Client,
    SchwabCompatClient,
    Utils,
    client_from_login_flow,
    client_from_manual_flow,
    client_from_token_file,
    easy_client,
)
from public_bot_migrate.compat.mock_sdk import MockPublicSdkClient
from public_bot_migrate.compat.response import CompatHTTPError, CompatResponse

__all__ = [
    "Client",
    "CompatHTTPError",
    "CompatResponse",
    "MockPublicSdkClient",
    "SchwabCompatClient",
    "Utils",
    "client_from_login_flow",
    "client_from_manual_flow",
    "client_from_token_file",
    "easy_client",
]
