# Asset table and Orbit tags

The reader works from the photo alone, but it's more accurate when it knows what instrument it's looking at: its
type, its range and its unit. There are two ways to tell it. Both are optional.

| Way | Where | Best for |
|---|---|---|
| **Orbit metadata tags** | On the inspection itself, in Orbit or on the tablet | One-off changes on a single robot |
| **Asset table** | `sites/ALL_SITES/assets.csv` in the package | Every robot, every site, kept in one place |

When both exist, the Orbit tags win.

## The asset table

One table covers every site: `sites/ALL_SITES/assets.csv` (787 inspections in 1.6.8). INSTALL_ALL puts it on every
robot without asking. It's a plain CSV file you can open in Excel.

```
asset_id_or_action,instrument,count,low,high,unit,quantities,fields,note
OCPB1A-PI212-2-30RC,dial,2,0,200,psi,,,2 gauges
FB1A-PI243-3A-40RB,dial,1,0,600,kPa,,,face: 0-600 kPa (large numbers) with an outer 0-85 psi ring
OCPB1A-OCR241-1-74RA,display,,,,,,Speed:rpm:0:3600|Frequency:Hz:0:60:decimals=1|Current:A:0:400:decimals=1,ABB drive keypad
OCPB1A-TI118-1-20RA,none,,,,,,,
```

| Column | Meaning |
|---|---|
| `asset_id_or_action` | The inspection's Asset ID or name. A name ending in `*` covers every inspection starting with it. An exact name wins over a pattern. |
| `instrument` | `dial`, `display`, `photohelic`, `rotameter`, `level`, `lamp`, or `none` (not read) |
| `count` | Number of gauges in one photo (for example `2` for an inlet/outlet pair) |
| `low`, `high` | The full printed scale, for example `0` and `200`. A value outside it is never READ. |
| `unit` | The unit to report: `psi`, `kPa`, `bar`, `°F`, … |
| `quantities` | For drive keypads: `speed;frequency;current` |
| `fields` | For displays: the values to report, as `Name:unit:low:high`, separated by `\|`. Add `:decimals=1` when the screen always shows one decimal. |
| `note` | Free text for people. |

### Changing the table

1. Edit `sites/ALL_SITES/assets.csv` (keep the header line and the column order).
2. To merge in another site's table, use `python3 developer/merge_tables.py`. It stops if the same inspection is
   described differently in two tables.
3. Put it on a robot with `ASSET_TABLE`, or build a new package so every robot gets it on its next update.

Keep the `unit` and range of the **printed scale**. On a gauge with two scales (for example kPa and psi), use the
scale with the bigger numbers.

## Orbit metadata tags

On the inspection, one tag per line:

| Tag | Example | Meaning |
|---|---|---|
| `type=` | `dial`, `display`, `none` | What the photo shows. `none` means it isn't read. |
| `range=` | `0-200` | Full printed scale. |
| `unit=` | `psi` | Unit to report. |
| `count=` | `2` | Gauges in one photo. |
| `field=` | `Dew Point:°C:-110:20` | A display value to report (one tag per value). |

Examples:

```
analog pressure gauge     type=dial   range=0-200   unit=psi
two gauges in one photo   type=dial   range=0-200   unit=psi   count=2
thermometer               type=dial   range=50-550  unit=°F
dew point display         type=display   field=Dew Point:°C:-110:20
```

More details and examples are in [`sites/TAGS.md`](../sites/TAGS.md).

## Tips for good photos

- The instrument should fill most of the photo. A close zoom that misses by a few centimetres gives NO READING;
  a slightly wider shot is more reliable.
- Avoid glare on screens and glass faces.
- Point the camera at the screen or gauge itself, not at the label or warning sign next to it.
