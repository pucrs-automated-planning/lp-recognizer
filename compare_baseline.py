#!/usr/bin/env python3
"""Check the segmented method against the compiled optimal-planning baseline.

Usage: ./compare_baseline.py segmented-output/<segmented>.json segmented-output/<baseline>.json

The baseline (baseline_compiled.py) gives the exact cost of the cheapest
complying plan, so every bound, optimality claim, and infeasibility verdict of the
segmented method can be checked against it.
"""

import json
import statistics
import sys


def main():
    segmented = {(r['job'], r['instance']): r
                 for r in json.load(open(sys.argv[1]))['records']}
    baseline = json.load(open(sys.argv[2]))['records']
    pairs = [(segmented[(b['job'], b['instance'])], b) for b in baseline
             if (b['job'], b['instance']) in segmented]
    problems = []
    for s, b in pairs:
        key = (s['job'], s['instance'])
        exact = b.get('cost')
        if exact is not None:
            if s.get('lower_bound') is not None and s['lower_bound'] > exact + 1e-6:
                problems.append(('BOUND ABOVE OPTIMUM', key, s['lower_bound'], exact))
            if s.get('cost') is not None and s['cost'] < exact:
                problems.append(('PLAN BELOW OPTIMUM', key, s['cost'], exact))
            if s['status'] == 'solved' and s['cost'] != exact:
                problems.append(('CLAIMED OPTIMAL BUT NOT OPTIMAL', key, s['cost'], exact))
            if s['status'] == 'infeasible':
                problems.append(('INFEASIBLE BUT A PLAN EXISTS', key, exact))
        if b['status'] == 'infeasible' and s.get('cost') is not None:
            problems.append(('PLAN BUT BASELINE INFEASIBLE', key, s['cost']))
    print('%d tasks in both; %d consistency problems' % (len(pairs), len(problems)))
    for problem in problems[:30]:
        print('  ', problem)

    def report(title, group):
        if not group:
            return
        n = len(group)
        decided_s = [s for s, _ in group if s['status'] in ('solved', 'infeasible')]
        decided_b = [b for _, b in group if b['status'] in ('solved', 'infeasible')]
        print('\n%s: %d tasks' % (title, n))
        print('  decided (optimal plan or proof that none exists): '
              'segmented %.1f%%, baseline %.1f%%'
              % (100.0 * len(decided_s) / n, 100.0 * len(decided_b) / n))
        for name, records in (('segmented', decided_s), ('baseline', decided_b)):
            times = [r['time'] for r in records]
            if times:
                print('  %-9s time when decided: median %.2f s, mean %.2f s, max %.1f s'
                      % (name, statistics.median(times), statistics.mean(times), max(times)))
        only_s = sum(1 for s, b in group if s['status'] in ('solved', 'infeasible')
                     and b['status'] not in ('solved', 'infeasible'))
        only_b = sum(1 for s, b in group if b['status'] in ('solved', 'infeasible')
                     and s['status'] not in ('solved', 'infeasible'))
        print('  only segmented decides %d; only the baseline decides %d' % (only_s, only_b))
        ratios = [s['cost'] / b['cost'] for s, b in group
                  if s['status'] == 'incumbent' and b.get('cost')]
        if ratios:
            print('  plans not proven optimal against the optimum (%d): optimal in %d, '
                  'median ratio %.2f, max %.2f'
                  % (len(ratios), sum(1 for x in ratios if x <= 1 + 1e-9),
                     statistics.median(ratios), max(ratios)))
        statuses = {}
        for _, b in group:
            statuses[b['status']] = statuses.get(b['status'], 0) + 1
        print('  baseline status: ' + ', '.join('%s %d' % kv for kv in sorted(statuses.items())))

    report('ALL', pairs)
    report('CLEAN', [p for p in pairs if 'noisy' not in p[0]['job']])
    report('NOISY', [p for p in pairs if 'noisy' in p[0]['job']])
    if '--by-domain' in sys.argv:
        for domain in sorted({s['job'].split('-optimal')[0].split('-suboptimal')[0]
                              for s, _ in pairs}):
            report(domain, [p for p in pairs if p[0]['job'].startswith(domain + '-')])


if __name__ == '__main__':
    main()
