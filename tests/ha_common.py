"""Home Assistant's test helpers, from whichever package provides them.

requirements_test.txt pins pytest-homeassistant-custom-component (discontinued, its last release is for Home Assistant
2026.10.4); Home Assistant core now ships the same helpers as pytest-homeassistant, which the Upstream workflow installs.
"""

try:
    from pytest_homeassistant.common import (
        MockConfigEntry,
        async_fire_time_changed,
        mock_restore_cache_with_extra_data,
    )
except ImportError:
    from pytest_homeassistant_custom_component.common import (  # type: ignore[no-redef]
        MockConfigEntry,
        async_fire_time_changed,
        mock_restore_cache_with_extra_data,
    )

__all__ = ["MockConfigEntry", "async_fire_time_changed", "mock_restore_cache_with_extra_data"]
