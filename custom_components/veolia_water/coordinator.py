"""DataUpdateCoordinator — owns the fetch cycle and the statistics import."""
from __future__ import annotations

import logging
from datetime import date, datetime, timedelta, timezone
from typing import Optional

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import get_last_statistics
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (
    CONF_PORTAL_SITE,
    CONF_PORTAL_URL,
    CONF_SCAN_INTERVAL_HOURS,
    DEFAULT_SCAN_INTERVAL_HOURS,
    DOMAIN,
    STATS_SOURCE,
)
from .cycle import configured_contracts, run_cycle
from .models import Snapshot
from .parser import ParseError
from .portal import DEFAULT_BASE_URL, apply_overrides, profile_for_url
from .stats import import_daily_series, import_hourly_sum_series
from .veolia_client import (
    CDNBlockedError,
    LoginError,
    VeoliaClient,
    VeoliaError,
)

_LOGGER = logging.getLogger(__name__)


class VeoliaCoordinator(DataUpdateCoordinator[dict[str, Snapshot]]):
    """Runs one cycle (login + fetch + parse + derive) on a configurable cadence.

    `data` maps each contract number read in the last cycle to its snapshot.
    """

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        opts = {**entry.data, **entry.options}
        interval_h = int(opts.get(CONF_SCAN_INTERVAL_HOURS, DEFAULT_SCAN_INTERVAL_HOURS))
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_{entry.entry_id}",
            update_interval=timedelta(hours=max(1, interval_h)),
        )
        self.hass = hass
        self.entry = entry
        self._username: str = opts[CONF_USERNAME]
        self._password: str = opts[CONF_PASSWORD]
        self._base_url: str = (opts.get(CONF_PORTAL_URL) or DEFAULT_BASE_URL).rstrip("/")
        # Empty: read whichever contract the portal opens on.
        self.contracts: list[str] = configured_contracts(opts)
        self._profile = apply_overrides(
            profile_for_url(self._base_url), {"site": opts.get(CONF_PORTAL_SITE)}
        )

    async def _async_update_data(self) -> dict[str, Snapshot]:
        try:
            async with VeoliaClient(
                self._username, self._password,
                base_url=self._base_url, profile=self._profile,
                contract=self.contracts[0] if self.contracts else None,
            ) as client:
                result = await run_cycle(client, self.contracts, self._last_stored)
        except LoginError as e:
            raise UpdateFailed(f"login: {e}") from e
        except CDNBlockedError as e:
            raise UpdateFailed(f"cdn blocked: {e}") from e
        except (ParseError, VeoliaError) as e:
            raise UpdateFailed(f"portal: {e}") from e

        if not result.snapshots:
            number, error = next(iter(result.errors.items()))
            raise UpdateFailed(f"portal: contract {number}: {error}")

        # The history push is a nice-to-have: never let a recorder hiccup discard
        # snapshots we already fetched successfully (or fail the initial setup).
        for snapshot in result.snapshots.values():
            try:
                self._import_statistics(snapshot)
            except Exception:  # noqa: BLE001 — best-effort history import
                _LOGGER.exception(
                    "Statistics import failed for contract %s; continuing without it.",
                    snapshot.contract.contract_number,
                )

        return result.snapshots

    async def _last_stored(self, contract_number: str, series: str) -> Optional[date]:
        """The day of the newest point the recorder holds of this series, if any."""
        statistic_id = _consumption_id(series, contract_number)
        try:
            last = await get_instance(self.hass).async_add_executor_job(
                get_last_statistics, self.hass, 1, statistic_id, False, {"state"}
            )
        except Exception:  # noqa: BLE001 - unsure counts as stored long ago: no
            # needless backfill, and no reason to distrust the billed reading.
            _LOGGER.exception("Could not check stored statistics for %s", statistic_id)
            return date.min
        points = last.get(statistic_id)
        if not points:
            return None
        return datetime.fromtimestamp(points[0]["start"], timezone.utc).date()

    def _import_statistics(self, snap: Snapshot) -> None:
        """Push the fetched history into HA's recorder — every cycle, not once.

        Re-pushing the whole window is idempotent: `async_add_external_statistics`
        overwrites points sharing a `start` and leaves older ones alone.
        """
        cnum = snap.contract.contract_number
        if not (snap.caudales or snap.daily or snap.monthly or snap.hourly):
            return

        slug = _slug(cnum)
        if snap.hourly:
            import_hourly_sum_series(
                self.hass,
                statistic_id=_consumption_id("hourly", cnum),
                name=f"Veolia {cnum} hourly consumption",
                unit_of_measurement="m³",
                hourly_values=[(h.start, h.lectura_m3) for h in snap.hourly],
            )
        if snap.caudales:
            import_daily_series(
                self.hass,
                statistic_id=f"{STATS_SOURCE}:flow_qmax_{slug}",
                name=f"Veolia {cnum} daily peak flow",
                unit_of_measurement="m³/h",
                daily_values=[(c.fecha, c.q_max_m3h) for c in snap.caudales],
            )
        if snap.daily:
            import_daily_series(
                self.hass,
                statistic_id=_consumption_id("daily", cnum),
                name=f"Veolia {cnum} daily consumption",
                unit_of_measurement="m³",
                daily_values=[(d.fecha, d.consumo_m3) for d in snap.daily],
            )
            import_daily_series(
                self.hass,
                statistic_id=f"{STATS_SOURCE}:meter_index_{slug}",
                name=f"Veolia {cnum} meter index",
                unit_of_measurement="m³",
                daily_values=[(d.fecha, d.lectura_m3) for d in snap.daily],
            )
        if snap.monthly:
            import_daily_series(
                self.hass,
                statistic_id=_consumption_id("monthly", cnum),
                name=f"Veolia {cnum} monthly consumption",
                unit_of_measurement="m³",
                daily_values=[(date(m.year, m.month, 1), m.consumo_m3) for m in snap.monthly],
            )


def _consumption_id(series: str, contract_number: str) -> str:
    """Statistic id of a consumption series; `_last_stored` checks the same ids."""
    return f"{STATS_SOURCE}:{series}_consumption_{_slug(contract_number)}"


def _slug(contract_number: str) -> str:
    return "".join(c if c.isalnum() else "_" for c in contract_number).lower() or "unknown"
