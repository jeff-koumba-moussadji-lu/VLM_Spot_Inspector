# Labelling inspections for VLM_Spot_Inspector (1.4.0)

Labels are optional. They make readings more reliable (right unit, right scale, the right values of a screen).
Without them the reader still reads every photo, as before.

## Where

Either on the inspection itself (Orbit/tablet **metadata tags**, one tag per line), or in the **asset table**
(`assets.csv`, one row per inspection or per name pattern). Tags win over the table.

## Tags

| Tag | Example | Meaning |
|---|---|---|
| `type=` | `dial`, `display`, `photohelic`, `rotameter`, `level`, `lamp`, `none` | what the photo shows. `none`: no instrument, not read |
| `range=` | `0-200`, `-30-60`, `50-550` | full printed scale of a dial. For a display: the value can only be in this range |
| `unit=` | `psi`, `bar`, `°F`, `kgf/cm²` | unit to report |
| `count=` | `2` | gauges in one photo |
| `field=` | `Dew Point:°C:-110:20` | one tag per display value to report: name, unit, optional low and high |

Examples:

```
analog pressure gauge        type=dial   range=0-200   unit=psi
two gauges in one photo      type=dial   range=0-200   unit=psi   count=2
thermometer                  type=dial   range=50-550  unit=°F
dew point transmitter        type=display   field=Dew Point:°C:-110:20
HygroPro                     type=display   field=Dew Point:°F:-200:60   field=Temperature:°F:0:150   field=Pressure:psig:0:250
Rosemount transmitter        type=display   field=Pressure:psi:0:200
rotameter                    type=rotameter   unit=SCFH
thermal-camera stop          type=none
```

## Rules

1. One tag per line, `name=value`, no spaces around `=` needed. Case does not matter.
2. Give both ends of a range. A value outside the range is never READ.
3. For a display, list only the values you want. Other numbers on the screen (setpoints, plate numbers, the clock)
   are left out of Key Results. The listed names become the Key Result names, so keep them the same on every
   instrument of a kind ("Pressure", not "Press" on one and "Pressure" on another).
4. Keep the Asset ID unique per physical instrument (`OC19-PG01`): Orbit keeps one history per Asset ID.
5. A tag the kit cannot understand is ignored and named in the card's notes; it never stops a reading.

## The asset table instead of tags

Same words, one row per inspection; a name ending in `*` covers all inspections starting with it:

```
asset_id_or_action,instrument,count,low,high,unit,quantities,fields,note
Temp_ashcroft_*,dial,1,50,550,°F,,Temperature:°F,Ashcroft bimetal thermometer
rosemount_digital_press*,display,,,,,,Pressure:psi:0:200,decimal point is faint
```

Install it with `bash ASSET_TABLE.sh ~/Downloads/assets.csv`. An exact name wins over a pattern, a longer
pattern over a shorter one.
