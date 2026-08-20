# Regional Water Authority for Home Assistant

Brings hourly water usage from the [South Central Connecticut Regional Water
Authority](https://www.rwater.com/) customer portal (`myaccount.rwater.com`) into Home
Assistant, including its **Water dashboard**.

## What you get

Per meter register, a device with:

| Entity | Description |
| --- | --- |
| `Latest hour usage` | The most recent hour that has a reading |
| `Usage today` | Sum of the hours published for today so far |
| `Usage yesterday` | Yesterday's total |
| `Last reading` | Timestamp of the newest hour available — shows how far behind the utility is |
| `Meter reading` | Latest billed cumulative meter index |

Plus **long-term hourly statistics** (`rwater:<account>_<service>_<meter>_<register>_water_consumption`),
which is what the Water dashboard consumes.

## Installation

### HACS (custom repository)

[![My Home Assistant](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=ygelfand&repository=rwater-hacs&category=Integration)

Click the badge to add this repo to HACS in one step, or add it manually:

1. HACS → ⋮ → **Custom repositories**
2. Add `https://github.com/ygelfand/rwater-hacs` with category **Integration**
3. Install **Regional Water Authority**, then restart Home Assistant

### Manual

Copy `custom_components/rwater` into your Home Assistant `config/custom_components/` and restart.

### Then

Settings → **Devices & Services** → **Add Integration** → **Regional Water Authority**, and
sign in with your `myaccount.rwater.com` email and password. Every account, service, meter
and register on the login is discovered automatically.

## Adding it to the Water dashboard

*Settings → Dashboards → Energy → Water consumption → Add water source*, and pick the
`… water consumption` statistic for your meter.

## Options

| Option | Default | Meaning |
| --- | --- | --- |
| Days of history to import | 30 | Backfilled in the background after setup. `0` imports everything the account still has. |
| Days to re-check each poll | 3 | How far back each poll re-reads to collect late-arriving hours. |

## Notes

Usage is published several hours behind real time, so the dashboard always trails the
current hour. Each poll re-reads the last few days and rewrites those hours in place,
picking up late and corrected values without double-counting.

Polling runs hourly. Backfill runs in the background after setup and resumes where it
left off if interrupted.

## Development

```
make check    # lint, tests, metadata, byte-compile
make test     # parsing tests only
```

## Disclaimer

Unofficial and not affiliated with the Regional Water Authority or Itineris. It reads
your own account data through the portal's own endpoints, which may change without
notice.
