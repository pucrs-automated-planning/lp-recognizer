#!/usr/bin/env python3
"""Compare segmented operator counting with the ladder and the OpSearch loop.

Usage: ./analyse_segmented.py segmented-output/<tag>.json [compare-output] [--by-domain]

The second argument is the output of compare_methods.py, which holds the
ladder and repair-loop records for the same tasks.
"""

import glob
import json
import os
import statistics
import sys


def ok(entry):
    return bool(entry and entry.get('solved') and entry.get('val_valid')
                and entry.get('complies'))


def pct(part, whole):
    return 100.0 * part / whole if whole else float('nan')


def main():
    args = [a for a in sys.argv[1:] if not a.startswith('--')]
    records = json.load(open(args[0]))['records']
    reference = {}
    for path in glob.glob(os.path.join(args[1] if len(args) > 1 else 'compare-output',
                                       '*.json')):
        job = os.path.basename(path)[:-5]
        for record in json.load(open(path)):
            reference[(job, record['instance'])] = record
    rows = []
    problems = []
    for record in records:
        other = reference.get((record['job'], record['instance']), {})
        methods = other.get('methods') or {}
        ladder, full = methods.get('ladder'), methods.get('opsearch-full')
        solved = record.get('status') == 'solved'
        if solved and not (record.get('val_valid') and record.get('complies')):
            problems.append(('INVALID PLAN', record['job'], record['instance']))
        known = [m['plan_cost'] for m in (ladder, full) if ok(m)]
        if solved:
            known.append(record['cost'])
        bound = record.get('lower_bound')
        if bound is not None and known and bound > min(known) + 1e-6:
            problems.append(('BOUND ABOVE A KNOWN PLAN', record['job'],
                             record['instance'], bound, min(known)))
        if record.get('status') == 'infeasible' and known:
            problems.append(('INFEASIBLE BUT A PLAN EXISTS', record['job'],
                             record['instance']))
        rows.append(dict(record=record, ladder=ladder, full=full, solved=solved,
                         noisy='noisy' in record['job'],
                         domain=record['job'].split('-optimal')[0].split('-suboptimal')[0],
                         lp_failed=other.get('status') == 'LP_FAILED',
                         h_c=other.get('h_c')))
    print('%d tasks; %d consistency problems' % (len(rows), len(problems)))
    for problem in problems[:20]:
        print('  ', problem)

    def report(title, group):
        if not group:
            return
        n = len(group)
        seg = [g for g in group if g['solved']]
        cert = [g for g in seg if g['record'].get('certified_optimal')]
        lad = [g for g in group if ok(g['ladder'])]
        ful = [g for g in group if ok(g['full'])]
        times = [g['record']['time'] for g in seg]
        statuses = {}
        for g in group:
            statuses[g['record'].get('status')] = statuses.get(g['record'].get('status'), 0) + 1
        print('\n%s: %d tasks' % (title, n))
        print('  plan found        segmented %5.1f%%   ladder %5.1f%%   opsearch-full %5.1f%%'
              % (pct(len(seg), n), pct(len(lad), n), pct(len(ful), n)))
        print('  certified optimal segmented %5.1f%%   ladder %5.1f%%   opsearch-full %5.1f%%'
              % (pct(len(cert), n),
                 pct(sum(1 for g in lad if g['ladder'].get('certified_optimal')), n),
                 pct(sum(1 for g in ful if g['full'].get('certified_optimal')), n)))
        if times:
            print('  segmented time when solved: median %.2f s, mean %.2f s, max %.1f s; '
                  'iterations median %d, max %d'
                  % (statistics.median(times), statistics.mean(times), max(times),
                     statistics.median(g['record']['iterations'] for g in seg),
                     max(g['record']['iterations'] for g in seg)))
        both = [g for g in seg if ok(g['ladder'])]
        if both:
            cheaper = sum(1 for g in both if g['record']['cost'] < g['ladder']['plan_cost'])
            costlier = sum(1 for g in both if g['record']['cost'] > g['ladder']['plan_cost'])
            print('  against the ladder (%d both): cheaper %d, equal %d, costlier %d; '
                  'mean cost %.2f against %.2f'
                  % (len(both), cheaper, len(both) - cheaper - costlier, costlier,
                     statistics.mean(g['record']['cost'] for g in both),
                     statistics.mean(g['ladder']['plan_cost'] for g in both)))
        print('  only segmented solves %d; only the ladder solves %d; neither %d'
              % (sum(1 for g in seg if not ok(g['ladder'])),
                 sum(1 for g in lad if not g['solved']),
                 sum(1 for g in group if not g['solved'] and not ok(g['ladder']))))
        gaps = [g['record']['lower_bound'] - g['h_c'] for g in group
                if g['record'].get('lower_bound') is not None and g['h_c'] is not None]
        if gaps:
            print('  bound against h_c (%d tasks): higher in %.1f%%, mean gain %.2f, lower in %.1f%%'
                  % (len(gaps), pct(sum(1 for x in gaps if x > 1e-6), len(gaps)),
                     statistics.mean(gaps), pct(sum(1 for x in gaps if x < -1e-6), len(gaps))))
        print('  segmented status: %s' % ', '.join('%s %d' % kv for kv in sorted(
            statuses.items(), key=lambda kv: -kv[1])))

    report('ALL', rows)
    report('CLEAN', [g for g in rows if not g['noisy']])
    report('NOISY', [g for g in rows if g['noisy']])
    if '--by-domain' in sys.argv:
        for domain in sorted({g['domain'] for g in rows}):
            report(domain, [g for g in rows if g['domain'] == domain])


if __name__ == '__main__':
    main()
