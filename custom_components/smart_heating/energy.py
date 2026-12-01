"""Running costs, cost forecast and flow temperature advice (no Home Assistant imports).

Costs
-----
Every day the ledger records how long the boiler ran and the mean outdoor temperature, and
every clock hour how long it ran in that hour. Gas comes from the meter's recorder statistics
(the local Glow display, with the DCC statistics as a fallback for days the Glow doesn't
cover): a day's gas is filed only when every hour of that local day has a statistic, so late
or missing meter data leaves a gap rather than a wrong figure.

Burn rate (gas kW while the boiler fires) is learned from hours:

* base load (hot water, cooking) per hour = mean gas in hours when the boiler was off in that
  hour and the hour before (meter readings come every 30 minutes, so gas can land an hour late)
* each boiler run = its hours plus the hour after; its gas, less the base load, over its
  firing time. Burn rate = total over runs.

Until enough hours are in, it falls back to fitting whole days (gas = base + burn × hours),
then to typical figures. Boiler hours per day = hours per degree-day × heating degree-days
(base 15.5°). The 7-day forecast runs the weather forecast's daily temperatures through both.

Flow temperature
----------------
Each room's learned cooling half-life (k) and warm-up rate (°C/h per kW, the inverse of its
heat capacity C) give its heat loss H = k × C in kW per °C. Holding the primary room at its
goal needs H × (goal − outdoor − free heat). The suggested flow is the lowest that lets that
room's radiators give this with a margin to warm up: lower flow means a cooler return and a
boiler that condenses more.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from datetime import datetime, time, timedelta, tzinfo

from .controller import radiator_output_w

HDD_BASE = 15.5
DEFAULT_BURN_KW = 7.0  # gas kW while firing, until learned (i30 at low fire, ~90 % efficient)
DEFAULT_BASE_KWH = 3.0  # hot water etc. per day, until learned
MIN_DAYS = 4
FULL_DAY_S = 20 * 3600  # a day only teaches the models if it was recorded for at least this long
KEEP_DAYS = 60
KEEP_HOURS = 14 * 24
HOUR_FULL_S = 3300  # an hour only teaches the burn rate if it was recorded for at least this long
ON_HOUR_S = 30  # boiler on less than this in an hour counts as off
MIN_QUIET_HOURS = 24
MIN_RUNS = 3
MIN_RUN_HOURS = 1.5
BURN_RANGE = (2.0, 30.0)
TRUSTED_GAS = (None, "glow", "dcc")  # sources whole-day models learn from (None = before 0.7)
MIN_FIRING_KW = 1.0  # any boiler burns far more than this while it fires
FLOW_MARGIN = 1.3  # radiators must give 30 % more than the loss, so the room can warm up
FLOW_MIN, FLOW_MAX = 40, 75


@dataclass
class DayRecord:
    hours: float = 0.0  # boiler on-time
    out_sum: float = 0.0
    out_n: int = 0
    gas_kwh: float | None = None  # from the smart meter, when it arrives
    cost: float | None = None  # no longer used: cost is worked out from gas_kwh and the tariff
    tracked_s: float = 0.0  # how much of the day was actually recorded
    runs: int = 0  # times the boiler came on
    gas_source: str | None = None  # "glow" / "dcc" (complete statistics) or "live" (today, so far)

    @property
    def full(self) -> bool:
        return self.tracked_s >= FULL_DAY_S

    @property
    def out_mean(self) -> float | None:
        return self.out_sum / self.out_n if self.out_n else None

    @property
    def hdd(self) -> float | None:
        m = self.out_mean
        return max(0.0, HDD_BASE - m) if m is not None else None


def plausible_gas(rec: DayRecord | None, kwh: float) -> bool:
    """Whether a whole day's gas total can be real, or is placeholder/missing data.

    Meter statistics can hold rows of 0 for hours the data hasn't arrived for (the DCC
    integration pads with zeros), so a complete day can sum to 0 without being a real 0.
    """
    if rec is None or not rec.full:
        return kwh > 0  # can't check against the boiler: exactly 0 is far likelier missing
    if rec.hours >= 0.1:
        return kwh >= rec.hours * MIN_FIRING_KW  # the boiler ran, so gas was burned
    return kwh >= 0  # no heating that day: 0 can be real (away, no hot water)


@dataclass
class HourRecord:
    on_s: float = 0.0  # boiler on-time in this hour
    tracked_s: float = 0.0  # how much of the hour was recorded
    gas_kwh: float | None = None  # from the meter's hourly statistic; None = unknown, never 0


@dataclass
class EnergyLedger:
    days: dict[str, DayRecord] = field(default_factory=dict)  # "YYYY-MM-DD" -> record
    hours: dict[int, HourRecord] = field(default_factory=dict)  # hour start (epoch s) -> record

    # ---------------------------------------------------------------- recording

    def day(self, date: str) -> DayRecord:
        rec = self.days.get(date)
        if rec is None:
            rec = self.days[date] = DayRecord()
            for old in sorted(self.days)[:-KEEP_DAYS]:
                del self.days[old]
        return rec

    def add_runtime(self, date: str, seconds: float) -> None:
        self.day(date).hours += seconds / 3600

    def add_run(self, date: str) -> None:
        self.day(date).runs += 1

    def add_tracked(self, date: str, seconds: float) -> None:
        self.day(date).tracked_s += seconds

    def add_outdoor(self, date: str, temp: float) -> None:
        rec = self.day(date)
        rec.out_sum += temp
        rec.out_n += 1

    def set_gas(self, date: str, kwh: float, source: str) -> None:
        rec = self.day(date)
        rec.gas_kwh, rec.gas_source, rec.cost = kwh, source, None

    def clear_gas(self, date: str) -> None:
        """Back to unknown (null), e.g. when a day filed earlier turns out to be placeholder data."""
        rec = self.days.get(date)
        if rec is not None:
            rec.gas_kwh, rec.gas_source, rec.cost = None, None, None

    def hour(self, start: int) -> HourRecord:
        rec = self.hours.get(start)
        if rec is None:
            rec = self.hours[start] = HourRecord()
            for old in sorted(self.hours)[:-KEEP_HOURS]:
                del self.hours[old]
        return rec

    def track_hour(self, now: float, seconds: float, boiler_on: bool) -> None:
        rec = self.hour(int(now // 3600) * 3600)
        rec.tracked_s += seconds
        if boiler_on:
            rec.on_s += seconds

    def set_hour_gas(self, start: int, kwh: float) -> None:
        """File an hour's gas; only hours whose boiler time was recorded can teach anything."""
        rec = self.hours.get(start)
        if rec is not None:
            rec.gas_kwh = kwh

    def rebuild_from_history(self, changes: list[tuple[float, bool]], end: float, tz: tzinfo) -> None:
        """Fill in boiler time from the recorder's history of the boiler switch.

        Live tracking only counts what it saw: a restart or reload loses the time HA (or this
        integration) wasn't running, and the hours it straddles stop counting as recorded, so the
        runs in them drop out of the burn-rate model. ``changes`` is the switch's history up to
        ``end``, oldest first, as (time, on); the first entry is the state at the start of the
        window. Every local day and clock hour from then on is rebuilt. Figures are only
        ever raised, never lowered, so a value already shown (a total_increasing sensor) can't
        go backwards.
        """
        if not changes:
            return
        covered = changes[0][0]
        spells = on_spells(changes, end)

        def on_between(a: float, b: float) -> float:
            return sum(max(0.0, min(b, f) - max(a, s)) for s, f, _ in spells)

        day = datetime.fromtimestamp(covered, tz).date()
        while True:
            midnight = datetime.combine(day, time(0), tz).timestamp()
            if midnight >= end:
                break
            nxt = datetime.combine(day + timedelta(days=1), time(0), tz).timestamp()
            date = day.isoformat()
            day += timedelta(days=1)
            if nxt <= covered:
                continue
            begin, stop = max(midnight, covered), min(nxt, end)  # history may start part-way through a day
            rec = self.day(date)
            rec.hours = max(rec.hours, on_between(begin, stop) / 3600)
            rec.runs = max(rec.runs, sum(1 for s, _, began in spells if began and begin <= s < stop))
            rec.tracked_s = max(rec.tracked_s, stop - begin)

        h = int(math.ceil(covered / 3600)) * 3600
        while h < end:
            stop = min(h + 3600, end)
            rec = self.hour(h)
            rec.on_s = max(rec.on_s, on_between(h, stop))
            rec.tracked_s = max(rec.tracked_s, stop - h)
            h += 3600

    # ---------------------------------------------------------------- models

    def burn_model(self) -> dict | None:
        """Burn kW and base kWh per hour from hourly gas and boiler time, or None until known."""
        usable = {h for h, r in self.hours.items() if r.gas_kwh is not None and r.tracked_s >= HOUR_FULL_S}

        def on(h: int) -> bool:
            return self.hours[h].on_s >= ON_HOUR_S

        quiet = [self.hours[h].gas_kwh for h in usable
                 if not on(h) and h - 3600 in usable and not on(h - 3600)]
        if len(quiet) < MIN_QUIET_HOURS:
            return None
        base_h = sum(quiet) / len(quiet)
        runs = gas = on_s = 0.0
        hours = sorted(usable)
        i = 0
        while i < len(hours):
            h = hours[i]
            if not on(h) or (h - 3600 in self.hours and self.hours[h - 3600].on_s >= ON_HOUR_S):
                i += 1
                continue
            # A run: consecutive hours with the boiler on, then the hour after (gas lands late)
            chain = [h]
            while chain[-1] + 3600 in self.hours and on(chain[-1] + 3600):
                chain.append(chain[-1] + 3600)
            chain.append(chain[-1] + 3600)
            i += 1
            if not all(c in usable for c in chain):
                continue  # a gap in the meter data or the recording: skip this run
            runs += 1
            gas += sum(self.hours[c].gas_kwh for c in chain) - base_h * len(chain)
            on_s += sum(self.hours[c].on_s for c in chain)
        if runs < MIN_RUNS or on_s / 3600 < MIN_RUN_HOURS:
            return None
        burn = gas / (on_s / 3600)
        if not BURN_RANGE[0] <= burn <= BURN_RANGE[1]:
            return None
        return {"burn_kw": burn, "base_kwh_h": base_h, "runs": int(runs), "run_hours": on_s / 3600,
                "quiet_hours": len(quiet)}

    def gas_model(self) -> tuple[float, float, int, bool]:
        """(base kWh/day, burn kW, days used, learned?) from hourly gas, else whole days."""
        base, burn, n, learned, _ = self.gas_model_detail()
        return base, burn, n, learned

    def gas_model_detail(self) -> tuple[float, float, int, bool, str]:
        """As gas_model, plus how it was learned: "hourly", "daily" or "default"."""
        # Only days recorded from start to finish: a part-recorded day under-counts boiler
        # hours, which would push its gas into the hot-water base. Today's running total
        # ("live") isn't a whole day either.
        pts = [(r.hours, r.gas_kwh) for r in self.days.values()
               if r.gas_kwh is not None and r.full and r.gas_source in TRUSTED_GAS and plausible_gas(r, r.gas_kwh)]
        n = len(pts)
        bm = self.burn_model()
        if bm is not None:
            burn = bm["burn_kw"]
            if pts:
                base = max(0.0, sum(g - burn * h for h, g in pts) / n)
            else:
                base = bm["base_kwh_h"] * 24
            return base, burn, n, True, "hourly"
        if n >= MIN_DAYS:
            mx = sum(p[0] for p in pts) / n
            my = sum(p[1] for p in pts) / n
            sxx = sum((p[0] - mx) ** 2 for p in pts)
            if sxx > 1.0:  # needs days with different amounts of heating
                rate = sum((p[0] - mx) * (p[1] - my) for p in pts) / sxx
                base = my - rate * mx
                if BURN_RANGE[0] <= rate <= BURN_RANGE[1] and base >= 0:
                    return base, rate, n, True, "daily"
        base = DEFAULT_BASE_KWH
        quiet = [p[1] for p in pts if p[0] < 0.2]
        if quiet:
            base = sum(quiet) / len(quiet)
        return base, DEFAULT_BURN_KW, n, False, "default"

    def hours_model(self) -> tuple[float | None, int]:
        """Boiler hours per heating degree-day, from complete days that needed heat."""
        pts = [(r.hdd, r.hours) for r in self.days.values() if r.hdd and r.full]
        n = len(pts)
        if n < MIN_DAYS:
            return None, n
        return sum(h * d for d, h in pts) / sum(d * d for d, _ in pts), n

    def estimate_day(self, hours: float, unit_rate: float | None, standing: float | None) -> dict:
        base, rate, _, _ = self.gas_model()
        kwh = base + rate * hours
        cost = kwh * unit_rate + (standing or 0) if unit_rate is not None else None
        return {"hours": round(hours, 2), "gas_kwh": round(kwh, 1),
                "cost": round(cost, 2) if cost is not None else None}

    def forecast(self, daily_temps: list[tuple[str, float]], unit_rate: float | None,
                 standing: float | None) -> dict:
        per_hdd, n_days = self.hours_model()
        _, _, n_gas, gas_learned = self.gas_model()
        if per_hdd is None:
            return {"status": "learning", "days_recorded": n_days, "needed": MIN_DAYS,
                    "total": None, "days": []}
        days = []
        for date, temp in daily_temps:
            hours = min(24.0, per_hdd * max(0.0, HDD_BASE - temp))
            days.append({"date": date, "outdoor": round(temp, 1), **self.estimate_day(hours, unit_rate, standing)})
        costs = [d["cost"] for d in days if d["cost"] is not None]
        return {"status": "ok" if gas_learned else "rough", "days_recorded": n_days,
                "gas_days": n_gas, "hours_per_degree_day": round(per_hdd, 3),
                "total": round(sum(costs), 2) if costs else None, "days": days}

    # ---------------------------------------------------------------- storage

    def to_dict(self) -> dict:
        return {"days": {d: asdict(r) for d, r in self.days.items()},
                "hours": {str(h): asdict(r) for h, r in self.hours.items()}}

    @classmethod
    def from_dict(cls, data: dict) -> "EnergyLedger":
        if "days" not in data:
            data = {"days": data, "hours": {}}  # stored before 0.7: just the days
        dn, hn = set(DayRecord.__dataclass_fields__), set(HourRecord.__dataclass_fields__)
        return cls({d: DayRecord(**{k: v for k, v in r.items() if k in dn}) for d, r in data["days"].items()},
                   {int(h): HourRecord(**{k: v for k, v in r.items() if k in hn})
                    for h, r in data.get("hours", {}).items()})


def on_spells(changes: list[tuple[float, bool]], end: float) -> list[tuple[float, float, bool]]:
    """(start, finish, began_here) for each spell the boiler was on, from time-ordered (time, on).

    The first entry is the state at the start of the window, so a spell already running then
    has ``began_here`` False (it started earlier). A spell still running is cut at ``end``.
    """
    spells = []
    since: float | None = None
    began = False
    for i, (t, on) in enumerate(changes):
        t = min(t, end)
        if on and since is None:
            since, began = t, i > 0
        elif not on and since is not None:
            spells.append((since, t, began))
            since = None
    if since is not None and since < end:
        spells.append((since, end, began))
    return [sp for sp in spells if sp[1] > sp[0]]


def complete_days(hourly: dict[float, float], tz: tzinfo) -> dict[str, float]:
    """Total gas for each local day that has a statistic for every one of its hours."""
    by_day: dict = {}
    for start, kwh in hourly.items():
        by_day.setdefault(datetime.fromtimestamp(start, tz).date(), {})[start] = kwh
    out = {}
    for day, rows in by_day.items():
        first = datetime.combine(day, time(0), tz).timestamp()
        last = datetime.combine(day + timedelta(days=1), time(0), tz).timestamp()
        needed = {first + i * 3600 for i in range(round((last - first) / 3600))}
        if needed <= set(rows):
            out[day.isoformat()] = sum(rows[h] for h in needed)
    return out


def suggest_flow(*, half_life_h: float, free_heat: float, warmup_per_kw: float | None,
                 warmup_confidence: int, goal: float, outdoor: float | None,
                 radiators: list[tuple[float, float]], drop: float, current_flow: float) -> dict:
    """Lowest flow temperature at which the primary room's radiators can hold its goal."""
    if outdoor is None:
        return {"status": "no_outdoor", "suggested": None,
                "reason": "No outdoor temperature, so no advice yet."}
    if warmup_per_kw is None or warmup_per_kw <= 0 or warmup_confidence < 40 or not radiators:
        return {"status": "learning", "suggested": None,
                "reason": "Still learning how fast this room warms up. Advice appears once warm-up "
                          "confidence passes 40% (usually a few days of heating)."}
    k = math.log(2) / half_life_h  # per hour
    capacity = 1 / warmup_per_kw  # kWh per °C
    loss_per_deg = k * capacity  # kW per °C
    need_kw = max(0.0, loss_per_deg * (goal - outdoor - free_heat))

    def output_kw(flow: float) -> float:
        return sum(radiator_output_w(w, flow, drop, goal, n) for w, n in radiators) / 1000

    flow = None
    for f in range(FLOW_MIN, FLOW_MAX + 1):
        if output_kw(f) >= need_kw * FLOW_MARGIN:
            flow = f
            break
    suggested = FLOW_MAX if flow is None else int(math.ceil(flow / 5) * 5)
    now_kw = output_kw(current_flow)
    if flow is None:
        reason = (f"Holding {goal:g}° at {outdoor:.1f}° outside needs about {need_kw:.1f} kW; "
                  f"even {FLOW_MAX}° flow only gives {output_kw(FLOW_MAX):.1f} kW from this room's radiators.")
    else:
        reason = (f"Holding {goal:g}° at {outdoor:.1f}° outside needs about {need_kw:.1f} kW. "
                  f"This room's radiators give that, with room to warm up, at {suggested}° flow "
                  f"({output_kw(suggested):.1f} kW). At today's {current_flow:g}° they give {now_kw:.1f} kW.")
    if suggested < current_flow:
        reason += " Turning the boiler's heating dial down makes it condense more, so it uses less gas."
    elif suggested > current_flow:
        reason += " The current setting will struggle to keep up in this weather."
    return {"status": "ok", "suggested": suggested, "need_kw": round(need_kw, 2),
            "loss_kw_per_deg": round(loss_per_deg, 3), "output_now_kw": round(now_kw, 2),
            "reason": reason}
