#!/usr/bin/env python3
"""Add noise-tolerant values to the records of benchmark_goal_recognition.py.

Usage: ./benchmark_noise_tolerance.py <base_path> <source_tag> <tag>
        [--time-limit S] [--only substring]

For every candidate goal of the tasks in segmented-output/<source_tag>.json,
two kinds of values are added: h_c of Santos et al. (2021) with their noise
filter set to 20% (``h_c_f2``), and one solve of the segmented program in
which up to 10% or 20% of the observations may be skipped (``seg_skip1`` and
``seg_skip2``), or any of them at a cost of 2 or 4 each (``seg_pen2`` and
``seg_pen4``). Records go to segmented-output/<tag>.jsonl as they finish (the
run resumes from that file) and to segmented-output/<tag>.json at the end.
"""

import argparse
import glob
import json
import math
import os
import shutil
import sys
import time

import extract_plan
import segmented
from benchmark_goal_recognition import write_problem
from benchmark_segmented import OUT
from sas_task import parse_sas

BUDGETS = (('seg_skip1', 0.1, 0), ('seg_skip2', 0.2, 0),
           ('seg_pen2', 1.0, 2), ('seg_pen4', 1.0, 4))


def skip_bound(task, observations, workdir, time_limit, max_skipped, penalty=0):
    program = segmented.build_program(task, observations, max_skipped=max_skipped,
                                      skip_penalty=penalty)
    solution = segmented.solve_program(program, task, workdir, time_limit=time_limit)
    if solution.status == 'infeasible':
        return None, 'infeasible'
    if solution.bound is None:
        return None, 'unknown'
    return (math.ceil(solution.bound - 1e-6) + program.observation_cost, solution.status)


def run(record, archive, tag, time_limit):
    workdir = os.path.join(OUT, 'work', tag, record['job'], record['instance'])
    shutil.rmtree(workdir, ignore_errors=True)
    os.makedirs(workdir)
    started = time.time()
    try:
        extract_plan.extract_experiment(archive, workdir)
        options = extract_plan.parse_arguments(['-e', 'x', '-t', '60', '--no-mip',
                                                '-F', '2'])
        for entry in record['hypotheses']:
            write_problem(workdir, entry['goal'])
            lp = extract_plan.run_lp(workdir, options)
            entry.setdefault('h_c_f2', lp['h_c'])
            if not os.path.exists(os.path.join(workdir, 'output.sas')):
                continue
            task = parse_sas(os.path.join(workdir, 'output.sas'))
            observations, _ = extract_plan.load_observations(workdir, task)
            for key, fraction, penalty in BUDGETS:
                if key in entry:
                    continue
                budget = math.ceil(fraction * len(observations))
                solve_started = time.time()
                try:
                    entry[key], entry[key + '_status'] = skip_bound(
                        task, observations, workdir, time_limit, budget, penalty)
                except segmented.Unsupported:
                    entry[key], entry[key + '_status'] = None, 'unsupported'
                entry['time_' + key] = time.time() - solve_started
    except Exception as error:                        # keep the batch going
        record['error_noise'] = repr(error)
    shutil.rmtree(workdir, ignore_errors=True)
    print('%s %s %.1fs %s' % (record['job'], record['instance'], time.time() - started,
                              record.get('error_noise', '')), flush=True)
    return record


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('base_path')
    parser.add_argument('source_tag')
    parser.add_argument('tag')
    parser.add_argument('--time-limit', type=float, default=10.0)
    parser.add_argument('--only', default=None)
    arguments = parser.parse_args(argv)
    with open(os.path.join(OUT, arguments.source_tag + '.json')) as source:
        pending = [r for r in json.load(source)['records'] if 'error' not in r]
    if arguments.only:
        pending = [r for r in pending if arguments.only in r['job']]
    partial = os.path.join(OUT, arguments.tag + '.jsonl')
    records = []
    if os.path.exists(partial):
        with open(partial) as lines:
            records = [json.loads(line) for line in lines if line.strip()]
    done = {(r['job'], r['instance']) for r in records}
    with open(partial, 'a') as lines:
        for record in pending:
            if (record['job'], record['instance']) in done:
                continue
            archive = glob.glob(os.path.join(arguments.base_path, record['job'], '*',
                                             record['instance'] + '.tar.bz2'))[0]
            record = run(record, archive, arguments.tag, arguments.time_limit)
            records.append(record)
            lines.write(json.dumps(record) + '\n')
            lines.flush()
    with open(os.path.join(OUT, arguments.tag + '.json'), 'w') as out:
        json.dump({'records': records}, out, indent=1)
    print('finished: %d records' % len(records))


if __name__ == '__main__':
    main(sys.argv[1:])
