from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional

from homeassistant.components.sensor import SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfEnergy
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN

JST = timezone(timedelta(hours=9))

TOTAL_KEYS = [
    ("total_use_kwh", "Total Energy Today"),
    ("buy_kwh", "Purchased Energy Today"),
    ("sell_kwh", "Sold Energy Today"),
    ("gen_kwh", "Generated Energy Today"),
]
POWER_KEYS = [
    ("solar_kw", "Solar Power"),
    ("battery_kw", "Battery Power"),
    ("grid_kw", "Grid Power"),
    ("use_kw", "Power Consumption"),
]

async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities):
    coordinator = hass.data[DOMAIN][entry.entry_id]
    host = entry.data["host"]

    ents = []
    # 合計系
    for key, name in TOTAL_KEYS:
        ents.append(TotalEnergySensor(coordinator, entry, host, key, name))

    # 回路系
    if coordinator.data:
        circuits = coordinator.data.get("circuits", {})
        for cid, cdata in circuits.items():
            ents.append(CircuitEnergySensor(coordinator, entry, host, cid, cdata["name"]))
            ents.append(CircuitPowerSensor(coordinator, entry, host, cid, cdata["name"]))

    # エネルギーフロー系
    for key, name in POWER_KEYS:
        ents.append(PowerSensor(coordinator, entry, host, key, name))

    async_add_entities(ents)

    added = set()

    def _add_price_entities():
        data = coordinator.data or {}
        new = []
        unit_prices = data.get("unit_prices", {})
        for row, label in enumerate(unit_prices, start=1):
            for n in unit_prices[label]:
                if (row, n) not in added:
                    added.add((row, n))
                    new.append(UnitPriceSensor(coordinator, entry, host, row, label, n))
        if "base" not in added and data.get("base_price") is not None:
            added.add("base")
            new.append(BasePriceSensor(coordinator, entry, host))
        if new:
            async_add_entities(new)

    _add_price_entities()
    entry.async_on_unload(coordinator.async_add_listener(_add_price_entities))


class _Base(CoordinatorEntity, SensorEntity):
    _attr_device_class = "energy"
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_state_class = "total"  # デイリーでリセットされる累積
    _attr_has_entity_name = True

    def __init__(self, coordinator, entry: ConfigEntry, host: str):
        super().__init__(coordinator)
        self._host = host
        self._entry = entry

    @property
    def device_info(self):
        return {
            "identifiers": {(DOMAIN, f"{DOMAIN}-{self._host}")},
            "name": f"AiSEG2 ({self._host})",
            "manufacturer": "Panasonic",
            "model": "AiSEG2",
        }

    @property
    def last_reset(self) -> datetime:
        now = datetime.now(JST)
        return now.replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=JST)


class TotalEnergySensor(_Base):
    def __init__(self, coordinator, entry: ConfigEntry, host: str, key: str, disp_name: str):
        super().__init__(coordinator, entry, host)
        self._key = key
        self._attr_name = disp_name
        self._attr_unique_id = f"{DOMAIN}-{host}-{key}"
        # Set explicit entity_id (use underscore format of key)
        self.entity_id = f"sensor.aiseg2_bridge_{key.replace('_kwh', '')}"

    @property
    def native_value(self) -> Optional[float]:
        totals = self.coordinator.data.get("totals", {})
        v = totals.get(self._key)
        return float(v) if v is not None else None


class CircuitEnergySensor(_Base):
    def __init__(self, coordinator, entry: ConfigEntry, host: str, cid: str, cname: str):
        super().__init__(coordinator, entry, host)
        self._cid = str(cid)
        self._cname = cname
        self._attr_name = cname
        self._attr_unique_id = f"{DOMAIN}-{host}-c{self._cid}"
        # Set explicit entity_id
        self.entity_id = f"sensor.aiseg2_bridge_c{self._cid}"

    @property
    def native_value(self) -> Optional[float]:
        if not self.coordinator.data:
            return None
        circuits = self.coordinator.data.get("circuits", {})
        circuit_data = circuits.get(self._cid)
        if circuit_data:
            return float(circuit_data.get("kwh", 0))
        return None


class CircuitPowerSensor(CoordinatorEntity, SensorEntity):
    _attr_device_class = "power"
    _attr_native_unit_of_measurement = "W"
    _attr_state_class = "measurement"
    _attr_has_entity_name = True

    def __init__(self, coordinator, entry: ConfigEntry, host: str, cid: str, cname: str):
        super().__init__(coordinator)
        self._host = host
        self._cid = str(cid)
        self._attr_name = f"{cname} 消費電力"
        self._attr_unique_id = f"{DOMAIN}-{host}-c{self._cid}-power"
        self.entity_id = f"sensor.aiseg2_bridge_c{self._cid}_power"

    @property
    def device_info(self):
        return {"identifiers": {(DOMAIN, f"{DOMAIN}-{self._host}")}}

    @property
    def native_value(self) -> Optional[float]:
        if not self.coordinator.data:
            return None
        return self.coordinator.data.get("circuit_power", {}).get(self._cid)


class PowerSensor(CoordinatorEntity, SensorEntity):
    _attr_device_class = "power"
    _attr_native_unit_of_measurement = "kW"
    _attr_state_class = "measurement"
    _attr_has_entity_name = True

    def __init__(self, coordinator, entry: ConfigEntry, host: str, key: str, name: str):
        super().__init__(coordinator)
        self._host = host
        self._key = key
        self._attr_name = name
        self._attr_unique_id = f"{DOMAIN}-{host}-power_{key}"
        self.entity_id = f"sensor.aiseg2_bridge_power_{key.replace('_kw', '')}"

    @property
    def device_info(self):
        return {"identifiers": {(DOMAIN, f"{DOMAIN}-{self._host}")}}

    @property
    def native_value(self) -> Optional[float]:
        if not self.coordinator.data:
            return None
        return self.coordinator.data.get("power_flow", {}).get(self._key)

    @property
    def extra_state_attributes(self):
        pf = (self.coordinator.data or {}).get("power_flow", {})
        if self._key == "battery_kw":
            return {"state": pf.get("battery_state")}
        if self._key == "grid_kw":
            return {"state": pf.get("grid_state")}
        return {}

    @property
    def available(self) -> bool:
        if not super().available:
            return False
        pf = (self.coordinator.data or {}).get("power_flow", {})
        return pf.get(self._key) is not None


class UnitPriceSensor(CoordinatorEntity, SensorEntity):
    _attr_native_unit_of_measurement = "JPY/kWh"
    _attr_has_entity_name = True

    def __init__(self, coordinator, entry: ConfigEntry, host: str, row: int, label: str, n: int):
        super().__init__(coordinator)
        self._host = host
        self._row = row
        self._n = n
        self._attr_name = f"料金単価（{label}{n}）"
        self._attr_unique_id = f"{DOMAIN}-{host}-unit_price_{row}_{n}"
        self.entity_id = f"sensor.aiseg2_bridge_unit_price_{row}_{n}"

    @property
    def device_info(self):
        return {"identifiers": {(DOMAIN, f"{DOMAIN}-{self._host}")}}

    @property
    def native_value(self) -> Optional[float]:
        if not self.coordinator.data:
            return None
        rows = list(self.coordinator.data.get("unit_prices", {}).values())
        if self._row > len(rows):
            return None
        return rows[self._row - 1].get(self._n)


class BasePriceSensor(CoordinatorEntity, SensorEntity):
    _attr_native_unit_of_measurement = "JPY"
    _attr_has_entity_name = True
    _attr_name = "基本料金"

    def __init__(self, coordinator, entry: ConfigEntry, host: str):
        super().__init__(coordinator)
        self._host = host
        self._attr_unique_id = f"{DOMAIN}-{host}-base_price"
        self.entity_id = "sensor.aiseg2_bridge_base_price"

    @property
    def device_info(self):
        return {"identifiers": {(DOMAIN, f"{DOMAIN}-{self._host}")}}

    @property
    def native_value(self) -> Optional[float]:
        if not self.coordinator.data:
            return None
        return self.coordinator.data.get("base_price")