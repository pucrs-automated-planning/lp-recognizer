#!/usr/bin/env python3
"""Summarise the output of compare_methods.py.

Usage: ./analyse_comparison.py [compare-output] [--by-domain]

Reports coverage, runtime, and plan quality of each sequencing method, plus
two hybrids computed from the records: a repair method first, with the ladder
as a fallback when it fails.
"""

import glob
import json
import os
import statistics
import sys

EXCLUDED = [('depots', 'p05_hyp-2_')]
BASE = ['ladder', 'opsearch-full', 'opsearch-focused', 'opsearch-local']
HYBRIDS = {'focused+ladder': 'opsearch-focused', 'full+ladder': 'opsearch-full'}
SUFFIXES = ['-suboptimal-old-noisy', '-optimal-old-noisy', '-suboptimal', '-optimal']


def ok(entry):
    return bool(entry and entry.get('solved') and entry.get('val_valid')
                and entry.get('complies'))


def load(directory):
    tasks, invalid = [], []
    for path in sorted(glob.glob(os.path.join(directory, '*.json'))):
        job = os.path.basename(path)[:-5]
        suffix = next(s for s in SUFFIXES if job.endswith(s))
        domain = job[:-len(suffix)]
        for record in json.load(open(path)):
            if any(domain == d and key in record['instance'] for d, key in EXCLUDED):
                continue
            methods = dict(record.get('methods') or {})
            for name, entry in methods.items():
                if entry.get('solved') and not ok(entry):
                    invalid.append((job, record['instance'], name))
            ladder = methods.get('ladder')
            for hybrid, first in HYBRIDS.items():
                head = methods.get(first)
                if head is None or ladder is None:
                    continue
                if ok(head):
                    methods[hybrid] = head
                else:
                    merged = dict(ladder)
                    merged['time'] = head['time'] + ladder['time']
                    methods[hybrid] = merged
            tasks.append(dict(domain=domain, noisy='noisy' in suffix,
                              status=record['status'], h_c=record.get('h_c'),
                              lp=record.get('lp_wall_time'), methods=methods))
    return tasks, invalid


def pct(part, whole):
    return 100.0 * part / whole if whole else float('nan')


def table(tasks, title):
    names = BASE + list(HYBRIDS)
    common = [t for t in tasks if all(ok(t['methods'].get(n)) for n in BASE)]
    print('\n%s: %d tasks, %d solved by all four base methods' %
          (title, len(tasks), len(common)))
    print('%-17s %6s %8s %8s %8s | %8s %8s %8s %8s' %
          ('method', 'cov%', 'med s', 'mean s', 'total h',
           'excess', 'atbound%', 'cert%', 'meanlen'))
    for name in names:
        entries = [t['methods'].get(name) for t in tasks]
        solved = [e for e in entries if ok(e)]
        times = [e['time'] for e in entries if e]
        solved_times = [e['time'] for e in solved]
        shared = [t['methods'][name] for t in common]
        excess = [e['excess'] for e in shared]
        print('%-17s %6.1f %8.3f %8.3f %8.2f | %8.2f %8.1f %8.1f %8.1f' % (
            name, pct(len(solved), len(tasks)),
            statistics.median(solved_times) if solved_times else float('nan'),
            statistics.mean(solved_times) if solved_times else float('nan'),
            sum(times) / 3600.0,
            statistics.mean(excess) if excess else float('nan'),
            pct(sum(1 for x in excess if x <= 1e-6), len(shared)),
            pct(sum(1 for e in solved if e.get('certified_optimal')), len(tasks)),
            statistics.mean(e['plan_length'] for e in shared) if shared else float('nan')))


def head_to_head(tasks, title):
    print('\n%s: plan cost against the ladder (tasks both solve)' % title)
    print('%-17s %7s %8s %7s %8s | %10s %10s' %
          ('method', 'both', 'cheaper', 'equal', 'costlier', 'only it', 'only ladder'))
    for name in BASE[1:] + list(HYBRIDS):
        cheaper = equal = costlier = only = only_ladder = 0
        for t in tasks:
            a, b = t['methods'].get(name), t['methods'].get('ladder')
            if ok(a) and ok(b):
                if a['plan_cost'] < b['plan_cost']:
                    cheaper += 1
                elif a['plan_cost'] > b['plan_cost']:
                    costlier += 1
                else:
                    equal += 1
            elif ok(a):
                only += 1
            elif ok(b):
                only_ladder += 1
        print('%-17s %7d %8d %7d %8d | %10d %10d' %
              (name, cheaper + equal + costlier, cheaper, equal, costlier,
               only, only_ladder))


def reasons(tasks, title):
    print('\n%s: why the repair methods stopped (unsolved tasks)' % title)
    for name in BASE[1:]:
        count = {}
        for t in tasks:
            entry = t['methods'].get(name)
            if entry and not ok(entry):
                count[entry.get('reason', '?')] = count.get(entry.get('reason', '?'), 0) + 1
        print('  %-17s %s' % (name, ', '.join('%s %d' % kv for kv in sorted(count.items()))))
    its = {n: [t['methods'][n]['iterations'] for t in tasks if ok(t['methods'].get(n))]
           for n in BASE[1:]}
    print('  iterations when solved (median / mean / share with one): ' + '; '.join(
        '%s %d / %.1f / %.0f%%' % (n, statistics.median(v), statistics.mean(v),
                                   pct(sum(1 for x in v if x == 1), len(v)))
        for n, v in its.items() if v))


def main():
    args = [a for a in sys.argv[1:] if not a.startswith('--')]
    directory = args[0] if args else 'compare-output'
    tasks, invalid = load(directory)
    print('%d tasks after exclusion; %d with an infeasible program; '
          '%d solved entries failing VAL or compliance' %
          (len(tasks), sum(1 for t in tasks if t['status'] != 'OK'), len(invalid)))
    for entry in invalid[:20]:
        print('  INVALID', entry)
    groups = [('ALL', tasks), ('CLEAN', [t for t in tasks if not t['noisy']]),
              ('NOISY', [t for t in tasks if t['noisy']])]
    for title, group in groups:
        table(group, title)
    for title, group in groups[1:]:
        head_to_head(group, title)
        reasons(group, title)
    if '--by-domain' in sys.argv:
        for domain in sorted({t['domain'] for t in tasks}):
            print('\n%-14s %s' % (domain, '  '.join('%-16s' % n for n in BASE + list(HYBRIDS))))
            for title, group in groups[1:]:
                sub = [t for t in group if t['domain'] == domain]
                print('  %-5s cov%%   %s' % (title.lower(), '  '.join(
                    '%-16.1f' % pct(sum(1 for t in sub if ok(t['methods'].get(n))), len(sub))
                    for n in BASE + list(HYBRIDS))))
                print('  %-5s cert%%  %s' % (title.lower(), '  '.join(
                    '%-16.1f' % pct(sum(1 for t in sub if ok(t['methods'].get(n))
                                        and t['methods'][n].get('certified_optimal')), len(sub))
                    for n in BASE + list(HYBRIDS))))


if __name__ == '__main__':
    main()
