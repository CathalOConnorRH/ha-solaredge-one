"""The SolarEdge ONE integration."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
import inspect
from typing import Any

from aiosolaredge_one import (
    CreditLedger,
    Device,
    Site,
    SolarEdgeError,
    SolarEdgeOneClient,
)

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import config_entry_oauth2_flow, device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import (
    AUTH_API_KEY,
    AUTH_OAUTH,
    CONF_ACCOUNT_KEY,
    CONF_API_KEY,
    CONF_AUTH_TYPE,
    CONF_MONTHLY_BUDGET,
    CONF_SITE_ID,
    DEFAULT_MONTHLY_BUDGET,
    DOMAIN,
    EV_CHARGER_TYPE,
    INVENTORY_REFRESH_INTERVAL,
    LOGGER,
    PLATFORMS,
)
from .coordinator import SolarEdgeOneCoordinator
from .oauth import token_provider
from .store import (
    inventory_store,
    ledger_store,
    load_inventory,
    load_ledger,
    save_inventory,
)


@dataclass(slots=True)
class SolarEdgeOneRuntimeData:
    """Objects stored on the config entry at runtime."""

    client: SolarEdgeOneClient
    coordinator: SolarEdgeOneCoordinator
    ledger: CreditLedger
    devices: list[Device] = field(default_factory=list)
    site: Site | None = None


type SolarEdgeOneConfigEntry = ConfigEntry[SolarEdgeOneRuntimeData]


SITE_DEVICE_TYPES = (
    "INVERTER",
    "BATTERY",
    "METER",
    "EV_CHARGER",
    "OPTIMIZER",
    "GATEWAY",
    "SENSOR",
)


def _is_ev_charger(device: Device) -> bool:
    """Return whether an inventory device is an EV charger."""
    device_type = (device.type or "").upper()
    raw_type = str((device.raw or {}).get("type", "")).upper()
    return EV_CHARGER_TYPE in device_type or EV_CHARGER_TYPE in raw_type


async def get_site_inventory(client: SolarEdgeOneClient, site_id: int) -> list[Device]:
    """Fetch all device types needed by the integration."""
    try:
        parameters = inspect.signature(client.get_devices).parameters
    except TypeError, ValueError:
        parameters = {}

    if "types" in parameters:
        return await client.get_devices(site_id, types=list(SITE_DEVICE_TYPES))

    get_raw_static = inspect.getattr_static(client, "_get", None)
    if get_raw_static is not None:
        get_raw = client._get
        raw: Any = await get_raw(
            f"/sites/{site_id}/devices",
            {"types": list(SITE_DEVICE_TYPES)},
        )
        if isinstance(raw, dict):
            for key in ("devices", "device", "data", "items"):
                if isinstance(raw.get(key), list):
                    raw = raw[key]
                    break
        if isinstance(raw, list):
            return [Device.from_dict(item) for item in raw if isinstance(item, dict)]
        return []

    return await client.get_devices(site_id)


async def async_setup_entry(
    hass: HomeAssistant, entry: SolarEdgeOneConfigEntry
) -> bool:
    """Set up SolarEdge ONE from a config entry."""
    # Budget can be edited in options; options win over the original config data.
    monthly_budget = int(
        entry.options.get(
            CONF_MONTHLY_BUDGET,
            entry.data.get(CONF_MONTHLY_BUDGET, DEFAULT_MONTHLY_BUDGET),
        )
    )
    store = ledger_store(hass, entry.entry_id)
    ledger = await load_ledger(store, monthly_budget)

    client = await _async_build_client(hass, entry, ledger)
    site_id = int(entry.data[CONF_SITE_ID])

    inventory = await load_inventory(inventory_store(hass, entry.entry_id))
    site: Site | None = None
    devices: list[Device] = []
    inventory_valid = False
    if inventory is not None:
        cached_site = inventory.get("site")
        cached_devices = inventory.get("devices")
        fetched_at = inventory.get("fetched_at")
        fetched_datetime: datetime | None = None
        if isinstance(fetched_at, str):
            try:
                parsed = datetime.fromisoformat(fetched_at)
                fetched_datetime = (
                    parsed.replace(tzinfo=UTC)
                    if parsed.tzinfo is None
                    else parsed.astimezone(UTC)
                )
            except ValueError:
                pass
        inventory_complete = (
            isinstance(cached_site, dict)
            and "siteId" in cached_site
            and isinstance(cached_devices, list)
            and fetched_datetime is not None
        )
        inventory_valid = (
            inventory_complete
            and fetched_datetime is not None
            and datetime.now(UTC) - fetched_datetime < INVENTORY_REFRESH_INTERVAL
        )
        if inventory_complete:
            site = Site.from_dict(cached_site)
            devices = [
                Device.from_dict(device)
                for device in cached_devices
                if isinstance(device, dict)
            ]

    if not inventory_valid:
        site_success = False
        devices_success = False
        try:
            site = await client.get_site_details(site_id)
            site_success = site is not None
        except SolarEdgeError as err:
            LOGGER.debug("Could not fetch site details for site %s: %s", site_id, err)

        try:
            devices = await get_site_inventory(client, site_id)
            devices_success = True
        except SolarEdgeError as err:
            LOGGER.debug(
                "Could not fetch device inventory for site %s: %s", site_id, err
            )

        if site_success and devices_success:
            await save_inventory(
                inventory_store(hass, entry.entry_id),
                site=site.raw,
                devices=[device.raw for device in devices],
            )
    ev_charger_count = sum(_is_ev_charger(device) for device in devices)
    LOGGER.debug(
        "Site %s: fetched %d devices, found %d EV chargers (type=%s)",
        site_id,
        len(devices),
        ev_charger_count,
        EV_CHARGER_TYPE,
    )
    for d in devices:
        LOGGER.debug(
            "  Device: type=%r, name=%r, serial=%r",
            d.type,
            d.name,
            d.serial_number,
        )
    coordinator = SolarEdgeOneCoordinator(
        hass,
        entry,
        client,
        site_id,
        ledger,
        store,
        install_date=site.installation_date if site else None,
        has_battery=_has_battery(devices),
        ev_charger_serials=tuple(
            d.serial_number for d in devices if _is_ev_charger(d) and d.serial_number
        ),
    )
    await coordinator.async_config_entry_first_refresh()

    entry.runtime_data = SolarEdgeOneRuntimeData(
        client=client,
        coordinator=coordinator,
        ledger=ledger,
        devices=devices,
        site=site,
    )
    _register_devices(hass, entry, site_id, entry.title, site, devices)

    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def _async_build_client(
    hass: HomeAssistant, entry: SolarEdgeOneConfigEntry, ledger: CreditLedger
) -> SolarEdgeOneClient:
    """Create the API client for the entry's auth type (OAuth or API key)."""
    session = async_get_clientsession(hass)
    if entry.data.get(CONF_AUTH_TYPE, AUTH_API_KEY) != AUTH_OAUTH:
        return SolarEdgeOneClient(
            session,
            api_key=entry.data[CONF_API_KEY],
            account_key=entry.data.get(CONF_ACCOUNT_KEY),
            ledger=ledger,
        )
    try:
        implementation = (
            await config_entry_oauth2_flow.async_get_config_entry_implementation(
                hass, entry
            )
        )
    except ValueError as err:
        # The application credential was removed (or not loaded yet).
        raise ConfigEntryNotReady(
            "SolarEdge application credentials are not available"
        ) from err
    oauth_session = config_entry_oauth2_flow.OAuth2Session(hass, entry, implementation)
    return SolarEdgeOneClient(
        session, token_provider=token_provider(oauth_session), ledger=ledger
    )


async def async_unload_entry(
    hass: HomeAssistant, entry: SolarEdgeOneConfigEntry
) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def _async_update_listener(
    hass: HomeAssistant, entry: SolarEdgeOneConfigEntry
) -> None:
    """Reload the entry when its options (budget/limits) change."""
    await hass.config_entries.async_reload(entry.entry_id)


def _has_battery(devices: list[Device]) -> bool:
    """True when the inventory contains a battery/storage device."""
    return any(
        (device.type or "").upper() in ("BATTERY", "STORAGE")
        or "BATTER" in (device.type or "").upper()
        for device in devices
    )


def _register_devices(
    hass: HomeAssistant,
    entry: SolarEdgeOneConfigEntry,
    site_id: int,
    site_name: str,
    site: Site | None,
    devices: list[Device],
) -> None:
    """Create the Site device and its child devices (inverters, meters...).

    Child devices are registered eagerly so the device tree is correct even
    before per-device entities exist (those arrive in a later phase).
    """
    registry = dr.async_get(hass)
    # Peak (installed) DC capacity, if the site details reported it, shown on the
    # site device as its hardware version (kWp).
    hw_version = (
        f"{site.peak_power:g} kWp" if site and site.peak_power is not None else None
    )
    site_device = registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, str(site_id))},
        manufacturer="SolarEdge",
        model="SolarEdge ONE Site",
        name=site_name,
        hw_version=hw_version,
        configuration_url="https://monitoring.solaredge.com",
    )
    seen: set[str] = set()
    for device in devices:
        serial = device.serial_number
        if not serial or serial in seen:
            continue
        seen.add(serial)
        child = registry.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, serial)},
            manufacturer=device.manufacturer or "SolarEdge",
            model=device.part_number or device.type,
            name=device.name or device.type,
            sw_version=device.firmware_version or device.firmware,
            serial_number=serial,
        )
        # Link to the site device by id: newer HA deprecates the identifier-
        # based ``via_device`` argument, and ``async_get_or_create`` doesn't
        # take ``via_device_id`` on every supported version.
        if child.via_device_id != site_device.id:
            registry.async_update_device(child.id, via_device_id=site_device.id)
