"""Runs the controller inside Home Assistant.

Every minute, and shortly after any thermometer, the boiler or the flow
temperature changes, the coordinator gathers the inputs, runs one tick of the
controller and, unless dry run is on, applies the decision.

In dry run nothing is sent to the boiler or the TRVs. The coordinator keeps a
simulated boiler and radiator state instead, so hold times, minimum on/off
times and the decisions shown on the dashboard behave as they would live.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from homeassistant.const import ATTR_ENTITY_ID, STATE_ON
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    ACTION_IGNORE_WINDOW,
    ACTION_KEEP_GOING,
    ACTION_TURN_OFF,
    MAX_ATTEMPTS,
    QUIET_AFTER_SECONDS,
    SIGNAL_UPDATE,
    TICK_SECONDS,
    STARTUP_GRACE_SECONDS,
    VERIFY_AFTER_SECONDS,
)
from .sensors import ReadingFilter
from .controller import WindowDetector, radiator_output_w, tick
from .energy import EnergyLedger, complete_days, plausible_gas, suggest_flow
from .learning import ZoneLearning, estimate
from .model import Config, Decision, Inputs, Mode, Notification, Override, Reading, State
from .store import config_to_dict, state_to_dict

_LOGGER = logging.getLogger(__name__)


def _slug(text: str) -> str:
    return "".join(c if c.isalnum() else "_" for c in text.lower()).strip("_")


def _local_date(now: float, days: int = 0) -> str:
    """Home Assistant's local date (its time zone, not the machine's), as YYYY-MM-DD."""
    return (dt_util.as_local(dt_util.utc_from_timestamp(now)) + timedelta(days=days)).strftime("%Y-%m-%d")


def _duration(seconds: float) -> str:
    minutes = int(round(seconds / 60))
    if minutes < 60:
        return f"{minutes} min"
    return f"{minutes // 60} h {minutes % 60:02d} min"


@dataclass
class GasSources:
    """Where gas use and the tariff come from (set in the integration's options)."""

    meter: str = ""  # cumulative kWh sensor (total_increasing): the primary source
    today: str = ""  # optional: kWh so far today, used when the meter's midnight reading is unknown
    unit_rate: str = ""  # £/kWh
    standing: str = ""  # £/day
    power: str = ""  # optional: gas kW now (shown only)
    fallback_statistic: str = ""  # optional: e.g. bright_meter:gas_consumption, for days the meter lacks


BACKFILL_DAYS = 14
HISTORY_DAYS = 7  # boiler time rebuilt from the recorder at startup (it keeps 10 days by default)
GAS_REFRESH_DELAY_S = 300  # the recorder writes each hour's statistic just after the hour


@dataclass
class Pending:
    """A TRV command waiting to be checked."""

    target: float
    due: float
    attempts: int = 1


@dataclass
class Runtime:
    mode: Mode = Mode.AUTO
    profile: str = ""
    dry_run: bool = True
    overrides: list[Override] = field(default_factory=list)


class SmartHeatingCoordinator:
    def __init__(self, hass: HomeAssistant, store: Store, config: Config, runtime: Runtime,
                 boiler: str, flow_source: str, notify: str,
                 learning: dict[str, ZoneLearning] | None = None,
                 energy: EnergyLedger | None = None,
                 gas: GasSources | None = None) -> None:
        self.hass = hass
        self.store = store
        self.config = config
        self.runtime = runtime
        self.boiler = boiler
        self.flow_source = flow_source
        self.notify = notify

        self.state = State()
        self.decision: Decision | None = None
        self.recent_notifications: list[dict[str, Any]] = []

        # What each TRV was last told (live) or would have been told (dry run)
        self.radiator_open: dict[str, bool] = {}
        self.radiator_changed: dict[str, float] = {}
        self.pending: dict[str, Pending] = {}
        self.faulty: set[str] = set()
        self.drift_notified: set[str] = set()

        # Simulated boiler, used in dry run
        self.sim_boiler_on = False
        self.sim_boiler_changed = 0.0

        self.windows: dict[str, WindowDetector] = {}
        self.filters: dict[str, ReadingFilter] = {}
        self.window_ignored: dict[str, float] = {}

        self.learning: dict[str, ZoneLearning] = learning or {}
        self.energy: EnergyLedger = energy or EnergyLedger()
        self.gas = gas or GasSources()
        self._gas_hour: int | None = None  # hour whose statistics were last read
        self._meter_midnight: dict[str, float] = {}  # local date -> meter reading at its start
        self._tariff: dict[str, float] = {}  # last good unit rate / standing charge
        self._energy_t: float | None = None
        self._forecast_temps: list[tuple[str, float]] = []
        self._forecast_fetched = 0.0
        self.energy_cache: dict = {}
        self._last_hour: int | None = None
        self._boiler_wanted: bool | None = None  # last decision, for on/off notifications
        self._boiler_on_since: float | None = None
        self._energy_boiler: bool | None = None  # real boiler state last tick, to count runs
        self._summary_date: str | None = None  # day the daily summary was last sent

        self._unsubs: list = []
        self._soon_unsub = None

    # ------------------------------------------------------------ lifecycle

    async def async_start(self) -> None:
        self.started = time.time()
        self._sync_from_trvs()
        self._rebuild_windows()
        self._unsubs.append(async_track_time_interval(
            self.hass, self._handle_interval, timedelta(seconds=TICK_SECONDS)))
        self._track_entities()
        self._unsubs.append(self.hass.bus.async_listen(
            "mobile_app_notification_action", self._handle_notification_action))
        await self._rebuild_boiler_time(time.time())
        await self.async_tick()

    async def _boiler_history(self, start: float, end: float) -> list[tuple[float, bool]] | None:
        """The boiler switch's on/off history, oldest first, starting with its state at ``start``.

        None if the recorder isn't there or can't be read.
        """
        if "recorder" not in self.hass.config.components:
            return None
        from homeassistant.components.recorder import get_instance
        from homeassistant.components.recorder.history import state_changes_during_period

        try:
            result = await get_instance(self.hass).async_add_executor_job(
                lambda: state_changes_during_period(
                    self.hass, dt_util.utc_from_timestamp(start), dt_util.utc_from_timestamp(end),
                    self.boiler, no_attributes=True, include_start_time_state=True))
        except Exception as err:  # noqa: BLE001 - boiler history is a nicety; heating must go on
            _LOGGER.warning("Could not read the history of %s: %s", self.boiler, err)
            return None
        return [(max(st.last_changed.timestamp(), start), st.state == STATE_ON)
                for st in result.get(self.boiler, [])]

    async def _rebuild_boiler_time(self, now: float) -> None:
        """Rebuild recent boiler time from the recorder, so a restart or reload loses no runs."""
        start = dt_util.start_of_local_day(
            dt_util.utc_from_timestamp(now) - timedelta(days=HISTORY_DAYS)).timestamp()
        changes = await self._boiler_history(start, now)
        if changes:
            self.energy.rebuild_from_history(changes, now, dt_util.DEFAULT_TIME_ZONE)
            # Live tracking carries on from here, without counting this stretch again
            self._energy_t = now
            self._energy_boiler = changes[-1][1]
            rec = self.energy.days.get(_local_date(now))
            _LOGGER.debug("Boiler time today rebuilt from history: %.2f h over %d runs",
                          rec.hours if rec else 0.0, rec.runs if rec else 0)

    async def async_stop(self) -> None:
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        if self._soon_unsub:
            self._soon_unsub()
            self._soon_unsub = None
        await self.async_save()  # the ledger and learning are otherwise saved hourly

    def _track_entities(self) -> None:
        watched = [z.thermometer for z in self.config.zones.values()] + [self.boiler, self.flow_source]
        self._unsubs.append(async_track_state_change_event(self.hass, watched, self._handle_state_change))

    def _sync_from_trvs(self) -> None:
        """Start from what the TRVs are actually set to."""
        for name, rad in self.config.radiators.items():
            st = self.hass.states.get(rad.trv)
            target = st.attributes.get("temperature") if st else None
            self.radiator_open[name] = target is not None and float(target) >= self.config.settings.open_temp - 1
            self.radiator_changed.setdefault(name, 0.0)

    def _rebuild_windows(self) -> None:
        self.windows = {
            z.name: WindowDetector(z.window_drop, z.window_window_s)
            for z in self.config.zones.values() if z.window_detection
        }

    async def async_reload_config(self, config: Config) -> None:
        """Called after the setup panel or a service changes the configuration."""
        self.config = config
        if self.runtime.profile not in config.profiles:
            self.runtime.profile = next(iter(config.profiles))
        self.runtime.overrides = [o for o in self.runtime.overrides if o.zone in config.zones]
        self.faulty &= set(config.radiators)
        self.pending = {k: v for k, v in self.pending.items() if k in config.radiators}
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        self._sync_from_trvs()
        self._rebuild_windows()
        self._unsubs.append(async_track_time_interval(
            self.hass, self._handle_interval, timedelta(seconds=TICK_SECONDS)))
        self._track_entities()
        self._unsubs.append(self.hass.bus.async_listen(
            "mobile_app_notification_action", self._handle_notification_action))
        await self.async_save()
        await self.async_tick()

    async def async_save(self) -> None:
        data = {
            "config": config_to_dict(self.config),
            "runtime": state_to_dict(self.runtime.mode, self.runtime.profile, self.runtime.dry_run),
            "learning": {name: zl.to_dict() for name, zl in self.learning.items()},
            "energy": self.energy.to_dict(),
        }
        await self.store.async_save(data)

    # ------------------------------------------------------------ triggers

    async def _handle_interval(self, _now) -> None:
        await self.async_tick()

    @callback
    def _handle_state_change(self, event: Event) -> None:
        entity_id = event.data.get("entity_id")
        new = event.data.get("new_state")
        # Feed window detectors straight away
        for zone in self.config.zones.values():
            if zone.thermometer == entity_id and zone.name in self.windows and new is not None:
                reading = self._reading(entity_id)  # filtered: a glitch must not look like an open window
                if reading.temp is not None:
                    self.windows[zone.name].update(time.time(), reading.temp)
        # Batch bursts of changes into one tick a few seconds later
        if self._soon_unsub is None:
            self._soon_unsub = async_call_later(self.hass, 3, self._handle_soon)

    async def _handle_soon(self, _now) -> None:
        self._soon_unsub = None
        await self.async_tick()

    async def _handle_notification_action(self, event: Event) -> None:
        action = event.data.get("action", "")
        if action == ACTION_TURN_OFF:
            await self.async_set_mode(Mode.OFF)
        elif action == ACTION_KEEP_GOING:
            self.state.all_satisfied_notified = True
        elif action.startswith(ACTION_IGNORE_WINDOW):
            slug = action[len(ACTION_IGNORE_WINDOW):]
            for name, det in self.windows.items():
                if _slug(name) == slug:
                    det.ignore()
                    self.window_ignored[name] = time.time() + 3600
            await self.async_tick()

    # ------------------------------------------------------------ inputs

    def _reading(self, entity_id: str) -> Reading:
        st = self.hass.states.get(entity_id)
        if st is None:
            return Reading(None, None)
        try:
            temp = float(st.state)
        except (TypeError, ValueError):
            temp = None
        reported = (getattr(st, "last_reported", None) or st.last_updated).timestamp()
        if entity_id not in self._thermometers():
            return Reading(temp, reported) if temp is not None else Reading(None, None)
        filt = self.filters.setdefault(entity_id, ReadingFilter())
        if temp is None:
            # unavailable/unknown: keep the last good value; staleness decides when it's offline
            return Reading(*filt.good, live=False) if filt.good else Reading(None, None, live=False)
        before = filt.rejected
        good = filt.feed(temp, reported)
        if filt.rejected != before:
            _LOGGER.info("Ignoring implausible reading %s from %s (using %s)", temp, entity_id,
                         good[0] if good else "nothing yet")
        return Reading(*good) if good else Reading(None, None)

    def _thermometers(self) -> set[str]:
        return {z.thermometer for z in self.config.zones.values()}

    def _flow_temp(self) -> float:
        st = self.hass.states.get(self.flow_source)
        try:
            return float(st.state) if st else 60.0
        except (TypeError, ValueError):
            return 60.0

    def _boiler(self) -> tuple[bool, float]:
        if self.runtime.dry_run:
            return self.sim_boiler_on, self.sim_boiler_changed
        st = self.hass.states.get(self.boiler)
        if st is None:
            return False, 0.0
        return st.state == STATE_ON, st.last_changed.timestamp()

    def _window_states(self, now: float) -> dict[str, bool]:
        out = {}
        for name, det in self.windows.items():
            if self.window_ignored.get(name, 0) > now:
                out[name] = False
            else:
                out[name] = det.is_open(now)
        return out

    def build_inputs(self, now: float | None = None) -> Inputs:
        now = now if now is not None else time.time()
        self.runtime.overrides = [o for o in self.runtime.overrides
                                  if o.expires_at is None or o.expires_at > now]
        if self.runtime.profile not in self.config.profiles:
            self.runtime.profile = next(iter(self.config.profiles))
        boiler_on, boiler_changed = self._boiler()
        return Inputs(
            now=now,
            mode=self.runtime.mode,
            profile=self.runtime.profile,
            flow_temp=self._flow_temp(),
            readings={z.name: self._reading(z.thermometer) for z in self.config.zones.values()},
            boiler_on=boiler_on,
            boiler_changed=boiler_changed,
            radiator_open=dict(self.radiator_open),
            radiator_changed=dict(self.radiator_changed),
            windows=self._window_states(now),
            faulty=set(self.faulty),
            overrides=list(self.runtime.overrides),
        )

    # ------------------------------------------------------------ tick

    async def async_tick(self) -> None:
        now = time.time()
        inputs = self.build_inputs(now)
        previous_windows = {k for k, v in (self.decision.zone_states.items() if self.decision else [])
                            if v == "window"}
        decision, self.state = tick(self.config, inputs, self.state)
        self.decision = decision

        # In Manual mode the decision leaves everything as it is unless a boost is running
        await self._apply(decision, now)
        await self._verify(now)
        await self._check_drift(now)

        for zone, st in decision.zone_states.items():
            if st == "window" and zone not in previous_windows:
                decision.notifications.append(Notification(
                    "window", f"Window open in {zone}?", ["Ignore"]))
        if now - getattr(self, "started", 0) < STARTUP_GRACE_SECONDS:
            # Sensors are still being restored after a restart: don't cry wolf
            if any(n.kind == "sensor_offline" for n in decision.notifications):
                self.state.offline_notified = False
            decision.notifications = [n for n in decision.notifications if n.kind != "sensor_offline"]
        for note in decision.notifications:
            await self._notify(note)

        await self._learn(now)
        await self._track_energy(now)
        await self._notify_boiler(decision, now)
        await self._daily_summary(now)
        async_dispatcher_send(self.hass, SIGNAL_UPDATE)

    # ------------------------------------------------------------ energy

    def _float_state(self, entity_id: str) -> float | None:
        st = self.hass.states.get(entity_id) if entity_id else None
        try:
            return float(st.state) if st else None
        except (TypeError, ValueError):
            return None

    async def _track_energy(self, now: float) -> None:
        s = self.config.settings
        date = _local_date(now)
        real_on = (self.hass.states.get(self.boiler) or None)
        boiler_on = real_on is not None and real_on.state == STATE_ON
        if self._energy_t is not None:
            step = min(now - self._energy_t, 180)  # a gap (restart, outage) isn't counted as recorded
            self.energy.add_tracked(date, step)
            if boiler_on:
                self.energy.add_runtime(date, step)
            self.energy.track_hour(now, step, boiler_on)
        if boiler_on and self._energy_boiler is False:
            self.energy.add_run(date)
        self._energy_boiler = boiler_on
        self._energy_t = now
        outdoor = self._reading(s.outdoor_sensor).temp
        if outdoor is not None:
            self.energy.add_outdoor(date, outdoor)
        hour = int(now // 3600)
        if self._gas_hour is None or (self._gas_hour != hour and now - hour * 3600 >= GAS_REFRESH_DELAY_S):
            self._gas_hour = hour
            await self._refresh_gas(now)
        kwh = self._gas_today(now)
        rec = self.energy.days.get(date)
        if kwh is not None and (rec is None or rec.gas_source not in ("glow", "dcc")):
            self.energy.set_gas(date, kwh, "live")
        if now - self._forecast_fetched > 3600:
            self._forecast_fetched = now
            await self._fetch_forecast()
        self.energy_cache = self.energy_summary()

    # ------------------------------------------------------------ gas meter

    async def _hourly_statistics(self, statistic_id: str, start: float, end: float) -> dict[float, tuple] | None:
        """Hourly (change, state) of a sum statistic, by hour start. Hours without a row are absent.

        None means the statistics couldn't be read at all (as opposed to {}: read, no rows).
        """
        if not statistic_id or "recorder" not in self.hass.config.components:
            return None
        from homeassistant.components.recorder import get_instance
        from homeassistant.components.recorder.statistics import statistics_during_period

        try:
            result = await get_instance(self.hass).async_add_executor_job(
                statistics_during_period, self.hass, dt_util.utc_from_timestamp(start),
                dt_util.utc_from_timestamp(end), {statistic_id}, "hour", None, {"change", "state"})
        except Exception as err:  # noqa: BLE001 - gas figures are optional; heating must go on
            _LOGGER.warning("Could not read statistics for %s: %s", statistic_id, err)
            return None
        out: dict[float, tuple] = {}
        for row in result.get(statistic_id, []):
            begin = row["start"]
            begin = begin.timestamp() if hasattr(begin, "timestamp") else float(begin)
            change = row.get("change")
            if change is None or change < 0:
                continue  # unknown, or a meter reset: leave the hour as a gap
            out[begin] = (float(change), row.get("state"))
        return out

    async def _refresh_gas(self, now: float) -> None:
        """Re-read the last two weeks of meter statistics: hourly gas, whole days, today's start."""
        tz = dt_util.DEFAULT_TIME_ZONE
        start = dt_util.start_of_local_day(dt_util.utc_from_timestamp(now) - timedelta(days=BACKFILL_DAYS))
        start_ts = start.timestamp()
        meter = await self._hourly_statistics(self.gas.meter, start_ts, now)
        read_ok = meter is not None
        meter = meter or {}
        for begin, (change, state) in meter.items():
            self.energy.set_hour_gas(int(begin), change)
            if state is not None:
                # The reading at the end of the hour before a local midnight starts the next day
                end = datetime.fromtimestamp(begin + 3600, tz)
                if end.hour == 0 and end.minute == 0:
                    self._meter_midnight[end.date().isoformat()] = float(state)
        today = _local_date(now)
        candidates = [("glow", complete_days({b: c for b, (c, _) in meter.items()}, tz))]
        if self.gas.fallback_statistic:
            other = await self._hourly_statistics(self.gas.fallback_statistic, start_ts, now)
            read_ok = read_ok and other is not None
            other = other or {}
            candidates.append(("dcc", complete_days({b: c for b, (c, _) in other.items()}, tz)))
        filed: set[str] = set()
        for source, days in candidates:
            for day, kwh in days.items():
                if day == today or day in filed:
                    continue
                rec = self.energy.days.get(day)
                if not plausible_gas(rec, kwh):
                    _LOGGER.debug("Ignoring %s gas for %s: %.2f kWh can't be complete", source, day, kwh)
                    continue
                if rec is not None and rec.gas_source == "live" and kwh < rec.gas_kwh - 0.05:
                    # The meter had already counted more than this on the day: this data is short
                    _LOGGER.debug("Ignoring %s gas for %s: %.2f kWh < %.2f measured", source, day, kwh, rec.gas_kwh)
                    continue
                self.energy.set_gas(day, kwh, source)
                filed.add(day)
        # Days filed earlier from statistics that no longer stand up (e.g. zero padding): back to
        # null. Only when the statistics were actually read: a recorder hiccup clears nothing.
        if not read_ok:
            return
        first = _local_date(start_ts)
        for day, rec in self.energy.days.items():
            if first <= day < today and day not in filed and rec.gas_source in ("glow", "dcc"):
                self.energy.clear_gas(day)

    def _gas_today(self, now: float) -> float | None:
        """Gas used so far today from the meter, or None if the meter can't say."""
        today = _local_date(now)
        reading = self._float_state(self.gas.meter)
        start = self._meter_midnight.get(today)
        if reading is not None and start is not None and reading >= start:
            return reading - start
        # Fallback: the display's own "today" figure, once it has reset for today
        st = self.hass.states.get(self.gas.today) if self.gas.today else None
        value = self._float_state(self.gas.today)
        midnight = dt_util.start_of_local_day(dt_util.utc_from_timestamp(now))
        if st is not None and value is not None and st.last_changed >= midnight:
            return value
        return None

    def _tariff_value(self, key: str, entity_id: str) -> float | None:
        """Unit rate or standing charge; the last good value while the meter is unavailable."""
        value = self._float_state(entity_id)
        if value is not None:
            self._tariff[key] = value
        return self._tariff.get(key)

    async def _fetch_forecast(self) -> None:
        entity = self.config.settings.weather_entity
        if not entity or self.hass.states.get(entity) is None:
            return
        try:
            resp = await self.hass.services.async_call(
                "weather", "get_forecasts", {"entity_id": entity, "type": "daily"},
                blocking=True, return_response=True)
        except Exception as err:  # noqa: BLE001 - forecast is optional
            _LOGGER.debug("No daily forecast from %s: %s", entity, err)
            return
        temps = []
        for item in (resp or {}).get(entity, {}).get("forecast", [])[:7]:
            hi, lo = item.get("temperature"), item.get("templow")
            if hi is None:
                continue
            mean = (hi + lo) / 2 if lo is not None else hi - 3
            day = dt_util.as_local(dt_util.parse_datetime(item["datetime"])).strftime("%Y-%m-%d")
            temps.append((day, float(mean)))
        self._forecast_temps = temps

    def energy_summary(self) -> dict:
        s = self.config.settings
        rate = self._tariff_value("rate", self.gas.unit_rate)
        standing = self._tariff_value("standing", self.gas.standing)
        date = _local_date(time.time())
        today = self.energy.days.get(date)
        base, burn, gas_days, learned, method = self.energy.gas_model_detail()
        temps = self._forecast_temps or []
        if not temps:
            outdoor = self._reading(s.outdoor_sensor).temp
            if outdoor is not None:
                temps = [(f"day {i + 1}", outdoor) for i in range(7)]
        recent = [{"date": d, "hours": round(r.hours, 2), "outdoor": round(r.out_mean, 1) if r.out_mean is not None else None,
                   "gas_kwh": round(r.gas_kwh, 2) if r.gas_kwh is not None else None,
                   "cost": round(r.gas_kwh * rate, 2) if r.gas_kwh is not None and rate is not None else None,
                   "gas_source": r.gas_source if r.gas_kwh is not None else None}
                  for d, r in sorted(self.energy.days.items())[-14:]]
        hours = today.hours if today else 0.0
        if today is not None and today.gas_kwh is not None and today.gas_source == "live":
            # Measured: the meter's gas so far today, priced like the estimate (standing charge included)
            kwh = today.gas_kwh
            cost = kwh * rate + (standing or 0) if rate is not None else None
            today_info = {"hours": round(hours, 2), "gas_kwh": round(kwh, 2),
                          "cost": round(cost, 2) if cost is not None else None, "source": "meter"}
        else:
            today_info = {**self.energy.estimate_day(hours, rate, standing), "source": "estimate"}
        bm = self.energy.burn_model()
        return {
            "today": {"date": date, **today_info, "runs": today.runs if today else 0},
            "forecast": self.energy.forecast(temps, rate, standing),
            "gas_model": {"base_kwh": round(base, 1), "burn_kw": round(burn, 2), "days": gas_days, "learned": learned,
                          "method": method, "runs": bm["runs"] if bm else 0,
                          "run_hours": round(bm["run_hours"], 1) if bm else 0.0},
            "gas_kw_now": self._float_state(self.gas.power),
            "unit_rate": rate, "standing": standing,
            "recent": recent,
            "flow": self.flow_advice(),
        }

    def flow_advice(self) -> dict:
        profile = self.config.profiles.get(self.runtime.profile)
        if profile is None:
            return {"status": "no_profile", "suggested": None, "reason": ""}
        zone = self.config.zones[profile.primary_zone]
        zl = self.learning.get(zone.name)
        if zl is None:
            return {"status": "learning", "suggested": None, "reason": "No learning for this room yet."}
        est = estimate(zl.cooling)
        s = self.config.settings
        rads = [(self.config.radiators[r].rated_w, self.config.radiators[r].exponent)
                for r in zone.radiators if self.config.radiators[r].enabled]
        out = suggest_flow(half_life_h=est.half_life_h, free_heat=est.free_heat,
                           warmup_per_kw=zl.warmup.mean, warmup_confidence=zl.warmup.confidence,
                           goal=profile.goal, outdoor=self._reading(s.outdoor_sensor).temp,
                           radiators=rads, drop=s.drop, current_flow=self._flow_temp())
        out["zone"] = zone.name
        out["current"] = self._flow_temp()
        return out

    # ------------------------------------------------------------ learning

    def _trv_open(self, name: str) -> bool:
        """Real valve state from the TRV's setpoint (learning ignores the dry-run simulation)."""
        st = self.hass.states.get(self.config.radiators[name].trv)
        target = st.attributes.get("temperature") if st else None
        return target is not None and float(target) >= self.config.settings.open_temp - 1

    async def _learn(self, now: float) -> None:
        s = self.config.settings
        outdoor = self._reading(s.outdoor_sensor).temp
        bst = self.hass.states.get(self.boiler)
        boiler_on = bst is not None and bst.state == STATE_ON
        # Open valves give no heat once the boiler has been off a while (the primary room's stay
        # open between runs), so cooling is learned from the boiler alone, after the radiators cool.
        quiet = (bst is not None and not boiler_on
                 and now - bst.last_changed.timestamp() >= QUIET_AFTER_SECONDS)
        flow = self._flow_temp()
        for zone in self.config.zones.values():
            zl = self.learning.setdefault(zone.name, ZoneLearning())
            temp = self._reading(zone.thermometer).temp
            open_rads = [r for r in zone.radiators if self._trv_open(r)]
            kw = sum(radiator_output_w(self.config.radiators[r].rated_w, flow, s.drop,
                                       temp if temp is not None else s.default_room_temp,
                                       self.config.radiators[r].exponent) for r in open_rads) / 1000
            zl.observe(now, temp, outdoor, quiet=quiet,
                       heating=boiler_on and bool(open_rads), delivered_kw=kw,
                       label=time.strftime("%d/%m %H:%M", time.localtime(now)))
        hour = int(now // 3600)
        if self._last_hour is not None and hour != self._last_hour:
            label = time.strftime("%d/%m %H:%M", time.localtime(now))
            for zl in self.learning.values():
                zl.close_hour(now, label)
            await self.async_save()
        self._last_hour = hour

    def learning_summary(self) -> dict[str, dict]:
        out = {}
        outdoor = self._reading(self.config.settings.outdoor_sensor).temp
        for name in self.config.zones:
            zl = self.learning.get(name)
            if zl is None:
                continue
            est = estimate(zl.cooling)
            temp = self._reading(self.config.zones[name].thermometer).temp
            out[name] = {
                "half_life_h": est.half_life_h,
                "half_life_factor": est.half_life_factor,
                "free_heat": est.free_heat,
                "free_heat_sd": est.free_heat_sd,
                "confidence": est.confidence,
                "samples": est.samples,
                "last_sample": zl.cooling.last,
                "settling_temp": round(est.settling_temp(outdoor), 1) if outdoor is not None else None,
                "cooling_now": (round(est.cooling_rate(temp, outdoor), 2)
                                if temp is not None and outdoor is not None else None),
                "warmup_per_kw": round(zl.warmup.mean, 2) if zl.warmup.mean is not None else None,
                "warmup_confidence": zl.warmup.confidence,
                "warmup_samples": round(zl.warmup.n, 1),
            }
        return out

    async def _apply(self, decision: Decision, now: float) -> None:
        s = self.config.settings
        # Boiler
        boiler_on, _ = self._boiler()
        if decision.boiler_on != boiler_on:
            if self.runtime.dry_run:
                self.sim_boiler_on = decision.boiler_on
                self.sim_boiler_changed = now
            else:
                await self.hass.services.async_call(
                    "switch", "turn_on" if decision.boiler_on else "turn_off",
                    {ATTR_ENTITY_ID: self.boiler}, blocking=False)
        # Radiators
        for name, rad in self.config.radiators.items():
            want = name in decision.open
            if want == self.radiator_open.get(name, False):
                continue
            self.radiator_open[name] = want
            self.radiator_changed[name] = now
            if self.runtime.dry_run:
                continue
            target = s.open_temp if want else s.closed_temp
            await self._send_trv(rad.trv, target)
            self.pending[name] = Pending(target=target, due=now + VERIFY_AFTER_SECONDS)

    async def _send_trv(self, entity_id: str, target: float) -> None:
        await self.hass.services.async_call(
            "climate", "set_temperature",
            {ATTR_ENTITY_ID: entity_id, "temperature": target, "hvac_mode": "heat"},
            blocking=False)

    async def _verify(self, now: float) -> None:
        """Check TRVs took their last command; resend, then flag after MAX_ATTEMPTS."""
        for name, p in list(self.pending.items()):
            if now < p.due:
                continue
            rad = self.config.radiators[name]
            st = self.hass.states.get(rad.trv)
            current = st.attributes.get("temperature") if st else None
            if current is not None and abs(float(current) - p.target) < 0.01:
                del self.pending[name]
                self.faulty.discard(name)
                continue
            if p.attempts >= MAX_ATTEMPTS:
                del self.pending[name]
                if name not in self.faulty:
                    self.faulty.add(name)
                    await self._notify(Notification("trv_fault", f"TRV not responding: {name}"))
                continue
            p.attempts += 1
            p.due = now + VERIFY_AFTER_SECONDS
            if not self.runtime.dry_run:
                await self._send_trv(rad.trv, p.target)

    async def _check_drift(self, now: float) -> None:
        """Put back any TRV whose setpoint or mode no longer matches what we last told it."""
        s = self.config.settings
        if not s.correct_trv_drift or self.runtime.dry_run or self.runtime.mode is Mode.MANUAL:
            return
        for name, rad in self.config.radiators.items():
            if not rad.enabled or name in self.pending or name in self.faulty:
                continue
            if now - self.radiator_changed.get(name, 0.0) < VERIFY_AFTER_SECONDS:
                continue  # just told it something; _verify watches that
            st = self.hass.states.get(rad.trv)
            if st is None or st.state in ("unavailable", "unknown"):
                continue
            expected = s.open_temp if self.radiator_open.get(name, False) else s.closed_temp
            current = st.attributes.get("temperature")
            try:
                current = float(current) if current is not None else None
            except (TypeError, ValueError):
                current = None
            if current is not None and abs(current - expected) < 0.5 and st.state == "heat":
                self.drift_notified.discard(name)
                continue
            was = f"{current:g}°" if current is not None else "unknown"
            if st.state != "heat":
                was += f" ({st.state} mode)"
            _LOGGER.info("TRV %s drifted to %s; setting back to %s°", rad.trv, was, expected)
            self.pending[name] = Pending(target=expected, due=now + VERIFY_AFTER_SECONDS)
            await self._send_trv(rad.trv, expected)
            if name not in self.drift_notified:
                self.drift_notified.add(name)
                await self._notify(Notification(
                    "trv_drift",
                    f"{name} radiator valve had been changed to {was}; set back to "
                    f"{'open' if expected == s.open_temp else 'closed'}. Use Boost in the Heating panel "
                    f"to warm a room instead."))

    async def _notify_boiler(self, decision: Decision, now: float) -> None:
        """Optional notification each time the boiler is switched on or off."""
        was, self._boiler_wanted = self._boiler_wanted, decision.boiler_on
        if was is None or was == decision.boiler_on:
            if was is None and decision.boiler_on:
                self._boiler_on_since = now
            return
        ran = None
        if decision.boiler_on:
            self._boiler_on_since = now
        elif self._boiler_on_since is not None:
            ran = now - self._boiler_on_since
            self._boiler_on_since = None
        if not self.config.settings.notify_boiler:
            return
        today = self.energy.days.get(_local_date(now))
        total = _duration(today.hours * 3600 if today else 0.0)
        if decision.boiler_on:
            msg = f"Boiler on: {decision.reason}. {total} so far today."
        else:
            this_run = f"Ran {_duration(ran)}; " if ran is not None else ""
            msg = f"Boiler off: {decision.reason}. {this_run}{total} today."
        await self._notify(Notification("boiler", msg))

    async def _daily_summary(self, now: float) -> None:
        """Once a day, at the chosen time: boiler time, runs and cost today, and tomorrow's forecast."""
        s = self.config.settings
        try:
            hh, mm = (int(x) for x in s.daily_summary_time.split(":"))
        except (AttributeError, ValueError):
            return
        lt = dt_util.as_local(dt_util.utc_from_timestamp(now))
        date = _local_date(now)
        due = (lt.hour, lt.minute) >= (hh, mm)
        if self._summary_date is None:
            # Just started: a summary already due today was sent before the restart
            self._summary_date = date if due else ""
            return
        if not due or self._summary_date == date or not s.notify_daily_summary:
            return
        self._summary_date = date
        await self._notify(Notification("summary", self.summary_message(now)))

    def summary_message(self, now: float) -> str:
        date = _local_date(now)
        tomorrow = _local_date(now, days=1)
        rec = self.energy.days.get(date)
        summary = self.energy_cache or self.energy_summary()
        today = summary["today"]
        runs = rec.runs if rec else 0
        parts = [f"Boiler on {_duration(rec.hours * 3600 if rec else 0)} today over "
                 f"{runs} run{'' if runs == 1 else 's'}"]
        if today.get("cost") is not None:
            parts[0] += f", about £{today['cost']:.2f} ({today['gas_kwh']:g} kWh of gas)"
        parts[0] += "."
        if rec and rec.out_mean is not None:
            parts.append(f"Outside averaged {rec.out_mean:.1f}°.")
        nxt = next((d for d in summary["forecast"].get("days", []) if d["date"] == tomorrow), None)
        if nxt is not None:
            line = f"Tomorrow: {nxt['outdoor']:g}° forecast, about {_duration(nxt['hours'] * 3600)} of boiler"
            if nxt.get("cost") is not None:
                line += f", £{nxt['cost']:.2f}"
            parts.append(line + ".")
        return " ".join(parts)

    async def _notify(self, note: Notification) -> None:
        entry = {"time": time.time(), "kind": note.kind, "message": note.message,
                 "sent": not self.runtime.dry_run}
        self.recent_notifications = ([entry] + self.recent_notifications)[:20]
        if self.runtime.dry_run or not self.notify:
            _LOGGER.info("Dry run notification: %s", note.message)
            return
        domain, _, service = self.notify.partition(".")
        actions = []
        for title in note.actions:
            if title == "Turn off":
                actions.append({"action": ACTION_TURN_OFF, "title": title})
            elif title == "Keep going":
                actions.append({"action": ACTION_KEEP_GOING, "title": title})
            elif title == "Ignore" and note.kind == "window":
                zone = note.message.removeprefix("Window open in ").rstrip("?")
                actions.append({"action": f"{ACTION_IGNORE_WINDOW}{_slug(zone)}", "title": title})
        data: dict[str, Any] = {"title": "Heating", "message": note.message,
                                "data": {"tag": f"smart_heating_{note.kind}"}}
        if actions:
            data["data"]["actions"] = actions
        try:
            await self.hass.services.async_call(domain, service, data, blocking=False)
        except Exception:  # noqa: BLE001 - a failed notification must never stop heating
            _LOGGER.warning("Could not send notification via %s", self.notify)

    # ------------------------------------------------------------ controls

    async def async_set_mode(self, mode: Mode) -> None:
        self.runtime.mode = mode
        await self.async_save()
        await self.async_tick()

    async def async_set_profile(self, profile: str) -> None:
        if profile not in self.config.profiles:
            raise ValueError(f"Unknown profile {profile}")
        if profile != self.runtime.profile:
            # Overrides made "until the profile changes" end here
            self.runtime.overrides = [o for o in self.runtime.overrides if o.expires_at is not None]
        self.runtime.profile = profile
        await self.async_save()
        await self.async_tick()

    async def async_set_dry_run(self, dry_run: bool) -> None:
        if not dry_run and self.runtime.dry_run:
            # Going live: start from the TRVs' real settings, not the simulation.
            # Simulated change times mean nothing to the real valves, so clear them.
            self.radiator_changed = {}
            self._sync_from_trvs()
        self.runtime.dry_run = dry_run
        await self.async_save()
        await self.async_tick()

    async def async_boost(self, zone: str, target: float | None, position: int | None,
                          minutes: float | None) -> None:
        if zone not in self.config.zones:
            raise ValueError(f"Unknown zone {zone}")
        expires = time.time() + minutes * 60 if minutes else None
        self.runtime.overrides = [o for o in self.runtime.overrides if o.zone != zone]
        self.runtime.overrides.append(Override(zone, target, position, expires, self.runtime.profile))
        await self.async_tick()

    async def async_cancel_boost(self, zone: str | None) -> None:
        self.runtime.overrides = [o for o in self.runtime.overrides if zone is not None and o.zone != zone]
        await self.async_tick()
