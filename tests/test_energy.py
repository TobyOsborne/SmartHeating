"""Costs, forecast and flow advice."""

from datetime import datetime
from zoneinfo import ZoneInfo

from custom_components.smart_heating.energy import (
    DEFAULT_BURN_KW,
    EnergyLedger,
    complete_days,
    suggest_flow,
)

LONDON = ZoneInfo("Europe/London")


def _day(ledger, date, hours, outdoor, gas=None):
    ledger.add_tracked(date, 24 * 3600)
    ledger.add_runtime(date, hours * 3600)
    for _ in range(1440):
        ledger.add_outdoor(date, outdoor)
    if gas is not None:
        ledger.set_gas(date, gas, "dcc")


def test_gas_model_learns_base_and_burn_rate():
    led = EnergyLedger()
    for i, (h, out) in enumerate([(1, 12), (2, 10), (3, 8), (4, 6), (5, 4)]):
        _day(led, f"2026-11-0{i + 1}", h, out, gas=4.0 + 6.5 * h)
    base, burn, n, learned = led.gas_model()
    assert learned and n == 5
    assert round(base, 2) == 4.0 and round(burn, 2) == 6.5


def test_gas_model_falls_back_until_enough_varied_days():
    led = EnergyLedger()
    _day(led, "2026-11-01", 2, 8, gas=20)
    base, burn, n, learned = led.gas_model()
    assert not learned and burn == DEFAULT_BURN_KW


def test_forecast_uses_degree_days_and_prices():
    led = EnergyLedger()
    for i, out in enumerate([5.5, 7.5, 9.5, 11.5]):
        hdd = 15.5 - out
        _day(led, f"2026-11-0{i + 1}", 0.4 * hdd, out, gas=3 + 7 * 0.4 * hdd)
    f = led.forecast([("2026-11-10", 5.5), ("2026-11-11", 15.5)], unit_rate=0.077, standing=0.1683)
    assert f["status"] == "ok"
    cold, mild = f["days"]
    assert cold["hours"] == 4.0 and mild["hours"] == 0.0
    assert cold["gas_kwh"] == 31.0  # 3 + 7 × 4
    assert cold["cost"] == round(31 * 0.077 + 0.1683, 2)
    assert f["total"] == round(cold["cost"] + mild["cost"], 2)


def test_forecast_says_learning_at_first():
    f = EnergyLedger().forecast([("2026-11-10", 6.0)], 0.077, 0.17)
    assert f["status"] == "learning" and f["total"] is None


def test_ledger_round_trips_and_keeps_sixty_days():
    led = EnergyLedger()
    for i in range(70):
        led.add_runtime(f"2026-{1 + i // 28:02d}-{1 + i % 28:02d}", 60)
    assert len(led.days) == 60
    again = EnergyLedger.from_dict(led.to_dict())
    assert again.to_dict() == led.to_dict()


LIVING_ROOM = [(2060, 1.3), (1400, 1.3), (1380, 1.3)]


def test_flow_advice_waits_for_warmup_learning():
    out = suggest_flow(half_life_h=36.8, free_heat=1.1, warmup_per_kw=None, warmup_confidence=0,
                       goal=18, outdoor=7, radiators=LIVING_ROOM, drop=10, current_flow=60)
    assert out["status"] == "learning" and out["suggested"] is None


def test_flow_advice_finds_lowest_flow_that_holds_the_room():
    # k = ln2/36.8 h, C = 1/0.2 = 5 kWh/°C -> H ≈ 0.094 kW/°C; need ≈ 0.94 kW at 7° outside
    out = suggest_flow(half_life_h=36.8, free_heat=1.1, warmup_per_kw=0.2, warmup_confidence=80,
                       goal=18, outdoor=7, radiators=LIVING_ROOM, drop=10, current_flow=60)
    assert out["status"] == "ok"
    assert 0.9 < out["need_kw"] < 1.0
    assert out["suggested"] == 45  # 41° gives 1.28 kW ≥ 1.3 × 0.94, rounded up to 45
    assert "condense" in out["reason"]
    cold = suggest_flow(half_life_h=36.8, free_heat=1.1, warmup_per_kw=0.05, warmup_confidence=80,
                        goal=18, outdoor=-3, radiators=LIVING_ROOM, drop=10, current_flow=60)
    assert cold["suggested"] > 60


def test_part_recorded_day_is_not_taken_as_a_hot_water_day():
    # Recording started mid-evening, after the old system had done that day's heating
    led = EnergyLedger()
    led.add_tracked("2026-11-22", 3 * 3600)
    led.add_outdoor("2026-11-22", 7)
    led.set_gas("2026-11-22", 21.8, "dcc")
    base, burn, n, learned = led.gas_model()
    assert n == 0 and base == 3.0 and not learned


# ------------------------------------------------------------ gas from meter statistics


def _hours(day: str, tz=LONDON) -> list[float]:
    start = datetime.fromisoformat(day).replace(tzinfo=tz).timestamp()
    end = datetime.fromisoformat(day).replace(tzinfo=tz)
    from datetime import timedelta
    n = round(((end + timedelta(days=1)).timestamp() - start) / 3600)
    return [start + i * 3600 for i in range(n)]


def test_complete_days_only_counts_days_with_every_hour():
    full = {h: 1.0 for h in _hours("2026-11-28")}
    part = {h: 1.0 for h in _hours("2026-11-29")[:10]}  # data stopped mid-morning (DCC runs late)
    assert complete_days({**full, **part}, LONDON) == {"2026-11-28": 24.0}


def test_complete_days_handles_clock_change_days():
    spring = {h: 1.0 for h in _hours("2026-03-29")}  # 23 hours in London
    assert len(spring) == 23
    assert complete_days(spring, LONDON) == {"2026-03-29": 23.0}


def _hourly_world(burn_kw=12.0, base_h=0.4, days=4, lag=0.4):
    """Boiler runs of 20 min at 07:10, 12:40 and 18:10 each day; meter readings land partly an hour late."""
    led = EnergyLedger()
    t0 = int(datetime(2026, 11, 20, tzinfo=LONDON).timestamp())
    gas = {}
    for i in range(days * 24):
        h = t0 + i * 3600
        rec = led.hour(h)
        rec.tracked_s = 3600
        if i % 24 in (7, 12, 18):
            rec.on_s = 1200
            fired = burn_kw * 1200 / 3600
            gas[h] = gas.get(h, 0) + fired * (1 - lag)
            gas[h + 3600] = gas.get(h + 3600, 0) + fired * lag
        gas[h] = gas.get(h, 0) + base_h
    for h, kwh in gas.items():
        led.set_hour_gas(h, kwh)
    return led


def test_burn_rate_is_learned_from_hours_despite_late_meter_readings():
    led = _hourly_world()
    bm = led.burn_model()
    assert bm is not None and bm["runs"] == 12
    assert abs(bm["burn_kw"] - 12.0) < 0.3
    assert abs(bm["base_kwh_h"] - 0.4) < 0.05
    base, burn, _, learned, method = led.gas_model_detail()
    assert learned and method == "hourly" and abs(burn - 12.0) < 0.3
    assert abs(base - 0.4 * 24) < 1.5  # no whole days yet: base from quiet hours


def test_burn_rate_waits_for_enough_runs_and_skips_gaps():
    led = _hourly_world(days=1)  # three runs = 1 h of firing: not enough yet
    assert led.burn_model() is None
    led = _hourly_world()
    for rec in led.hours.values():
        if rec.on_s:
            rec.gas_kwh = None  # meter unavailable during every run: never read as 0
    assert led.burn_model() is None


def test_hourly_burn_rate_feeds_the_daily_base():
    led = _hourly_world()
    for i, h in enumerate([1.0, 1.5, 2.0]):
        _day(led, f"2026-11-0{i + 1}", h, 8, gas=5.0 + 12.0 * h)
    base, burn, n, learned, method = led.gas_model_detail()
    assert method == "hourly" and n == 3
    assert abs(base - 5.0) < 0.5  # whole days, less the hourly burn rate


def test_todays_running_total_is_not_a_whole_day():
    led = EnergyLedger()
    for i, (h, out) in enumerate([(1, 12), (2, 10), (3, 8), (4, 6), (5, 4)]):
        _day(led, f"2026-11-0{i + 1}", h, out, gas=4.0 + 6.5 * h)
    led.days["2026-11-05"].gas_source = "live"
    assert led.gas_model()[2] == 4


def test_ledger_loads_the_old_days_only_format():
    old = {"2026-11-21": {"hours": 1.5, "gas_kwh": 21.8, "cost": 1.68, "tracked_s": 86400}}
    led = EnergyLedger.from_dict(old)
    assert led.days["2026-11-21"].gas_kwh == 21.8 and led.days["2026-11-21"].gas_source is None
    assert led.hours == {}
    led.track_hour(1_795_000_000, 60, True)
    again = EnergyLedger.from_dict(led.to_dict())
    assert again.to_dict() == led.to_dict() and again.hours[1_794_999_600].on_s == 60


def test_placeholder_zero_days_are_not_real_gas():
    from custom_components.smart_heating.energy import DayRecord, plausible_gas
    heated = DayRecord(hours=1.5, tracked_s=86400)
    assert not plausible_gas(heated, 0.0)  # boiler ran 1.5 h: 0 kWh is padding, not gas
    assert not plausible_gas(heated, 0.14)
    assert plausible_gas(heated, 20.5)
    assert plausible_gas(DayRecord(hours=0.0, tracked_s=86400), 0.0)  # away, nothing on: a real 0
    assert not plausible_gas(DayRecord(), 0.0)  # day not recorded: can't tell, so not a 0
    assert not plausible_gas(None, 0.0)
    assert plausible_gas(None, 18.0)


def test_models_ignore_implausible_stored_days():
    led = EnergyLedger()
    for i, (h, out) in enumerate([(1, 12), (2, 10), (3, 8), (4, 6), (5, 4)]):
        _day(led, f"2026-11-0{i + 1}", h, out, gas=4.0 + 6.5 * h)
    _day(led, "2026-11-06", 1.5, 7, gas=0.0)  # stored before this fix
    base, burn, n, learned = led.gas_model()
    assert n == 5 and round(burn, 2) == 6.5


# ------------------------------------------------------------ boiler time from the recorder


def _ts(hh, mm=0, ss=0, day=30):
    return datetime(2026, 11, day, hh, mm, ss, tzinfo=LONDON).timestamp()


def test_rebuild_restores_runs_lost_to_restarts():
    """30 Nov: runs 10:00:00-10:26:47 and 15:26-15:40, with restarts/reloads in between that
    reset the live count. The day's real total is about 0.68 h."""
    led = EnergyLedger()
    led.add_tracked("2026-11-30", 3600)
    led.add_runtime("2026-11-30", 0.23 * 3600)  # what live tracking had left after the reloads
    led.add_run("2026-11-30")
    changes = [(_ts(0), False), (_ts(10), True), (_ts(10, 26, 47), False), (_ts(15, 26), True),
               (_ts(15, 40), False)]
    led.rebuild_from_history(changes, end=_ts(16), tz=LONDON)
    rec = led.days["2026-11-30"]
    assert round(rec.hours, 3) == round((26 * 60 + 47 + 14 * 60) / 3600, 3)  # 0.68 h
    assert rec.runs == 2
    assert rec.tracked_s == 16 * 3600
    # Hours: 10:00 holds the first run, 15:00 the second, and every hour counts as recorded
    assert led.hours[int(_ts(10))].on_s == 26 * 60 + 47
    assert led.hours[int(_ts(15))].on_s == 14 * 60
    assert led.hours[int(_ts(12))].on_s == 0 and led.hours[int(_ts(12))].tracked_s == 3600


def test_rebuild_counts_a_run_still_going_and_never_lowers_figures():
    led = EnergyLedger()
    led.add_runtime("2026-11-30", 2 * 3600)  # more than history shows: keep it
    changes = [(_ts(0), False), (_ts(15, 26), True)]
    led.rebuild_from_history(changes, end=_ts(15, 56), tz=LONDON)
    assert led.days["2026-11-30"].hours == 2.0
    assert led.days["2026-11-30"].runs == 1
    led2 = EnergyLedger()
    led2.rebuild_from_history(changes, end=_ts(15, 56), tz=LONDON)
    assert led2.days["2026-11-30"].hours == 0.5  # the running spell up to now


def test_rebuild_splits_a_run_over_midnight_and_covers_part_days_from_where_history_starts():
    led = EnergyLedger()
    # History starts at 22:00 on the 29th, part-way through that day
    changes = [(_ts(22, day=29), False), (_ts(23, 30, day=29), True), (_ts(0, 30), False)]
    led.rebuild_from_history(changes, end=_ts(8), tz=LONDON)
    early = led.days["2026-11-29"]
    assert early.hours == 0.5 and early.runs == 1 and early.tracked_s == 2 * 3600  # not a full day
    rec = led.days["2026-11-30"]
    assert rec.hours == 0.5 and rec.runs == 0  # the run began the day before
    assert led.hours[int(_ts(23, day=29))].on_s == 1800  # hours from 22:00 on are rebuilt


def test_rebuild_with_a_run_already_going_at_the_window_start():
    led = EnergyLedger()
    changes = [(_ts(0), True), (_ts(0, 15), False)]
    led.rebuild_from_history(changes, end=_ts(1), tz=LONDON)
    assert led.days["2026-11-30"].hours == 0.25 and led.days["2026-11-30"].runs == 0
