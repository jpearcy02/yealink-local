"""Shared test configuration.

* tests/lib: library tests; need only aiohttp + pytest-asyncio. Runs anywhere,
  including Windows:  PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 pytest tests/lib -p asyncio
* tests/test_integration.py: Home Assistant tests; need
  pytest-homeassistant-custom-component and Linux/macOS (HA imports fcntl).
"""
