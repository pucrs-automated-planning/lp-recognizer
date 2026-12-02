#!/usr/bin/env python3
"""Goal recognition with segmented operator counting, on a sample of the dataset.

Usage:
    ./benchmark_goal_recognition.py <base_path> <tag> [--stride N] [--time-limit S]
        [--workers W] [--only substring]

For every candidate goal of a task, two costs are computed: the cost of a
cheapest plan for the goal that contains
the observations in order (segmented.recognise), and the cost of a cheapest
plan for the goal alone (A* with LM-cut).
Records go to segmented-output/<tag>.json; analyse_goal_recognition.py scores
them against the reference sets.
"""

import argparse
import json
import os
import shutil
import sys
import time
from multiprocessing import Pool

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


def run(item):
    job, obs, archive, tag, time_limit = item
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
        for atoms in hypotheses:
            entry = {'goal': sorted(atoms)}
            write_problem(workdir, atoms)
            if not extract_plan.run_translator(workdir):
                entry['error'] = 'translator failed'
                record['hypotheses'].append(entry)
                continue
            task = parse_sas(os.path.join(workdir, 'output.sas'))
            observations, unmappable = extract_plan.load_observations(workdir, task)
            entry['unmappable'] = len(unmappable)
            with_obs = segmented.recognise(task, observations, workdir,
                                           time_limit=time_limit)
            entry['cost_obs'], entry['exact_obs'] = cost_of(with_obs)
            entry['upper_obs'] = with_obs.cost
            entry['time_obs'] = with_obs.solve_time + with_obs.sequencing_time
            # The cost of the goal alone comes from an optimal planner: with no
            # observation the program has a single long segment, its weak spot.
            planner_started = time.time()
            entry['cost'] = extract_plan.optimal_cost(workdir, max_time=int(6 * time_limit))
            entry['exact'] = entry['cost'] is not None
            entry['time_planner'] = time.time() - planner_started
            entry['iterations'] = with_obs.iterations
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
    arguments = parser.parse_args(argv)
    items = [(job, obs, archive, arguments.tag, arguments.time_limit)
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
