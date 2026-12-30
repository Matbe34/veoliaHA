"""What the coordinator asks the recorder about the history it already holds."""
import asyncio
from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest

pytest.importorskip("homeassistant.components.recorder.statistics")

from custom_components.veolia_water import coordinator  # noqa: E402

STATISTIC_ID = "veolia_water:hourly_consumption_1"
POINT = {"start": datetime(2026, 11, 23, 15, tzinfo=timezone.utc).timestamp(), "state": 172.42}


@pytest.mark.parametrize("answer,expected", [
    ({STATISTIC_ID: [POINT]}, date(2026, 11, 23)),
    ({}, None),
    (RuntimeError("database is locked"), date.min),  # stored, but nothing says it's recent
])
def test_last_stored(monkeypatch, answer, expected):
    def get_last_statistics(hass, number, statistic_id, convert_units, types):
        assert (number, statistic_id) == (1, STATISTIC_ID)
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def run(func, *args):
        return func(*args)

    monkeypatch.setattr(coordinator, "get_last_statistics", get_last_statistics)
    monkeypatch.setattr(
        coordinator, "get_instance", lambda hass: SimpleNamespace(async_add_executor_job=run)
    )
    me = SimpleNamespace(hass=None)
    last = asyncio.run(coordinator.VeoliaCoordinator._last_stored(me, "1", "hourly"))
    assert last == expected
