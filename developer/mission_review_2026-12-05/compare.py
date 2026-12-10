"""Compares two offline runs of the reader on the same photos.
    python3 -I compare.py <run A> <label A> <run B> <label B> [--list N]"""
import collections
import glob
import json
import os
import sys

NAMES = {'ok': 'READ', 'needs_review': 'REVIEW', 'unreadable': 'NO READING'}


def load(run):
    rows = {}
    for f in glob.glob(os.path.join(run, 'rows', '*.json')):
        rows[os.path.basename(f)[:-5]] = json.load(open(f))
    return rows


def status(r):
    return NAMES.get(r.get('status'), str(r.get('status')))


def values(r):
    out = []
    for f in r.get('readings') or []:
        if f.get('status') in ('ok', 'needs_review') and f.get('value') is not None:
            out.append('%s%s %s' % (f.get('value'), ' ' + f['unit'] if f.get('unit') else '',
                                    '' if f.get('status') == 'ok' else '(review)'))
    return out


def main():
    a, la, b, lb = sys.argv[1:5]
    limit = int(sys.argv[sys.argv.index('--list') + 1]) if '--list' in sys.argv else 40
    A, B = load(a), load(b)
    keys = sorted(set(A) & set(B))
    print('photos in both runs: %d (only %s: %d, only %s: %d)' % (len(keys), la, len(set(A) - set(B)), lb, len(set(B) - set(A))))
    for label, rows in ((la, A), (lb, B)):
        c = collections.Counter(status(rows[k]) for k in keys)
        print('  %-22s READ %3d   REVIEW %3d   NO READING %3d' % (label, c['READ'], c['REVIEW'], c['NO READING']))
    kinds = sorted({str(A[k].get('instrument')) for k in keys})
    print('by instrument (READ / REVIEW / NO READING):')
    for kind in kinds:
        ks = [k for k in keys if str(A[k].get('instrument')) == kind]
        ca = collections.Counter(status(A[k]) for k in ks); cb = collections.Counter(status(B[k]) for k in ks)
        print('  %-12s %3d photos   %s %2d/%2d/%2d   %s %2d/%2d/%2d' % (
            kind, len(ks), la, ca['READ'], ca['REVIEW'], ca['NO READING'], lb, cb['READ'], cb['REVIEW'], cb['NO READING']))
    moves = collections.Counter((status(A[k]), status(B[k])) for k in keys if status(A[k]) != status(B[k]))
    same_status_new_values = [k for k in keys if status(A[k]) == status(B[k]) and values(A[k]) != values(B[k])]
    changed = [k for k in keys if status(A[k]) != status(B[k])]
    print('status changes %s -> %s: %d photos %s' % (la, lb, len(changed), dict(moves)))
    print('same status, different values: %d photos' % len(same_status_new_values))
    for k in (changed + same_status_new_values)[:limit]:
        ra, rb = A[k], B[k]
        print('  %s [%s]' % (k[:95], ra.get('instrument')))
        print('      %-10s %-10s %s' % (la, status(ra), '; '.join(values(ra))[:110]))
        print('      %-10s %-10s %s' % (lb, status(rb), '; '.join(values(rb))[:110]))
        why = [x for x in (rb.get('reasons') or []) if x not in (ra.get('reasons') or [])]
        if why:
            print('      why: %s' % ' | '.join(str(x) for x in why)[:200])


if __name__ == '__main__':
    main()
