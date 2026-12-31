"""Setup/unload tests for the SolarEdge ONE integration."""

from __future__ import annotations

from unittest.mock import AsyncMock, Mock, patch

from aiosolaredge_one import (
    ConsumptionOverview,
    EnvironmentalBenefits,
    ProductionOverview,
    Site,
    SiteOverview,
    SolarEdgeError,
    TimeSeries,
)
from custom_components.solaredge_one.const import (
    CONF_API_KEY,
    CONF_PLAN_TYPE,
    CONF_SITE_ID,
    DOMAIN,
    PLAN_SITE_OWNER,
)
from custom_components.solaredge_one.store import inventory_store, load_inventory
from pytest_homeassistant_custom_component.common import MockConfigEntry

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant


def _make_entry() -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        unique_id="3066774",
        title="My Home",
        data={
            CONF_PLAN_TYPE: PLAN_SITE_OWNER,
            CONF_API_KEY: "test-key",
            CONF_SITE_ID: 3066774,
        },
    )


def _overview() -> SiteOverview:
    return SiteOverview(
        site_id=3066774,
        production=ProductionOverview(total=26290.0, unit="WH"),
        consumption=ConsumptionOverview(),
    )


def _power() -> TimeSeries:
    return TimeSeries(
        period_from=None, period_to=None, unit="W", resolution="QUARTER_HOUR", values=[]
    )


async def test_get_site_inventory_requests_ev_charger_types() -> None:
    """The pinned client fallback requests all inventory types explicitly."""
    client = Mock(spec=["get_devices", "_get"])
    client.get_devices = AsyncMock()
    client._get = AsyncMock(  # noqa: SLF001
        return_value=[
            {
                "type": "EV_CHARGER",
                "serialNumber": "CH-1",
                "name": "EV Charger 1",
            }
        ]
    )

    from custom_components.solaredge_one import get_site_inventory

    devices = await get_site_inventory(client, 3066774)

    assert [(device.type, device.serial_number) for device in devices] == [
        ("EV_CHARGER", "CH-1")
    ]
    client._get.assert_awaited_once_with(  # noqa: SLF001
        "/sites/3066774/devices",
        {
            "types": [
                "INVERTER",
                "BATTERY",
                "METER",
                "EV_CHARGER",
                "OPTIMIZER",
                "GATEWAY",
                "SENSOR",
            ]
        },
    )


async def test_setup_and_unload(hass: HomeAssistant) -> None:
    entry = _make_entry()
    entry.add_to_hass(hass)

    with patch("custom_components.solaredge_one.SolarEdgeOneClient") as mock_cls:
        client = mock_cls.return_value
        client.get_site_overview = AsyncMock(return_value=_overview())
        client.get_power = AsyncMock(return_value=_power())
        client.get_alerts = AsyncMock(return_value=[])
        client.get_devices = AsyncMock(return_value=[])
        client.get_site_details = AsyncMock(
            return_value=Site(
                site_id=3066774,
                name="My Home",
                raw={"siteId": 3066774, "name": "My Home"},
            )
        )
        client.get_lifetime_energy = AsyncMock(return_value=_power())
        client.get_energy = AsyncMock(return_value=_power())
        client.get_environmental_benefits = AsyncMock(
            return_value=EnvironmentalBenefits()
        )
        client.get_sites = AsyncMock(return_value=[])

        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.LOADED
        assert entry.runtime_data.coordinator.data.overview.production.total == 26290.0

        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.NOT_LOADED


async def test_inventory_lookup_is_cached_across_reload(hass: HomeAssistant) -> None:
    """Site details and devices are fetched only for the initial setup."""
    entry = _make_entry()
    entry.add_to_hass(hass)

    with patch("custom_components.solaredge_one.SolarEdgeOneClient") as mock_cls:
        client = mock_cls.return_value
        client.get_site_overview = AsyncMock(return_value=_overview())
        client.get_power = AsyncMock(return_value=_power())
        client.get_alerts = AsyncMock(return_value=[])
        client.get_devices = AsyncMock(return_value=[])
        client.get_site_details = AsyncMock(
            return_value=Site(
                site_id=3066774,
                name="My Home",
                raw={"siteId": 3066774, "name": "My Home"},
            )
        )
        client.get_lifetime_energy = AsyncMock(return_value=_power())
        client.get_energy = AsyncMock(return_value=_power())
        client.get_environmental_benefits = AsyncMock(
            return_value=EnvironmentalBenefits()
        )
        client.get_sites = AsyncMock(return_value=[])

        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        inventory = await load_inventory(inventory_store(hass, entry.entry_id))
        assert inventory is not None
        assert inventory["site"] is not None
        assert inventory["devices"] == []
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()

    client.get_devices.assert_awaited_once()
    client.get_site_details.assert_awaited_once_with(3066774)


async def test_failed_inventory_is_not_cached_across_reload(
    hass: HomeAssistant,
) -> None:
    """A partial inventory result is retried instead of cached forever."""
    entry = _make_entry()
    entry.add_to_hass(hass)

    with patch("custom_components.solaredge_one.SolarEdgeOneClient") as mock_cls:
        client = mock_cls.return_value
        client.get_site_overview = AsyncMock(return_value=_overview())
        client.get_power = AsyncMock(return_value=_power())
        client.get_alerts = AsyncMock(return_value=[])
        client.get_devices = AsyncMock(side_effect=SolarEdgeError("device failure"))
        client.get_site_details = AsyncMock(
            return_value=Site(
                site_id=3066774,
                name="My Home",
                raw={"siteId": 3066774, "name": "My Home"},
            )
        )
        client.get_lifetime_energy = AsyncMock(return_value=_power())
        client.get_energy = AsyncMock(return_value=_power())
        client.get_environmental_benefits = AsyncMock(
            return_value=EnvironmentalBenefits()
        )
        client.get_sites = AsyncMock(return_value=[])

        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()

    assert client.get_devices.await_count == 2
    assert client.get_site_details.await_count == 2


async def test_setup_auth_failure_triggers_reauth(hass: HomeAssistant) -> None:
    """An auth error during first refresh sends the entry to SETUP_ERROR."""
    from aiosolaredge_one import SolarEdgeAuthError

    entry = _make_entry()
    entry.add_to_hass(hass)

    with patch("custom_components.solaredge_one.SolarEdgeOneClient") as mock_cls:
        client = mock_cls.return_value
        client.get_site_overview = AsyncMock(side_effect=SolarEdgeAuthError("bad"))
        client.get_power = AsyncMock(return_value=_power())
        client.get_site_details = AsyncMock(
            return_value=Site(site_id=3066774, name="My Home")
        )
        client.get_devices = AsyncMock(return_value=[])

        assert not await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_ERROR
