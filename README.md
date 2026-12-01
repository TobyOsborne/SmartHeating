# Smart Heating

A Home Assistant integration that heats by zones and a priority list, so the boiler
has enough open radiator to burn efficiently and spare heat goes where it is useful.
The design is in the "Smart Heating – Proposal & Structure" doc.

## Status

**0.2.0 – dry run.** Installs from the Marketplace as a custom repository and starts in
**dry run**: it reads the thermometers, boiler and flow temperature, decides every minute,
and shows what it would do, but sends nothing to the boiler or the TRVs. Turn off
`switch.smart_heating_dry_run` to let it take control.

| Entity | Shows |
| --- | --- |
| `select.smart_heating_profile` | Running profile |
| `select.smart_heating_mode` | Auto, Manual or Off (frost protection runs in all three) |
| `switch.smart_heating_dry_run` | On = decide and display only |
| `binary_sensor.smart_heating_boiler` | Whether the boiler should be on |
| `binary_sensor.smart_heating_<radiator>_open` | Each radiator, with its reason and modelled kW |
| `sensor.smart_heating_<zone>` | heating / satisfied / waiting / idle / window / frost / offline / boost / minimum (`boost` only while a boost is heating it; the `boost` attribute says whether one is set) |
| `sensor.smart_heating_open_capacity` | Open radiator kW against the boiler minimum |
| `sensor.smart_heating_reason` | Why the boiler is on or off, plus recent notifications |

Services: `smart_heating.set_profile`, `set_mode`, `boost`, `cancel_boost`, `resume`, `recalculate`.

Radiators, zones and profiles start from `seed.py` and are stored in `.storage/smart_heating`.
The setup panel for editing them comes in a later release.

| File | What it holds |
| --- | --- |
| `model.py`, `controller.py` | Data model and the control algorithm (no Home Assistant imports) |
| `seed.py`, `store.py` | Starting configuration; conversion to and from storage |
| `coordinator.py` | Runs the controller in HA, applies decisions, checks TRVs took them |
| `config_flow.py`, entity platforms | Setup form and entities |

## Run the tests

```bash
python3 -m pip install pytest-homeassistant-custom-component
python3 -m pytest -q
```

## Heating panel (0.3.0)

A **Heating** item appears in the sidebar:

- **Now** – profile, mode and dry run; what the boiler wants and why; open radiator output vs what the boiler needs; every room with its target and a Boost button; every radiator and why it's open or closed.
- **Profiles** – edit, add, duplicate or delete profiles, reorder the priority list, set targets, buffer rooms and spare-heat mode.
- **Zones / Radiators** – thermometers, which radiators heat each room, window detection, TRVs and rated outputs.
- **Learning** – per room: cooling half-life, free heat, settling temperature, warm-up rate and a confidence rating for each. Seeded from the old Pi's numbers.
- **Settings** – boiler minimums, hold times, frost protection and the outdoor sensor.

Edits are held until you press **Save**; invalid configurations are rejected and nothing changes.

## Profile rules (set up in Home Assistant, labelled `heating_rule`)

| Automation | Does |
| --- | --- |
| Heating rule - Night | `schedule.heating_night` (21:00–10:00) → Night, unless away; schedule ends → resume |
| Heating rule - Away | `binary_sensor.heating_away` (beyond `input_number.heating_away_distance` for 20 min, with `input_boolean.heating_away_mode` on) → Away; back → resume |
| Heating rule - Office in use | Socket (Office) above 50 W for 5 min, daytime, not away → Office; socket off or 15-min max below 50 W → resume |
| Heating rule - Resume | `smart_heating.resume` → `script.heating_resume_schedule` |

`script.heating_resume_schedule` picks Away, then Night, then Living Room.

## Room minimums (0.4.0)

Each zone can have a **minimum** (Zones tab). It applies in every profile: whenever the boiler is
running, rooms below their minimum open first, coldest first, and stop once they reach it (with the
zone's hysteresis). A minimum never starts the boiler on its own; frost protection does that.

## Thermometer glitch filter (0.4.1)

Room thermometer readings outside -10–45°, or jumping more than 3° from the last good reading, are
ignored and the last good value is kept. A jump that holds steady for 5 minutes is accepted (the
sensor really moved). A thermometer that only sends glitches goes offline after the usual 15 minutes.
Each zone sensor shows `ignored_readings` and `last_ignored`; the Now tab shows them too.

## Costs and flow temperature (0.5.0)

The **Costs & flow** tab and four sensors:

| Entity | Shows |
| --- | --- |
| `sensor.smart_heating_boiler_hours_today` | Boiler on-time today (2 decimals; `minutes` and `runs` attributes) |
| `sensor.smart_heating_heating_cost_today` | Estimated gas cost today (hot-water base + burn rate × boiler hours, at the meter's unit rate and standing charge) |
| `sensor.smart_heating_heating_cost_next_7_days` | Forecast from boiler hours per degree-day and the weather forecast; `days` attribute per day |
| `sensor.smart_heating_suggested_flow_temperature` | Lowest flow that lets the primary room's radiators hold its goal (from learned cooling and warm-up) |

Each day's boiler hours and mean outdoor temperature are stored. The weather entity is set in Settings.

### Gas from the local Glow display (0.7.0)

The gas meter is set in **Settings → Devices & services → Smart Heating → Configure**, defaulting to
the Hildebrand Glow display's sensors: the cumulative gas reading, gas today, unit rate, standing
charge and gas power, plus a fallback statistic (`bright_meter:gas_consumption`, the DCC data).

- **Past days** come from the cumulative reading's hourly recorder statistics. A day is filed only
  when every hour of it has a statistic; otherwise the DCC statistics fill it if they are complete
  for that day, and if neither is, the day stays blank. The last 14 days are re-read at startup
  and at five past every hour, so late DCC data fills gaps as it arrives.
- **Placeholder zeros aren't gas.** The DCC statistics pad hours not yet delivered with rows of 0,
  so a "complete" day can sum to 0. A day whose total is less than 1 kW for each hour the boiler
  ran (or exactly 0 on a day this integration didn't record) is treated as not delivered: blank,
  left out of the models, and re-checked every hour. A fallback total below what the Glow already
  measured that day is rejected too. A recorded day with no boiler time can still be a real 0.
- **Today** is measured: the reading now less the reading at midnight (from statistics), or the
  Glow's own "today" figure once it has reset for the day. Only if the meter can't say does it fall
  back to the estimate (`source` attribute: `meter` or `estimate`). Unavailable or unknown readings
  are never taken as 0; the last good figure stands.
- **Cost** = gas kWh × unit rate, plus the standing charge for today and the forecast (recent days
  show gas cost only). The Glow's cost sensor isn't used, as it already includes the standing charge.
- **Burn rate** is learned hour by hour: base load is the average gas in hours with the boiler off
  (that hour and the one before, as readings arrive every 30 minutes), and each boiler run's gas,
  less that base, over its firing time gives kW while firing. It needs 24 quiet hours and 3 runs
  totalling 1.5 hours of firing; until then whole days are fitted, then typical figures.
  `model_method` on the cost sensor says which is in use.

## Boost, frost, learning and notifications (0.6.0)

- **Frost protection is always on.** It is no longer a mode: in Auto, Manual and Off, any room
  below the frost temperature opens every radiator in the house and runs the boiler until that
  room is back above it. Opening them all gives the boiler one long burn rather than short runs
  for one room after another.
  A stored Frost mode becomes Off, which now does the same job.
- **Boost works in Manual mode.** Manual still leaves the radiators and boiler alone, except for
  boosts (and frost): a boosted room below its target (the boost's target, else the profile's
  target for that room, else the profile goal) opens its radiators and runs the boiler, with the
  usual minimum on/off times. When it reaches target or the boost ends, the radiators it opened
  close again, and the boiler goes off only if the boost turned it on.
- **Boost in Auto only shows while the boiler runs.** *(Superseded in 0.7.2: a boost in Auto now
  runs the boiler itself.)* A boost with no target on a room outside the profile now heats it to
  the profile goal rather than doing nothing.
- **Warm-up rate learns from each heating run.** It used to need the boiler on for a whole clock
  hour, which real 15–25 minute runs never managed. Now each run is used: the first 5 minutes are
  skipped while radiators heat up, then the room's temperature slope (with the cooling it would have
  done added back) gives °C/h per kW. Runs need 12 minutes of usable data and count by their length.
- **Cooling is learned in every room.** A room counts as cooling naturally once the boiler has been
  off 15 minutes, whether or not its valves are open, so the primary room (whose valves stay open
  between runs) learns too.
- **Notifications** (Settings → Notifications, both off by default): the boiler turning on or off
  (why, how long that run lasted, total today), and a daily summary at a chosen time (boiler time
  and runs today, estimated cost, tomorrow's forecast).

## Fixes (0.7.2)

- **Boost in Auto works in any profile.** A boosted room below its target opens its radiators and
  runs the boiler (with the usual minimum on/off times), whatever the profile and its spare-heat
  mode, until it reaches the target or the boost ends. Before, it only had an effect for rooms
  in a buffer/fill profile while the boiler was already running. The Boost button now shows in
  Auto at all times.
- **Quiet thermometers aren't offline.** Thermometers report on change, so a cold, closed-off room
  can hold one reading all night (the Office sat at 12.3° from 03:13 to 10:52). Such a room used
  to count as offline after 3 h, so its minimum and boosts were skipped. Now a thermometer that
  still shows a value is offline only after 24 h of silence (Settings → "Offline if silent
  otherwise"); one that is unavailable keeps its last value for 3 h ("Offline if unavailable
  for"). While a room is heated, silence for 45 min since its heating began still means offline.
- **Boiler hours survive restarts and reloads.** At startup the last 7 days of boiler time
  (per day and per clock hour, runs included) are rebuilt from the recorder's history of the
  boiler switch, so runs before a restart, and the hours around it, still count towards today's
  hours, cost and the burn-rate model. Figures are only ever raised, never lowered.
- Reason text says "heating to 14.5° + 0.3° overrun" when the primary room is above its goal but
  the boiler is running on through the band, rather than "14.7° below 14.5° goal".
