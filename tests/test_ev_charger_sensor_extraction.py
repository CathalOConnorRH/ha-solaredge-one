"""Standalone unit tests for EV charger sensor extraction logic.

These exercise the sensor.py extraction helpers directly, bypassing the full
pytest-homeassistant-custom-component fixture stack. Run with a plain
interpreter:

    python -m pytest tests/test_ev_charger_sensor_extraction.py -q

"""

from __future__ import annotations

from dataclasses import dataclass

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorStateClass,
)
from homeassistant.const import UnitOfEnergy, UnitOfPower

from custom_components.solaredge_one.sensor import (
    _ev_charger_extractor,
    _ev_charger_sensor,
)


@dataclass
class _Snapshot:
    power: float | None
    energy: float | None


@dataclass
class _Data:
    ev_chargers: dict[str, _Snapshot]


def test_extractor_returns_none_for_missing_serial() -> None:
    """Missing charger → None for both fields."""
    data = _Data({})
    assert _ev_charger_extractor("power")(data, "CH-1") is None
    assert _ev_charger_extractor("energy")(data, "CH-1") is None


def test_extractor_returns_values_for_present_serial() -> None:
    """Present charger → its power/energy values."""
    data = _Data({"CH-1": _Snapshot(power=3200.0, energy=48000.0)})
    assert _ev_charger_extractor("power")(data, "CH-1") == 3200.0
    assert _ev_charger_extractor("energy")(data, "CH-1") == 48000.0


def test_build_power_sensor_description() -> None:
    """charging_power → POWER / measurement / W."""
    desc, fn = _ev_charger_sensor(
        key="charging_power",
        translation_key="charging_power",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.WATT,
        field="power",
    )
    assert desc.key == "charging_power"
    assert desc.device_class == SensorDeviceClass.POWER
    assert desc.state_class == SensorStateClass.MEASUREMENT
    assert desc.native_unit_of_measurement == "W"
    data = _Data({"CH-1": _Snapshot(power=3200.0, energy=48000.0)})
    assert fn(data, "CH-1") == 3200.0


def test_build_energy_sensor_description() -> None:
    """charging_energy → ENERGY / total_increasing / Wh."""
    desc, fn = _ev_charger_sensor(
        key="charging_energy",
        translation_key="charging_energy",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        field="energy",
    )
    assert desc.key == "charging_energy"
    assert desc.device_class == SensorDeviceClass.ENERGY
    assert desc.state_class == SensorStateClass.TOTAL_INCREASING
    assert desc.native_unit_of_measurement == "Wh"
    data = _Data({"CH-1": _Snapshot(power=3200.0, energy=48000.0)})
    assert fn(data, "CH-1") == 48000.0
