"""Library tests talk to a local aiohttp fake phone over 127.0.0.1.

When pytest-homeassistant-custom-component is loaded it blocks sockets in every
test (pytest-socket); re-enable them here. Without that plugin this is a no-op.
"""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _allow_local_sockets(request: pytest.FixtureRequest) -> None:
    try:
        request.getfixturevalue("socket_enabled")
    except pytest.FixtureLookupError:
        pass
