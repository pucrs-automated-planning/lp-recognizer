#!/usr/bin/env python3
"""Summarise the records of benchmark_tolerant.py.

Usage: ./analyse_tolerant.py segmented-output/<tag>.json

Per method: how often a valid plan is returned, how well the skipped
observations match the injected ones (over all observations of all tasks), and
how much of the executed plan is recovered (F1 of the actions, with 0 for a
task without a plan).
"""

import json
import statistics
import sys

METHODS = ('strict', 'penalty2', 'penalty4', 'blind')


def f1(precision, recall):
    return 2 * precision * recall / (precision + recall) if precision + recall else 0.0


def report(title, records):
    if not records:
        return
    print('%s: %d tasks, %.1f observations, %.1f injected' % (
        title, len(records), statistics.mean(r['num_observations'] for r in records),
        statistics.mean(len(r['injected']) for r in records)))
    for method in METHODS:
        entries = [(r, r[method]) for r in records if method in r]
        if not entries:
            continue
        plans = [e for _, e in entries if e.get('valid') and e.get('complies')]
        hit = wrong = missed = 0
        for record, entry in entries:
            if 'valid' not in entry:
                continue
            injected, skipped = set(record['injected']), set(entry['skipped'])
            hit += len(injected & skipped)
            wrong += len(skipped - injected)
            missed += len(injected - skipped)
        scores = [f1(e.get('precision', 0.0), e.get('recall', 0.0))
                  for r, e in entries if r['has_executed']]
        with_plan = [f1(e['precision'], e['recall']) for r, e in entries
                     if r['has_executed'] and 'precision' in e]
        print('  %-9s plan %5.1f%%  proven %5.1f%%  skips: precision %s recall %s  '
              'executed plan F1 %.3f (%.3f where a plan exists)  median %.1f s' % (
                  method, 100.0 * len(plans) / len(entries),
                  100.0 * sum(e['status'] == 'solved' for _, e in entries) / len(entries),
                  '%.2f' % (hit / (hit + wrong)) if hit + wrong else '  - ',
                  '%.2f' % (hit / (hit + missed)) if hit + missed else '  - ',
                  statistics.mean(scores) if scores else 0.0,
                  statistics.mean(with_plan) if with_plan else 0.0,
                  statistics.median(e['time'] for _, e in entries)))


def main():
    records = [r for r in json.load(open(sys.argv[1]))['records'] if 'error' not in r]
    report('ALL', records)
    for kind in ('optimal-old-noisy', 'suboptimal-old-noisy'):
        report(kind, [r for r in records if r['job'].endswith('-' + kind)])
    for obs in ('10', '30', '50', '70', '100'):
        report('observed %s%%' % obs, [r for r in records if r['observability'] == obs])
    for domain in sorted({r['job'].split('-optimal')[0].split('-suboptimal')[0]
                          for r in records}):
        report(domain, [r for r in records if r['job'].startswith(domain + '-')])


if __name__ == '__main__':
    main()
