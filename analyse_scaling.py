#!/usr/bin/env python3
"""Summarise the records of benchmark_scaling.py.

Usage: ./analyse_scaling.py segmented-output/<tag>.json
"""

import collections
import json
import statistics
import sys


def main():
    records = [r for r in json.load(open(sys.argv[1]))['records'] if 'error' not in r]
    table = collections.defaultdict(collections.Counter)
    totals = collections.Counter()
    for record in records:
        compiled, ours = record['compiled'], record['segmented']
        row = table[record['domain']]
        proven_c, proven_s = compiled['status'] == 'solved', ours['status'] == 'solved'
        row['tasks'] += 1
        row['compiled'] += proven_c
        row['segmented'] += proven_s
        row['plan'] += ours['penalised_cost'] is not None
        totals['both' if proven_c and proven_s else 'compiled only' if proven_c
               else 'segmented only' if proven_s else 'neither'] += 1
        if proven_c and proven_s and compiled['cost'] != ours['penalised_cost']:
            totals['DIFFERENT OPTIMA'] += 1
        if proven_c and ours['penalised_cost'] is not None:
            if ours['penalised_cost'] < compiled['cost']:
                totals['PLAN BELOW OPTIMUM'] += 1
            if ours['lower_bound'] is not None and ours['lower_bound'] > compiled['cost']:
                totals['BOUND ABOVE OPTIMUM'] += 1
        if not proven_c and ours['penalised_cost'] is not None:
            totals['plan where compiled has none'] += 1
    print('%-12s %5s %9s %10s %5s' % ('domain', 'tasks', 'compiled', 'segmented', 'plan'))
    for domain, row in sorted(table.items()):
        print('%-12s %5d %9d %10d %5d' % (domain, row['tasks'], row['compiled'],
                                          row['segmented'], row['plan']))
    print('%-12s %5d %9d %10d %5d' % ('ALL', *(sum(row[key] for row in table.values())
                                               for key in ('tasks', 'compiled',
                                                           'segmented', 'plan'))))
    print(dict(totals))
    scores = [2 * e['precision'] * e['recall'] / (e['precision'] + e['recall'])
              for e in (r['segmented'] for r in records) if e.get('precision')]
    if scores:
        print('executed plan F1 %.3f over %d plans' % (statistics.mean(scores), len(scores)))
    hit = wrong = missed = 0
    for record in records:
        if record['segmented']['penalised_cost'] is None:
            continue
        injected, skipped = set(record['injected']), set(record['segmented']['skipped'])
        hit, wrong, missed = (hit + len(injected & skipped), wrong + len(skipped - injected),
                              missed + len(injected - skipped))
    if hit + wrong and hit + missed:
        print('skips: precision %.2f recall %.2f' % (hit / (hit + wrong),
                                                     hit / (hit + missed)))
    print('longest run: %.0f s' % max(r['segmented']['time'] for r in records))


if __name__ == '__main__':
    main()
