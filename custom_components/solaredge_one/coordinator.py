"""Adaptive, credit-budgeted data update coordinator for SolarEdge ONE.

A single coordinator that paces itself to the monthly credit budget. Each cycle
it fetches the site overview + power + alerts (3 credits), records the spend in a
persisted ledger, then recomputes its next interval from the credits still
available for the rest of the month (see ``aiosolaredge_one.budget``). It slows
down at night, backs off exponentially on HTTP 429, and raises a repair issue if
projected month-end spend would exceed the budget.

The slow lifetime / year-to-date / month-to-date energy totals come from a
separate ``/energy`` fetch, throttled to ``ENERGY_REFRESH_INTERVAL`` and skipped
at night, and cached between polls so they add only a couple of credits per hour.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, cast

from aiosolaredge_one import (
    BudgetPlan,
    CreditLedger,
    EnvironmentalBenefits,
    SiteOverview,
    SolarEdgeAuthError,
    SolarEdgeError,
    SolarEdgeNotFoundError,
    SolarEdgeOneClient,
    SolarEdgeRateLimitError,
    TimeSeries,
    TimeValue,
    backoff_interval,
    plan_interval,
    project_month_end_usage,
)

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import issue_registry as ir, sun
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (
    ACCOUNT_BALANCE_REFRESH_INTERVAL,
    BACKOFF_BASE,
    BACKOFF_CAP,
    CONF_CALLS_PER_MINUTE,
    CONF_SAFETY_FACTOR,
    CREDITS_PER_CYCLE,
    DEFAULT_CALLS_PER_MINUTE,
    DEFAULT_SAFETY_FACTOR,
    DOMAIN,
    ENERGY_REFRESH_INTERVAL,
    ISSUE_OVER_BUDGET,
    LOGGER,
    MAX_INTERVAL,
    MIN_INTERVAL,
    NIGHT_FACTOR,
)
from .store import save_ledger

if TYPE_CHECKING:
    # Type-only import to avoid a runtime cycle (__init__ imports this module).
    from . import SolarEdgeOneConfigEntry


async def get_ev_charger_telemetry(
    client: SolarEdgeOneClient, site_id: int
) -> dict[str, Any]:
    """Get EV charger telemetry with a fallback for older aiosolaredge-one."""
    if hasattr(client, "get_ev_charger_telemetry"):
        return await client.get_ev_charger_telemetry(site_id)

    data = await client._get(  # noqa: SLF001
        f"/sites/{site_id}/ev-chargers/telemetry",
        {"resolution": "QUARTER_HOUR"},
    )
    return cast("dict[str, Any]", data) if isinstance(data, dict) else {}


async def get_account_credit_balance(
    client: SolarEdgeOneClient,
) -> dict[str, Any]:
    """Get account-level credit balance without using the local call ledger."""
    get_balance = getattr(client, "get_account_credit_balance", None)
    if callable(get_balance):
        raw = await get_balance()
    else:
        get_raw = getattr(client, "_get", None)
        if not callable(get_raw):
            return {}
        raw = await get_raw("/account/credit-balance", {})
    return cast("dict[str, Any]", raw) if isinstance(raw, dict) else {}


@dataclass(slots=True)
class EnergyTotals:
    """Slow-moving cumulative energy figures derived from ``/energy``.

    All in Wh. ``None`` means "not (yet) available" — e.g. a plan/site that does
    not expose ``/energy``, or before the first refresh.
    """

    lifetime: float | None = None
    year_to_date: float | None = None
    month_to_date: float | None = None


@dataclass(slots=True)
class StorageState:
    """Battery telemetry snapshot derived from ``/storage/telemetry``.

    All fields default to ``None`` — the live v2 storage payload shape has not
    been captured yet, so parsing is best-effort (see ``parse_storage_state``)
    and a PV-only or unrecognised payload simply yields an empty snapshot. Powers
    are in W, energies in Wh, state of charge in %.
    """

    state_of_charge: float | None = None
    charge_power: float | None = None
    discharge_power: float | None = None
    remaining_energy: float | None = None
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class EVChargerData:
    """Per-EV-charger charging telemetry snapshot.

    Both fields are in Wh/W as per the Site EV Charger Telemetry API:
    ``power`` is the average charging power (W) of the most recent window, and
    ``energy`` is the sum of raw samples (Wh) up to the start of that window.
    ``None`` means the charger reported no value for the current interval (idle,
    offline, or a charger the API dropped from the response).
    """

    power: float | None = None
    energy: float | None = None
    serial_number: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class SolarEdgeOneData:
    """Container for the data fetched each update cycle."""

    overview: SiteOverview
    power: TimeSeries
    alerts: list[dict[str, Any]]
    energy: EnergyTotals = field(default_factory=EnergyTotals)
    environmental: EnvironmentalBenefits = field(default_factory=EnvironmentalBenefits)
    storage: StorageState = field(default_factory=StorageState)
    ev_chargers: dict[str, EVChargerData] = field(default_factory=dict)


def _month_bounds(now: datetime) -> tuple[datetime, datetime]:
    """Return (start_of_this_month, start_of_next_month) in UTC."""
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    if start.month == 12:
        nxt = start.replace(year=start.year + 1, month=1)
    else:
        nxt = start.replace(month=start.month + 1)
    return start, nxt


def _as_float(value: Any) -> float | None:
    """Coerce a scalar (or a {timestamp,value} point) to float, else ``None``."""
    if isinstance(value, TimeValue):
        value = value.value
    if isinstance(value, dict):
        value = value.get("value")
    if isinstance(value, bool) or value is None:
        return None
    try:
        return float(value)
    except TypeError, ValueError:
        return None


def _as_int(value: Any) -> int | None:
    """Coerce a numeric API value to an integer."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(value)
    except TypeError, ValueError:
        return None


def _parse_cycle_datetime(value: Any) -> datetime | None:
    """Parse an ISO-8601 or epoch billing-cycle boundary."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        timestamp = float(value)
        if timestamp > 10_000_000_000:
            timestamp /= 1000
        try:
            return datetime.fromtimestamp(timestamp, tz=UTC)
        except OverflowError, OSError, ValueError:
            return None
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return (
        parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
    )


def _find_balance_value(raw: dict[str, Any], key: str) -> Any:
    """Find an exact balance field in a nested response."""
    wanted = key.lower()

    def _walk(node: Any) -> Any:
        if isinstance(node, dict):
            for key, value in node.items():
                if str(key).lower() == wanted:
                    return value
            for value in node.values():
                found = _walk(value)
                if found is not None:
                    return found
        elif isinstance(node, list):
            for value in node:
                found = _walk(value)
                if found is not None:
                    return found
        return None

    return _walk(raw)


def _deep_find_latest(obj: Any, keys: tuple[str, ...]) -> float | None:
    """Best-effort search of a nested payload for the latest value of a metric.

    The live v2 storage telemetry shape is uncaptured, so rather than assume a
    layout we walk the whole structure looking for any of ``keys`` (case-
    insensitive). Both shapes are handled: a metric held directly (as a scalar or
    a ``{timestamp, value}`` series), and a metric that is a key inside each point
    of a telemetry list. Payloads are assumed chronological, so the last match
    encountered wins. Returns ``None`` when nothing matches — an unrecognised
    payload then yields no sensors.
    """
    wanted = {k.lower() for k in keys}
    latest: float | None = None

    def _consider(value: Any) -> None:
        nonlocal latest
        candidates = value if isinstance(value, list) else [value]
        for candidate in candidates:
            found = _as_float(candidate)
            if found is not None:
                latest = found

    def _walk(node: Any) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key.lower() in wanted:
                    _consider(value)
            for value in node.values():
                _walk(value)
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    _walk(obj)
    return latest


def parse_storage_state(raw: dict[str, Any]) -> StorageState:
    """Best-effort extraction of the battery metrics from raw storage telemetry.

    Key aliases cover both the v1 field names and the likely v2 renames; the true
    v2 shape is captured in diagnostics for later refinement.
    """
    return StorageState(
        state_of_charge=_deep_find_latest(
            raw, ("stateOfEnergy", "batteryPercentageState", "stateOfCharge", "soc")
        ),
        charge_power=_deep_find_latest(raw, ("chargePower", "charging", "powerCharge")),
        discharge_power=_deep_find_latest(
            raw, ("dischargePower", "discharging", "powerDischarge")
        ),
        remaining_energy=_deep_find_latest(
            raw, ("remainingEnergy", "availableEnergy", "batteryRemainingEnergy")
        ),
        raw=raw,
    )


class SolarEdgeOneCoordinator(DataUpdateCoordinator[SolarEdgeOneData]):
    """Fetch data for a single SolarEdge site, paced to the credit budget."""

    config_entry: SolarEdgeOneConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: SolarEdgeOneConfigEntry,
        client: SolarEdgeOneClient,
        site_id: int,
        ledger: CreditLedger,
        store: Store[dict[str, object]],
        *,
        install_date: str | None = None,
        has_battery: bool = False,
        ev_charger_serials: tuple[str, ...] = (),
    ) -> None:
        super().__init__(
            hass,
            LOGGER,
            config_entry=config_entry,
            name=f"{DOMAIN}_{site_id}",
            update_interval=MIN_INTERVAL,
        )
        self.client = client
        self.site_id = site_id
        self.ledger = ledger
        self._store = store
        self._backoff_attempt = 0
        self._has_battery = has_battery
        self._ev_charger_serials = tuple(ev_charger_serials)
        self._credit_cycle_start: datetime | None = None
        self._credit_cycle_end: datetime | None = None
        self._credit_remaining: int | None = None
        self._credit_balance_fetched_at: datetime | None = None
        # Slow-moving energy totals: cached between polls, refreshed on a throttle.
        self._energy: EnergyTotals | None = None
        self._energy_fetched_at: datetime | None = None
        # ``None`` = not yet resolved (triggers a one-off /sites lookup); ``""`` =
        # resolved-but-unknown. Seeded from /sites/{id} details at setup.
        self._install_date: str | None = install_date
        # TOTAL-resolution lifetime is unverified against the live site; once it
        # returns nothing we stop relying on it and use the YEAR fallback.
        self._total_unsupported = False
        # Slow-moving environmental benefits: same throttle as the energy totals.
        self._environmental: EnvironmentalBenefits | None = None
        self._environmental_fetched_at: datetime | None = None

    # -- config -> pacing plan ----------------------------------------------
    def _build_plan(self) -> BudgetPlan:
        """Assemble the pacing plan from config data + options (options win)."""
        entry = self.config_entry

        def _opt(key: str, default: Any) -> Any:
            return entry.options.get(key, entry.data.get(key, default))

        # A battery adds a storage-telemetry call, and each EV charger adds one
        # telemetry call, to every cycle; count them so the pacing projection
        # stays honest for sites with either.
        credits_per_cycle = (
            CREDITS_PER_CYCLE
            + (1 if self._has_battery else 0)
            + (1 if self._ev_charger_serials else 0)
        )
        return BudgetPlan(
            monthly_budget=self.ledger.monthly_budget,
            calls_per_minute=int(_opt(CONF_CALLS_PER_MINUTE, DEFAULT_CALLS_PER_MINUTE)),
            credits_per_cycle=credits_per_cycle,
            safety_factor=float(_opt(CONF_SAFETY_FACTOR, DEFAULT_SAFETY_FACTOR)),
            night_factor=NIGHT_FACTOR,
            min_interval=MIN_INTERVAL.total_seconds(),
            max_interval=MAX_INTERVAL.total_seconds(),
        )

    def _is_night(self) -> bool:
        try:
            return not sun.is_up(self.hass)
        except Exception:  # noqa: BLE001 - sun may be unavailable; treat as day
            return False

    # -- scheduling ---------------------------------------------------------
    def _apply_backoff(self, retry_after: float | None) -> None:
        self._backoff_attempt += 1
        seconds = backoff_interval(
            self._backoff_attempt,
            base=BACKOFF_BASE.total_seconds(),
            cap=BACKOFF_CAP.total_seconds(),
            retry_after=retry_after,
        )
        self.update_interval = timedelta(seconds=seconds)
        LOGGER.warning(
            "SolarEdge rate limit hit for site %s; backing off %.0fs (attempt %d)",
            self.site_id,
            seconds,
            self._backoff_attempt,
        )

    def _reschedule(self) -> None:
        """Set the next interval from remaining budget + time of day."""
        plan = self._build_plan()
        now = datetime.now(UTC)
        month_start, month_end = _month_bounds(now)
        cycle_start = self._credit_cycle_start or month_start
        cycle_end = self._credit_cycle_end or month_end
        if cycle_end <= now:
            cycle_end = month_end
        seconds_until_reset = max(0.0, (cycle_end - now).total_seconds())
        elapsed = max(0.0, (now - cycle_start).total_seconds())
        total = max(1.0, (cycle_end - cycle_start).total_seconds())

        remaining = (
            self._credit_remaining
            if self._credit_remaining is not None
            else self.ledger.remaining(now=now)
        )
        used = plan.monthly_budget - remaining
        interval = plan_interval(
            plan,
            used_this_month=used,
            seconds_until_reset=seconds_until_reset,
            is_night=self._is_night(),
        )
        self.update_interval = timedelta(seconds=interval)

        self._update_budget_issue(plan, used=used, elapsed=elapsed, total=total)

    def _update_budget_issue(
        self, plan: BudgetPlan, *, used: int, elapsed: float, total: float
    ) -> None:
        """Raise/clear a repair issue based on projected month-end spend."""
        projected = project_month_end_usage(
            used_this_month=used, elapsed_seconds=elapsed, total_seconds=total
        )
        issue_id = f"{ISSUE_OVER_BUDGET}_{self.config_entry.entry_id}"
        if projected > plan.monthly_budget:
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=ISSUE_OVER_BUDGET,
                translation_placeholders={
                    "projected": str(round(projected)),
                    "budget": str(plan.monthly_budget),
                },
            )
        else:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)

    # -- fetch --------------------------------------------------------------
    async def _async_update_data(self) -> SolarEdgeOneData:
        now = datetime.now(UTC)
        try:
            await self._sync_credit_balance()
            overview = await self.client.get_site_overview(self.site_id)
            power = await self.client.get_power(self.site_id)
            alerts = await self._fetch_alerts()
            energy = await self._maybe_fetch_energy(now)
            environmental = await self._maybe_fetch_environmental(now)
            storage = await self._fetch_storage()
            ev_chargers = await self._fetch_ev_chargers(tuple(self._ev_charger_serials))
        except SolarEdgeAuthError as err:
            raise ConfigEntryAuthFailed("Invalid SolarEdge API credentials") from err
        except SolarEdgeRateLimitError as err:
            self._apply_backoff(err.retry_after)
            raise UpdateFailed(f"Rate limited by SolarEdge: {err}") from err
        except SolarEdgeError as err:
            raise UpdateFailed(f"Error communicating with SolarEdge: {err}") from err

        # Success: clear any backoff, persist the ledger, re-pace, guard budget.
        self._backoff_attempt = 0
        await save_ledger(self._store, self.ledger)
        self._reschedule()
        return SolarEdgeOneData(
            overview=overview,
            power=power,
            alerts=alerts,
            energy=energy,
            environmental=environmental,
            storage=storage,
            ev_chargers=ev_chargers,
        )

    async def _sync_credit_balance(self) -> None:
        """Synchronize ledger counters from the account-level free balance API."""
        now = datetime.now(UTC)
        if (
            self._credit_balance_fetched_at is not None
            and now - self._credit_balance_fetched_at < ACCOUNT_BALANCE_REFRESH_INTERVAL
        ):
            return
        self._credit_balance_fetched_at = now
        try:
            raw = await get_account_credit_balance(self.client)
        except SolarEdgeNotFoundError:
            return
        except SolarEdgeAuthError, SolarEdgeRateLimitError:
            raise
        except AttributeError, TypeError:
            return
        except SolarEdgeError as err:
            LOGGER.debug(
                "Could not fetch account credit balance for site %s: %s",
                self.site_id,
                err,
            )
            return

        if not isinstance(raw, dict):
            return
        balance = raw.get("creditBalance")
        if not isinstance(balance, dict):
            balance = raw.get("balance")
        if not isinstance(balance, dict):
            balance = raw

        allocated = _as_int(_find_balance_value(balance, "allocated"))
        consumed = _as_int(_find_balance_value(balance, "consumed"))
        remaining = _as_int(_find_balance_value(balance, "remaining"))
        cycle_start = _parse_cycle_datetime(
            _find_balance_value(
                raw,
                "cycleStart",
            )
        )
        cycle_end = _parse_cycle_datetime(
            _find_balance_value(
                raw,
                "cycleEnd",
            )
        )
        if allocated is not None:
            self.ledger.monthly_budget = allocated
        if consumed is not None:
            self.ledger.used = consumed
        elif allocated is not None and remaining is not None:
            self.ledger.used = max(0, allocated - remaining)
        if remaining is not None:
            self._credit_remaining = remaining
        elif allocated is not None and consumed is not None:
            self._credit_remaining = max(0, allocated - consumed)
        if cycle_start is not None:
            self._credit_cycle_start = cycle_start
        if cycle_end is not None:
            self._credit_cycle_end = cycle_end
        self.ledger.month = datetime.now(UTC).strftime("%Y-%m")

    async def _fetch_alerts(self) -> list[dict[str, Any]]:
        """Fetch alerts, tolerating sites/plans that don't expose the endpoint."""
        try:
            return await self.client.get_alerts(self.site_id)
        except SolarEdgeNotFoundError:
            return []

    # -- slow energy totals (lifetime / this-year / this-month) -------------
    async def _maybe_fetch_energy(self, now: datetime) -> EnergyTotals:
        """Refresh the slow energy totals on a throttle; else reuse the cache.

        These come from ``/energy`` (separate from the per-cycle overview) and
        move slowly, so we fetch at most every ``ENERGY_REFRESH_INTERVAL`` and
        skip at night. Rate-limit / auth errors propagate (so the normal backoff
        and reauth paths apply); a missing endpoint or transient error just
        leaves the last known values in place.
        """
        is_night = self._is_night()
        due = not is_night and (
            self._energy is None
            or (
                self._energy_fetched_at is not None
                and now - self._energy_fetched_at >= ENERGY_REFRESH_INTERVAL
            )
        )
        if due:
            try:
                await self._refresh_energy(now)
            except SolarEdgeNotFoundError:
                # Plan/site does not expose /energy — stop trying, no sensors.
                self._energy = EnergyTotals()
                self._energy_fetched_at = now
            except SolarEdgeAuthError, SolarEdgeRateLimitError:
                raise
            except SolarEdgeError as err:
                LOGGER.debug(
                    "Energy totals refresh failed for site %s: %s", self.site_id, err
                )
        return self._energy or EnergyTotals()

    async def _refresh_energy(self, now: datetime) -> None:
        """Refresh lifetime + year-to-date + month-to-date from ``/energy``.

        Two calls in the common case: a ``resolution=TOTAL`` call (the v2 way to
        get a single lifetime bucket) plus a MONTH call spanning the current year
        whose sum is year-to-date and whose current-month bucket is
        month-to-date. TOTAL is unverified against the live site, so if it yields
        nothing we fall back to summing a YEAR call and stop calling TOTAL.
        """
        await self._ensure_install_date()
        start = self._lifetime_window_start(now)

        lifetime = await self._fetch_lifetime(start, now)

        # MONTH resolution across this year: sum = year-to-date, the current
        # month's bucket = month-to-date.
        year_start = now.replace(
            month=1, day=1, hour=0, minute=0, second=0, microsecond=0
        )
        monthly = await self.client.get_energy(
            self.site_id, date_from=year_start, date_to=now, resolution="MONTH"
        )
        year_to_date = monthly.total if monthly.non_null_values else None
        month_to_date = self._bucket_prefix(monthly, now.strftime("%Y-%m"))

        self._energy = EnergyTotals(
            lifetime=lifetime,
            year_to_date=year_to_date,
            month_to_date=month_to_date,
        )
        self._energy_fetched_at = now

    async def _fetch_lifetime(self, start: datetime, now: datetime) -> float | None:
        """Lifetime Wh via ``resolution=TOTAL``, falling back to a YEAR sum."""
        if not self._total_unsupported:
            try:
                total = await self.client.get_lifetime_energy(
                    self.site_id, date_from=start, date_to=now
                )
            except SolarEdgeNotFoundError:
                self._total_unsupported = True
            else:
                if total.non_null_values:
                    return total.total
                # Empty payload: TOTAL isn't giving us anything useful here.
                self._total_unsupported = True

        yearly = await self.client.get_energy(
            self.site_id, date_from=start, date_to=now, resolution="YEAR"
        )
        return yearly.total if yearly.non_null_values else None

    async def _ensure_install_date(self) -> None:
        """Look up the site's installation date once (for the lifetime window)."""
        if self._install_date is not None:
            return
        self._install_date = ""  # mark resolved even if we can't find it
        for site in await self.client.get_sites():
            if site.site_id == self.site_id:
                self._install_date = site.installation_date or ""
                return

    def _lifetime_window_start(self, now: datetime) -> datetime:
        try:
            return datetime.strptime(
                (self._install_date or "")[:10], "%Y-%m-%d"
            ).replace(tzinfo=UTC)
        except ValueError:
            # Unknown install date: look back far enough to cover any real system.
            return datetime(now.year - 20, 1, 1, tzinfo=UTC)

    @staticmethod
    def _bucket_prefix(series: TimeSeries, prefix: str) -> float | None:
        """Value of the first non-null bucket whose timestamp starts with ``prefix``."""
        for value in series.values:
            if value.value is not None and value.timestamp.startswith(prefix):
                return value.value
        return None

    # -- environmental benefits (CO2 saved / EV miles) ----------------------
    async def _maybe_fetch_environmental(self, now: datetime) -> EnvironmentalBenefits:
        """Refresh environmental benefits on the energy throttle; else reuse cache."""
        is_night = self._is_night()
        due = not is_night and (
            self._environmental is None
            or (
                self._environmental_fetched_at is not None
                and now - self._environmental_fetched_at >= ENERGY_REFRESH_INTERVAL
            )
        )
        if due:
            try:
                self._environmental = await self.client.get_environmental_benefits(
                    self.site_id, unit="METRIC"
                )
                self._environmental_fetched_at = now
            except SolarEdgeNotFoundError:
                self._environmental = EnvironmentalBenefits()
                self._environmental_fetched_at = now
            except SolarEdgeAuthError, SolarEdgeRateLimitError:
                raise
            except SolarEdgeError as err:
                LOGGER.debug(
                    "Environmental benefits refresh failed for site %s: %s",
                    self.site_id,
                    err,
                )
        return self._environmental or EnvironmentalBenefits()

    # -- battery telemetry --------------------------------------------------
    async def _fetch_storage(self) -> StorageState:
        """Fetch battery telemetry when the site has a battery; else empty.

        Fetched every cycle (it changes minute-to-minute, unlike the energy
        totals). Gated on battery presence so PV-only sites never spend a credit
        here, and tolerant of a missing endpoint / unrecognised payload.
        """
        if not self._has_battery:
            return StorageState()
        try:
            raw = await self.client.get_storage_telemetry(self.site_id)
        except SolarEdgeNotFoundError:
            return StorageState()
        except SolarEdgeAuthError, SolarEdgeRateLimitError:
            raise
        except SolarEdgeError as err:
            LOGGER.debug(
                "Storage telemetry fetch failed for site %s: %s", self.site_id, err
            )
            return StorageState()
        return parse_storage_state(raw)

    # -- EV charger telemetry ----------------------------------------------
    async def _fetch_ev_chargers(
        self, serials: tuple[str, ...]
    ) -> dict[str, EVChargerData]:
        """Fetch site-wide charging telemetry in one API call per cycle."""
        if not serials:
            return {}
        try:
            raw = await get_ev_charger_telemetry(self.client, self.site_id)
        except SolarEdgeNotFoundError:
            return {}
        except SolarEdgeAuthError:
            raise
        except SolarEdgeRateLimitError:
            raise
        except SolarEdgeError as err:
            LOGGER.debug(
                "EV charger telemetry fetch failed for site %s: %s",
                self.site_id,
                err,
            )
            return {}

        result: dict[str, EVChargerData] = {}
        for serial in serials:
            charger_raw = _ev_charger_payload(raw, serial)
            if charger_raw:
                result[serial] = self.parse_ev_charger_state(charger_raw, serial)
        return result

    @staticmethod
    def parse_ev_charger_state(raw: dict[str, Any], serial: str) -> EVChargerData:
        """Best-effort extraction of charging metrics from raw charger telemetry.

        The EV Charger model carries ``chargingPower`` and ``chargingEnergy`` as
        their own ``metric`` objects, each with ``unit`` and ``values``. We prefer
        those when present and fall back to a shallow ``{timestamp, value}``
        search so an unrecognised payload still yields something. Powers in W,
        energies in Wh.
        """
        power_metric = raw.get("chargingPower") or {}
        energy_metric = raw.get("chargingEnergy") or {}
        power = _as_float(_latest_series_value(power_metric))
        energy = _as_float(_latest_series_value(energy_metric))
        return EVChargerData(
            power=power,
            energy=energy,
            serial_number=serial,
            raw=raw,
        )


def _ev_charger_payload(raw: dict[str, Any], serial: str) -> dict[str, Any]:
    """Extract one charger payload from a direct or serial-keyed response."""
    if "chargingPower" in raw or "chargingEnergy" in raw:
        return raw

    for key in ("evChargers", "ev_chargers", "chargers"):
        container = raw.get(key)
        if isinstance(container, dict):
            for serial_key, payload in container.items():
                if serial_key == serial and isinstance(payload, dict):
                    return payload
        elif isinstance(container, list):
            for payload in container:
                if not isinstance(payload, dict):
                    continue
                payload_serial = payload.get("serialNumber") or payload.get("serial")
                if payload_serial == serial:
                    return payload

    if serial in raw and isinstance(raw[serial], dict):
        return raw[serial]
    return {}


def _latest_series_value(metric: dict[str, Any]) -> TimeValue | None:
    """Latest non-null value from a metric with a ``values`` series.

    Returns the most recent ``{timestamp, value}`` point (or ``None`` when the
    metric is empty / has no points). Callers coerce to ``float | None``.
    """

    def _points(metric: dict[str, Any]) -> list[TimeValue]:
        points: list[TimeValue] = []
        for value in metric.get("values", []):
            if not isinstance(value, dict):
                continue
            point = TimeValue.from_dict(value)
            if point.value is not None:
                points.append(point)
        return points

    points = _points(metric)
    if not points:
        return None
    return max(points, key=lambda v: v.timestamp)
