#!/usr/bin/env python3
"""Goal recognition with segmented operator counting, on a sample of the dataset.

Usage:
    ./benchmark_goal_recognition.py <base_path> <tag> [--stride N] [--time-limit S]
        [--workers W] [--only substring] [--offset K] [--no-exact]

For every candidate goal of a task, three pairs of values are computed, each
with and without the observations: the operator-counting values h_c and h of
Santos et al. (2021), the value of one solve of the segmented program, and the
exact costs (the compiled task with A* and LM-cut, then the segmented method
when that runs out of time; A* with LM-cut for the goal alone).
Records go to segmented-output/<tag>.json; analyse_goal_recognition.py scores
them against the reference sets.
"""

import argparse
import json
import math
import os
import shutil
import sys
import time
from multiprocessing import Pool

import baseline_compiled
import extract_plan
import segmented
from benchmark_segmented import OUT, tasks
from sas_task import parse_sas


def atoms_of(line):
    return [atom.strip().lower() for atom in line.strip().split(',') if atom.strip()]


def write_problem(workdir, atoms):
    lines = []
    with open(os.path.join(workdir, 'template.pddl')) as template:
        for line in template:
            line = line.rstrip('\n')
            lines.extend(atoms if '<HYPOTHESIS>' in line else [line])
    with open(os.path.join(workdir, 'problem.pddl'), 'w') as problem:
        problem.write('\n'.join(lines) + '\n')


def cost_of(result):
    """(value, exact): the cost when proven optimal, else the best lower bound."""
    if result.status == 'infeasible':
        return None, True
    if result.status == 'solved':
        return result.cost, True
    return result.lower_bound, False


def first_bound(task, observations, workdir, time_limit):
    """(bound, status) of one solve of the segmented program, without refinement."""
    program = segmented.build_program(task, observations)
    solution = segmented.solve_program(program, task, workdir, time_limit=time_limit)
    if solution.status == 'infeasible':
        return None, 'infeasible'
    if solution.bound is None:
        return None, 'unknown'
    return (math.ceil(solution.bound - 1e-6) + program.observation_cost, solution.status)


def run(item):
    job, obs, archive, tag, time_limit, exact = item
    instance = os.path.basename(archive).replace('.tar.bz2', '')
    record = {'job': job, 'observability': obs, 'instance': instance, 'hypotheses': []}
    workdir = os.path.join(OUT, 'work', tag, job, instance)
    shutil.rmtree(workdir, ignore_errors=True)
    os.makedirs(workdir)
    started = time.time()
    try:
        extract_plan.extract_experiment(archive, workdir)
        with open(os.path.join(workdir, 'hyps.dat')) as hyps:
            hypotheses = [atoms_of(line) for line in hyps if line.strip()]
        with open(os.path.join(workdir, 'real_hyp.dat')) as real:
            record['real'] = sorted(atoms_of(real.read()))
        reference = archive.replace('.tar.bz2', '.solution')
        if os.path.exists(reference):
            with open(reference) as solution:
                record['reference'] = [sorted(atoms_of(line.replace(') (', '), (')))
                                       for line in solution if line.strip()]
        options = extract_plan.parse_arguments(['-e', 'x', '-t', '60', '--no-mip'])
        for atoms in hypotheses:
            entry = {'goal': sorted(atoms)}
            write_problem(workdir, atoms)
            # The recogniser of Santos et al. (2021): operator-counting values
            # without (h) and with (h_c) the observation counts.
            lp_started = time.time()
            lp = extract_plan.run_lp(workdir, options)
            entry.update(h=lp['h'], h_c=lp['h_c'], time_lp=time.time() - lp_started)
            if not os.path.exists(os.path.join(workdir, 'output.sas')):
                entry['error'] = 'translator failed'
                record['hypotheses'].append(entry)
                continue
            task = parse_sas(os.path.join(workdir, 'output.sas'))
            observations, unmappable = extract_plan.load_observations(workdir, task)
            entry['unmappable'] = len(unmappable)
            # One solve of the segmented program, with and without observations.
            for key, sequence in (('seg_obs', observations), ('seg', [])):
                solve_started = time.time()
                entry[key], entry[key + '_status'] = first_bound(task, sequence, workdir,
                                                                 time_limit)
                entry['time_' + key] = time.time() - solve_started
            if not exact:
                record['hypotheses'].append(entry)
                continue
            # Exact costs: the compiled task first, the segmented method second.
            exact_started = time.time()
            cost, status, _ = baseline_compiled.optimal_complying_cost(
                workdir, observations, max_time=int(time_limit))
            entry['exact_obs'] = status in ('solved', 'infeasible')
            entry['cost_obs'] = cost
            if not entry['exact_obs']:
                with_obs = segmented.recognise(task, observations, workdir,
                                               time_limit=time_limit)
                entry['cost_obs'], entry['exact_obs'] = cost_of(with_obs)
            entry['time_obs'] = time.time() - exact_started
            planner_started = time.time()
            entry['cost'] = extract_plan.optimal_cost(workdir, max_time=int(6 * time_limit))
            entry['exact'] = entry['cost'] is not None
            entry['time_planner'] = time.time() - planner_started
            record['hypotheses'].append(entry)
    except Exception as error:                        # keep the batch going
        record['error'] = repr(error)
    record['time'] = time.time() - started
    shutil.rmtree(workdir, ignore_errors=True)
    print('%s %s %d hypotheses %.1fs %s' % (job, instance, len(record['hypotheses']),
                                           record['time'], record.get('error', '')),
          flush=True)
    return record


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('base_path')
    parser.add_argument('tag')
    parser.add_argument('--stride', type=int, default=20)
    parser.add_argument('--offset', type=int, default=0)
    parser.add_argument('--time-limit', type=float, default=10.0)
    parser.add_argument('--workers', type=int, default=1)
    parser.add_argument('--only', default=None)
    parser.add_argument('--no-exact', action='store_true',
                        help="skip the exact costs, the slowest values")
    arguments = parser.parse_args(argv)
    items = [(job, obs, archive, arguments.tag, arguments.time_limit,
              not arguments.no_exact)
             for job, obs, archive in tasks(arguments.base_path, arguments.stride,
                                            arguments.offset, arguments.only)]
    os.makedirs(OUT, exist_ok=True)
    # Records are appended as they finish, so a stopped run resumes where it was.
    partial = os.path.join(OUT, arguments.tag + '.jsonl')
    records = []
    if os.path.exists(partial):
        with open(partial) as lines:
            records = [json.loads(line) for line in lines if line.strip()]
    done = {(record['job'], record['instance']) for record in records}
    items = [item for item in items
             if (item[0], os.path.basename(item[2]).replace('.tar.bz2', '')) not in done]
    with open(partial, 'a') as lines:
        if arguments.workers > 1:
            with Pool(arguments.workers) as workers:
                results = workers.imap(run, items, chunksize=1)
                for record in results:
                    records.append(record)
                    lines.write(json.dumps(record) + '\n')
                    lines.flush()
        else:
            for item in items:
                record = run(item)
                records.append(record)
                lines.write(json.dumps(record) + '\n')
                lines.flush()
    with open(os.path.join(OUT, arguments.tag + '.json'), 'w') as out:
        json.dump({'records': records}, out, indent=1)
    print('finished: %d records' % len(records))


if __name__ == '__main__':
    main(sys.argv[1:])
