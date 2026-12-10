"""assets.csv for the test robots (OC-RBT671-02/07/13/16): the OC19 table (assets_3.csv) plus
* the fields every drive keypad shows (seen on the 3-5 Dec photos), with ranges and decimals, so that numbers
  on danger signs or the keypad's status line are never reported, and each value gets its name;
* rows for inspections the table did not have (OC19-1 IWS HF Press A and SCW missions)."""
import csv
import io
import re
import sys

src, dst = sys.argv[1], sys.argv[2]
rows = list(csv.DictReader(open(src, encoding='utf-8-sig')))
cols = ['asset_id_or_action', 'instrument', 'count', 'low', 'high', 'unit', 'quantities', 'fields', 'note']

KEYPAD = 'Speed:rpm:0:3600|Frequency:Hz:0:60:decimals=1|Current:A:0:400:decimals=1'
KEYPAD_SP = 'Speed reference:%:0:100:decimals=1|Current:A:0:400:decimals=1|Analog output:mA:0:20:decimals=1'
NOTE = 'ABB drive keypad (seen 3-5 Dec): speed rpm, frequency Hz, current A'
NOTE_SP = 'ABB drive keypad (seen 5 Dec): speed reference % SP, current A, analog output mA'
keypad_families = re.compile(r'^(OCBC1-OCR11[1467]|OCPB1A-OCR118|OCPB1A-OCR24[12]|FB1A-OCR243|FB1A-OCR104|OCPB1A-OCR420)-')
sp_screens = {'OCPB1A-OCR266-1-77RA', 'OCPB1A-OCR266-1-78RA', 'OCPB1A-OCR266-2-78RA', 'OCPB1A-OCR266-2-79-MXRA',
              'OCPB1A-OCR266-2-79-SEPRA', 'OCPB1A-VFD266-1-76RA'}
rpm_screens = {'OCPB1A-OCR266-1-65RA', 'OCPB1B-OCR266-2-95RA'}
other_266 = {'OCPB1A-OCR266-1-79-SEPRA', 'OCPB1A-OCR266-2-65RA', 'OCPB1A-OCR266-1-78RA', 'OCPB1A-OCR266-2-79RA',
             'OCPB1A-OCR266-1-79-MXRA', 'OCPB1B-OCR266-1-95RA'}
allen_bradley = {
    'OCPB1A-OCR282-1-00RA': ('Current:A:0:400|Bus voltage:VDC:0:900', 'Allen-Bradley keypad: torque current, Amps, Bus VDC'),
    'OCPB1A-OCR282-1-10RA': ('Current:A:0:400', 'Allen-Bradley keypad: Amps (one big value)'),
    'OCPB1A-OCR282-2-10RA': ('Current:A:0:400|Bus voltage:VDC:0:900|Output voltage:V:0:600',
                             'Allen-Bradley keypad: Amps, Bus VDC, Out Vlts'),
}
changed, added = 0, 0
names = {r['asset_id_or_action'] for r in rows}
for r in rows:
    n = r['asset_id_or_action']
    if r['instrument'] == 'display' and keypad_families.match(n) and not r.get('fields'):
        r['fields'], r['note'] = KEYPAD, (r.get('note') or NOTE)
        changed += 1
new = []
for n in sorted(sp_screens | rpm_screens | other_266 | set(allen_bradley)):
    if n in names:
        continue
    if n in sp_screens:
        new.append({'asset_id_or_action': n, 'instrument': 'display', 'fields': KEYPAD_SP, 'note': NOTE_SP})
    elif n in rpm_screens:
        new.append({'asset_id_or_action': n, 'instrument': 'display', 'fields': KEYPAD, 'note': NOTE})
    elif n in allen_bradley:
        new.append({'asset_id_or_action': n, 'instrument': 'display', 'fields': allen_bradley[n][0], 'note': allen_bradley[n][1]})
    else:
        new.append({'asset_id_or_action': n, 'instrument': 'display',
                    'note': 'ABB drive keypad; screen not readable on the 4 Dec photo (rpm/Hz/A or % SP/A/mA)'})
for pattern, note in (('OCPB1A-TI266-*', 'thermal stop (HF Press A)'), ('OCPB1B-TI266-*', 'thermal stop (HF Press A)'),
                      ('OCPB1A-TI282-*', 'thermal stop (SCW)'), ('OCPB1A-TI711-*', 'thermal stop (SCW)'),
                      ('FB1A-TI243-2-80RB', 'thermal stop'), ('OCPB1A-TI420-2C-20BRA', 'thermal stop')):
    if pattern not in names:
        new.append({'asset_id_or_action': pattern, 'instrument': 'none', 'note': note})
added = len(new)
# exact rows must come before the pattern rows of the same family: insert new exact rows before the first pattern row
first_pattern = next((i for i, r in enumerate(rows) if '*' in r['asset_id_or_action']), len(rows))
rows = rows[:first_pattern] + [r for r in new if '*' not in r['asset_id_or_action']] + rows[first_pattern:] + \
    [r for r in new if '*' in r['asset_id_or_action']]
out = io.StringIO()
w = csv.DictWriter(out, fieldnames=cols, lineterminator='\n')
w.writeheader()
for r in rows:
    w.writerow({c: r.get(c, '') or '' for c in cols})
open(dst, 'w', encoding='utf-8').write(out.getvalue())
print('%d keypad rows given fields, %d rows added, %d rows in total -> %s' % (changed, added, len(rows), dst))
