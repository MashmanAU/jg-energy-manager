"""Startup regression for migrated entries through the real coordinator path."""

from __future__ import annotations

import asyncio
from datetime import datetime
import importlib.util
import json
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock

ROOT = Path(__file__).parents[1]
INTEGRATION = ROOT / "custom_components" / "jg_energy_manager"
FIXTURE = ROOT / "tests" / "fixtures" / "v033_existing_config_entry.json"


def _module(name, **values):
    module = ModuleType(name)
    for key, value in values.items():
        setattr(module, key, value)
    sys.modules[name] = module
    return module


class ConfigEntryStub:
    @classmethod
    def __class_getitem__(cls, item):
        return cls

    def __init__(self, fixture):
        self.version = fixture["version"]
        self.title = fixture["title"]
        self.data = fixture["data"]
        self.options = fixture["options"]
        self.entry_id = "existing-v033-entry"


class DataUpdateCoordinatorStub:
    @classmethod
    def __class_getitem__(cls, item):
        return cls

    def __init__(self, hass, logger, *, name, update_interval, always_update):
        self.hass = hass
        self.logger = logger
        self.coordinator_name = name
        self.update_interval = update_interval
        self.always_update = always_update


class StoreStub:
    @classmethod
    def __class_getitem__(cls, item):
        return cls

    def __init__(self, hass, version, key):
        self.hass = hass
        self.version = version
        self.key = key
        self.saved = []

    async def async_load(self):
        return None

    async def async_save(self, value):
        self.saved.append(value)


class ConfigEntriesStub:
    def async_update_entry(self, entry, *, data, version):
        entry.data = data
        entry.version = version


class StatesStub:
    def __init__(self, values):
        self._values = {
            entity_id: SimpleNamespace(state=value)
            for entity_id, value in values.items()
        }

    def get(self, entity_id):
        return self._values.get(entity_id)


_module("homeassistant")
_module("homeassistant.config_entries", ConfigEntry=ConfigEntryStub)
_module("homeassistant.const", STATE_ON="on")
_module("homeassistant.core", HomeAssistant=object, State=object)
_module("homeassistant.helpers")
_module("homeassistant.helpers.storage", Store=StoreStub)
_module(
    "homeassistant.helpers.update_coordinator",
    DataUpdateCoordinator=DataUpdateCoordinatorStub,
)
_module(
    "homeassistant.helpers.event",
    async_track_state_change_event=lambda *args, **kwargs: lambda: None,
)
util = _module("homeassistant.util")
util.dt = _module(
    "homeassistant.util.dt",
    now=lambda: datetime.fromisoformat("2026-11-28T11:41:11+11:00"),
)

PACKAGE = "jg_energy_startup_test"
package = ModuleType(PACKAGE)
package.__path__ = [str(INTEGRATION)]
sys.modules[PACKAGE] = package


def _load_module(name):
    full_name = f"{PACKAGE}.{name}"
    spec = importlib.util.spec_from_file_location(
        full_name, INTEGRATION / f"{name}.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[full_name] = module
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


for dependency in ("const", "runtime", "actuator", "input_snapshot", "session", "planner"):
    _load_module(dependency)
coordinator_module = _load_module("coordinator")

init_spec = importlib.util.spec_from_file_location(
    PACKAGE,
    INTEGRATION / "__init__.py",
    submodule_search_locations=[str(INTEGRATION)],
)
integration_module = importlib.util.module_from_spec(init_spec)
sys.modules[PACKAGE] = integration_module
assert init_spec.loader is not None
init_spec.loader.exec_module(integration_module)
const = sys.modules[f"{PACKAGE}.const"]
planner = sys.modules[f"{PACKAGE}.planner"]

DEADLINE_CONSTANTS = (
    const.CONF_DEADLINE_IMPOSSIBLE_ENTER_MARGIN_KWH,
    const.CONF_DEADLINE_IMPOSSIBLE_EXIT_MARGIN_KWH,
    const.CONF_DEADLINE_MAX_HOLD_CURRENT_MARGIN_A,
    const.CONF_DEADLINE_MAX_HOLD_S,
)


def _existing_entry():
    return ConfigEntryStub(json.loads(FIXTURE.read_text(encoding="utf-8")))


def _hass():
    return SimpleNamespace(
        config_entries=ConfigEntriesStub(),
        states=StatesStub(
            {
                "sensor.battery_soc": "55",
                "sensor.battery_power": "0",
                "sensor.grid_power": "0",
                "sensor.solar_power": "0",
                "sensor.charger_status": "A",
                "sensor.charger_power": "0",
                "sensor.charger_energy": "100",
                "switch.charger_enable": "off",
                "number.charger_current": "6",
            }
        ),
        services=SimpleNamespace(async_call=AsyncMock()),
    )


def test_v033_entry_migrates_all_deadline_hysteresis_defaults():
    entry = _existing_entry()
    assert entry.version == 2
    assert all(key not in entry.data for key in DEADLINE_CONSTANTS)

    assert asyncio.run(integration_module.async_migrate_entry(_hass(), entry))

    assert entry.version == 3
    for key in DEADLINE_CONSTANTS:
        assert entry.data[key] == const.DEFAULTS[key]


def test_real_coordinator_planner_settings_and_full_refresh_after_migration():
    """Reproduce setup: migrate, construct coordinator, then execute one refresh."""
    hass = _hass()
    entry = _existing_entry()
    asyncio.run(integration_module.async_migrate_entry(hass, entry))

    coordinator = coordinator_module.JGEnergyCoordinator(hass, entry)
    asyncio.run(coordinator.async_load_runtime())

    settings = coordinator.planner_settings()
    assert settings.deadline_impossible_enter_margin_kwh == 0.20
    assert settings.deadline_impossible_exit_margin_kwh == 0.25
    assert settings.deadline_max_hold_current_margin_a == 2.0
    assert settings.deadline_max_hold_s == 60.0

    refreshed = asyncio.run(coordinator._async_update_data())

    assert refreshed["inputs_valid"] is True
    assert refreshed["connected"] is False
    assert refreshed["physical_charging"] is False
    assert refreshed["decision"].state is planner.ControllerState.IDLE
    assert coordinator.store.saved, "full refresh must persist runtime state"
