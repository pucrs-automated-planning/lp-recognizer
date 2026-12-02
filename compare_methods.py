#!/usr/bin/env python3
"""Compare the relaxation ladder with the OpSearch-style repair loop.

For every experiment of a domain the integer program is solved once, and each
method then starts from the same count vector:

    ladder            plan_sequencer.sequence_with_fallback (the baseline)
    opsearch-full     constraints from every expanded node, master solved to
                      optimality (the faithful adaptation of OpSearch)
    opsearch-focused  constraints from the most promising nodes only, master
                      solved to a relative gap
    opsearch-local    counts of blocked operators raised directly, no master

Usage:
    ./compare_methods.py <base_path> <domain_name> [--methods a,b] [--limit N]
"""

import argparse
import json
import os
import shutil
import sys
import time

import extract_plan
from master_problem import MasterProblem
from opsearch import REPAIR_STRATEGIES, repair_and_sequence
from plan_sequencer import sequence_with_fallback, support_counts
from sas_task import parse_sas

OBSERVABILITY = ['10', '30', '50', '70', '100']
METHODS = {'opsearch-' + name: settings
           for name, settings in REPAIR_STRATEGIES.items()}
DEFAULT_METHODS = ['ladder', 'opsearch-full', 'opsearch-focused', 'opsearch-local']


def check(workdir, task, observations, plan, h_c):
    cost = sum(task.by_name[action].cost for action in plan)
    extract_plan.write_plan(workdir, plan, cost)
    valid, _ = extract_plan.validate(workdir)
    return {'plan_cost': cost, 'plan_length': len(plan), 'val_valid': valid,
            'complies': extract_plan.is_ordered_subsequence(observations, plan),
            'excess': None if h_c is None else cost - h_c}


def run_instance(archive, workdir, methods, options):
    extract_plan.extract_experiment(archive, workdir)
    extract_plan.generate_problem(workdir)
    lp = extract_plan.run_lp(workdir, options)
    record = {'instance': os.path.basename(archive).replace('.tar.bz2', ''),
              'h_c': lp['h_c'], 'lp_wall_time': lp['wall_time'], 'methods': {}}
    if not lp['counts']:
        record['status'] = 'LP_FAILED'
        return record
    record['status'] = 'OK'
    task = parse_sas(os.path.join(workdir, 'output.sas'))
    observations, unmappable = extract_plan.load_observations(workdir, task)
    record.update(num_observations=len(observations),
                  num_unmappable_observations=len(unmappable),
                  num_operators=len(task.operators),
                  lp_count_total=sum(lp['counts'].values()))

    if 'ladder' in methods:
        started = time.time()
        result = sequence_with_fallback(task, lp['counts'], observations,
                                        max_expansions=options.ladder_expansions)
        entry = {'time': time.time() - started, 'expanded': result.expanded,
                 'solved': result.plan is not None}
        if result.plan is not None:
            entry.update(rung=result.rung,
                         **check(workdir, task, observations, result.plan, lp['h_c']))
            entry['certified_optimal'] = entry['plan_cost'] == lp['h_c']
        record['methods']['ladder'] = entry

    counts = support_counts(task, lp['counts'])
    for name in methods:
        if name == 'ladder':
            continue
        settings = METHODS[name]
        master = None
        if settings['repair'] == 'ip':
            master = MasterProblem(workdir, len(task.operators))
        started = time.time()
        result = repair_and_sequence(
            task, counts, observations, master=master, lower_bound=lp['h_c'],
            max_expansions=options.max_expansions,
            time_limit=options.time_limit, **settings)
        entry = {'time': time.time() - started, 'expanded': result.expanded,
                 'solved': result.plan is not None, 'reason': result.reason,
                 'iterations': result.iterations,
                 'master_solves': result.master_solves,
                 'master_time': result.master_time,
                 'sequencing_time': result.sequencing_time,
                 'counts_total': result.counts_total,
                 'lower_bound': result.lower_bound,
                 'constraint_sizes': result.constraint_sizes[:50]}
        if result.plan is not None:
            entry.update(check(workdir, task, observations, result.plan, lp['h_c']))
            entry['certified_optimal'] = entry['plan_cost'] == result.lower_bound
        record['methods'][name] = entry
    return record


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('base_path')
    parser.add_argument('domain_name')
    parser.add_argument('--methods', default=','.join(DEFAULT_METHODS))
    parser.add_argument('--limit', type=int, default=None,
                        help="instances per observability level")
    parser.add_argument('--max-expansions', type=int, default=20000,
                        help="node limit per sequencing attempt of the repair loop")
    parser.add_argument('--ladder-expansions', type=int, default=200000)
    parser.add_argument('--time-limit', type=float, default=60.0,
                        help="seconds per instance for each repair method")
    parser.add_argument('--out', default='compare-output')
    arguments = parser.parse_args(argv)
    options = extract_plan.parse_arguments(['-e', 'unused', '-t', '300'])
    options.write_lp = True
    options.max_expansions = arguments.max_expansions
    options.ladder_expansions = arguments.ladder_expansions
    options.time_limit = arguments.time_limit
    methods = arguments.methods.split(',')

    os.makedirs(arguments.out, exist_ok=True)
    records = []
    for obs in OBSERVABILITY:
        directory = os.path.join(arguments.base_path, arguments.domain_name, obs)
        if not os.path.isdir(directory):
            continue
        files = sorted(f for f in os.listdir(directory) if f.endswith('.tar.bz2'))
        for filename in files[:arguments.limit]:
            workdir = os.path.join(arguments.out, 'work', arguments.domain_name,
                                   obs, filename.replace('.tar.bz2', ''))
            try:
                record = run_instance(os.path.join(directory, filename),
                                      workdir, methods, options)
            except Exception as error:                    # keep the batch going
                record = {'instance': filename, 'status': 'ERROR',
                          'error': repr(error), 'methods': {}}
            shutil.rmtree(workdir, ignore_errors=True)
            record.update(domain=arguments.domain_name, observability=obs)
            records.append(record)
            print(record['instance'], record['status'],
                  {m: (e['solved'], round(e['time'], 2), e.get('plan_cost'),
                       e.get('rung', e.get('iterations')))
                   for m, e in record['methods'].items()}, flush=True)
    with open(os.path.join(arguments.out, arguments.domain_name + '.json'), 'w') as out:
        json.dump(records, out, indent=1)


if __name__ == '__main__':
    main(sys.argv[1:])
