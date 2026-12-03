#!/usr/bin/env python3
"""Baseline: compile the observations into the task and plan optimally.

Usage: ./baseline_compiled.py <base_path> <tag> [--stride N] [--offset K]
        [--time-limit S] [--only substring] [--search SEARCH]

The compilation adds one variable that counts the explained observations and,
for the i-th observation, a copy of its operator that moves the counter from
i-1 to i. The goal also requires the counter to reach the number of
observations. A plan of the compiled task is a plan of the original one that
contains the observations in order, and conversely, so the optimal cost of the
compiled task is the cost of the cheapest complying plan. This is the
compilation of Ramirez and Geffner (2009) for ordered observations, applied to
the SAS+ file; Fast Downward then solves it with A* and LM-cut.

Records go to segmented-output/<tag>.jsonl as they finish (the run resumes
from that file) and to segmented-output/<tag>.json at the end.
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import time

import extract_plan
from benchmark_segmented import OUT, tasks
from sas_task import parse_sas


def compile_observations(sas_in, sas_out, observations, skip_penalty=0):
    """Write the task of ``sas_in`` with ``observations`` compiled in.

    With ``skip_penalty`` above zero, each observation also gets an operator
    that advances the counter without explaining it, at that cost.
    """
    with open(sas_in) as source:
        lines = source.read().split('\n')
    position = lines.index('end_metric') + 1
    unit_costs = lines[position - 2] == '0'
    if skip_penalty:
        lines[position - 2] = '1'
    num_variables = int(lines[position])
    counter = num_variables
    lines[position] = str(num_variables + 1)
    variable = ['begin_variable', 'var%d' % counter, '-1', str(len(observations) + 1)]
    variable += ['Atom explained(n%d)' % i for i in range(len(observations) + 1)]
    variable.append('end_variable')
    # The variables end where the count of mutex groups begins.
    last = max(i for i, line in enumerate(lines[:lines.index('begin_state')])
               if line == 'end_variable')
    lines[last + 1:last + 1] = variable

    state = lines.index('end_state')
    lines.insert(state, '0')
    goal = lines.index('begin_goal')
    lines[goal + 1] = str(int(lines[goal + 1]) + 1)
    lines.insert(lines.index('end_goal'), '%d %d' % (counter, len(observations)))

    first = lines.index('end_goal') + 1
    blocks = {}
    index = first + 1
    while lines[index] == 'begin_operator':
        end = lines.index('end_operator', index)
        if skip_penalty and unit_costs:
            lines[end - 1] = '1'
        blocks.setdefault(lines[index + 1].strip(), lines[index:end + 1])
        index = end + 1
    copies = []
    for number, name in enumerate(observations):
        block = list(blocks[name])
        block[1] = 'explain%d %s' % (number + 1, block[1].strip())
        num_prevail = int(block[2])
        effects = 3 + num_prevail
        block[effects] = str(int(block[effects]) + 1)
        block.insert(effects + 1, '0 %d %d %d' % (counter, number, number + 1))
        copies += block
        if skip_penalty:
            copies += ['begin_operator', 'skip%d' % (number + 1), '0', '1',
                       '0 %d %d %d' % (counter, number, number + 1),
                       str(skip_penalty), 'end_operator']
    lines[first] = str(int(lines[first]) + len(observations)
                       * (2 if skip_penalty else 1))
    lines[index:index] = copies
    with open(sas_out, 'w') as out:
        out.write('\n'.join(lines))


def optimal_complying_cost(workdir, observations, max_time=30, search='astar(lmcut())',
                           skip_penalty=0):
    """(cost or None, status, seconds) for the cheapest complying plan."""
    compile_observations(os.path.join(workdir, 'output.sas'),
                         os.path.join(workdir, 'compiled.sas'), observations,
                         skip_penalty)
    command = [sys.executable, os.path.join(extract_plan.FD_PATH, 'fast-downward.py'),
               '--search-time-limit', '%ds' % max_time, '--plan-file', 'compiled_plan',
               'compiled.sas', '--search', search]
    started = time.time()
    completed = subprocess.run(command, cwd=workdir, capture_output=True, text=True)
    elapsed = time.time() - started
    text = completed.stdout
    for line in text.splitlines():
        if 'Plan cost:' in line:
            return int(line.split('Plan cost:')[1].split()[0]), 'solved', elapsed
    if 'Completely explored state space' in text or 'unsolvable' in text.lower():
        return None, 'infeasible', elapsed
    if 'Time limit' in text or completed.returncode in (21, 23):
        return None, 'time-limit', elapsed
    if completed.returncode in (20, 22):
        return None, 'memory-limit', elapsed
    return None, 'error-%d' % completed.returncode, elapsed


def run(job, obs, archive, tag, time_limit, search):
    instance = os.path.basename(archive).replace('.tar.bz2', '')
    record = {'job': job, 'observability': obs, 'instance': instance}
    workdir = os.path.join(OUT, 'work', tag, job, instance)
    shutil.rmtree(workdir, ignore_errors=True)
    os.makedirs(workdir)
    try:
        extract_plan.extract_experiment(archive, workdir)
        extract_plan.generate_problem(workdir)
        if not extract_plan.run_translator(workdir):
            raise RuntimeError("translator failed")
        task = parse_sas(os.path.join(workdir, 'output.sas'))
        observations, _ = extract_plan.load_observations(workdir, task)
        cost, status, elapsed = optimal_complying_cost(workdir, observations,
                                                       time_limit, search)
        record.update(cost=cost, status=status, time=elapsed,
                      num_observations=len(observations))
    except Exception as error:                        # keep the batch going
        record.update(status='ERROR', error=repr(error))
    shutil.rmtree(workdir, ignore_errors=True)
    print('%s %s %s cost=%s %.1fs' % (job, instance, record.get('status'),
                                      record.get('cost'), record.get('time', 0)),
          flush=True)
    return record


def main(argv):
    parser = argparse.ArgumentParser()
    parser.add_argument('base_path')
    parser.add_argument('tag')
    parser.add_argument('--stride', type=int, default=10)
    parser.add_argument('--offset', type=int, default=0)
    parser.add_argument('--time-limit', type=int, default=30)
    parser.add_argument('--only', default=None)
    parser.add_argument('--search', default='astar(lmcut())')
    arguments = parser.parse_args(argv)
    os.makedirs(OUT, exist_ok=True)
    partial = os.path.join(OUT, arguments.tag + '.jsonl')
    records = []
    if os.path.exists(partial):
        with open(partial) as lines:
            records = [json.loads(line) for line in lines if line.strip()]
    done = {(r['job'], r['instance']) for r in records}
    with open(partial, 'a') as out:
        for job, obs, archive in tasks(arguments.base_path, arguments.stride,
                                       arguments.offset, arguments.only):
            if (job, os.path.basename(archive).replace('.tar.bz2', '')) in done:
                continue
            record = run(job, obs, archive, arguments.tag, arguments.time_limit,
                         arguments.search)
            records.append(record)
            out.write(json.dumps(record) + '\n')
            out.flush()
    with open(os.path.join(OUT, arguments.tag + '.json'), 'w') as out:
        json.dump({'settings': vars(arguments), 'records': records}, out)
    print('finished: %d records' % len(records))


if __name__ == '__main__':
    main(sys.argv[1:])
