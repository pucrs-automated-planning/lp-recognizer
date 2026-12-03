#!/usr/bin/env python3
"""Plan recognition from noisy observations: which plan, and which observations.

Usage: ./benchmark_tolerant.py <base_path> <tag> [--stride N] [--offset K]
        [--time-limit S] [--only substring] [--only-tolerant]

Runs on the noisy sets, whose archives list the injected actions in
obs_noisy.dat and whose clean, fully observed counterparts give the plan the
agent executed. For every task four plans are computed for the true goal:

    strict     every observation in order (segmented.recognise)
    penalty2/4 observations may be skipped at a cost of 2 or 4 each
               (segmented.recognise_tolerant)
    blind      no observations at all: an optimal plan for the goal

The cost of the cheapest plan when a skipped observation costs 2 or 4 is also
computed exactly, by compiling the observations and a paid skip for each into
the task (baseline_compiled). Each record holds, per method, the status and cost, the observations skipped,
and the overlap of the plan with the executed one. Records go to
segmented-output/<tag>.jsonl as they finish (the run resumes from that file)
and to segmented-output/<tag>.json at the end.
"""

import argparse
import collections
import json
import os
import shutil
import sys
import tarfile
import time

import baseline_compiled
import extract_plan
import segmented
from benchmark_segmented import OUT, tasks
from sas_task import parse_sas


def read_actions(text):
    actions = []
    for line in text.splitlines():
        line = line.strip().lower()
        if line and not line.startswith(';'):
            actions.append(line[1:-1].strip() if line.startswith('(') else line)
    return actions


def executed_plan(base_path, job, instance):
    """The actions of the clean, fully observed counterpart of a noisy task."""
    clean_job = job.replace('-old-noisy', '').replace('-noisy', '')
    stem = instance.replace('_noisy', '').rsplit('_', 2)[0]
    path = os.path.join(base_path, clean_job, '100', stem + '_full.tar.bz2')
    if not os.path.exists(path):
        return None
    with tarfile.open(path) as archive:
        for member in archive.getmembers():
            if os.path.basename(member.name) == 'obs.dat':
                return read_actions(archive.extractfile(member).read().decode())
    return None


def overlap(plan, executed):
    """(precision, recall) of the actions of ``plan`` against ``executed``."""
    common = sum((collections.Counter(plan) & collections.Counter(executed)).values())
    return (common / len(plan) if plan else 0.0,
            common / len(executed) if executed else 0.0)


def summarise(task, workdir, result, observations, executed, elapsed):
    entry = {'status': result.status, 'cost': result.cost,
             'lower_bound': result.lower_bound, 'skipped': list(result.skipped),
             'time': elapsed, 'selections': result.selections,
             'penalised_cost': result.penalised_cost}
    if result.plan:
        kept = [name for index, name in enumerate(observations)
                if index not in set(result.skipped)]
        extract_plan.write_plan(workdir, result.plan, result.cost)
        entry['valid'] = bool(extract_plan.validate(workdir)[0])
        entry['complies'] = extract_plan.is_ordered_subsequence(kept, result.plan)
        entry['length'] = len(result.plan)
        if executed is not None:
            entry['precision'], entry['recall'] = overlap(result.plan, executed)
    return entry


def run(base_path, job, obs, archive, tag, time_limit, only_tolerant=False):
    instance = os.path.basename(archive).replace('.tar.bz2', '')
    record = {'job': job, 'observability': obs, 'instance': instance}
    workdir = os.path.join(OUT, 'work', tag, job, instance)
    shutil.rmtree(workdir, ignore_errors=True)
    os.makedirs(workdir)
    started = time.time()
    try:
        extract_plan.extract_experiment(archive, workdir)
        extract_plan.generate_problem(workdir)
        if not extract_plan.run_translator(workdir):
            raise RuntimeError("translator failed")
        task = parse_sas(os.path.join(workdir, 'output.sas'))
        observations, unmappable = extract_plan.load_observations(workdir, task)
        executed = executed_plan(base_path, job, instance)
        with open(os.path.join(workdir, 'obs_noisy.dat')) as noise_file:
            noise = collections.Counter(read_actions(noise_file.read()))
        # Positions of the injected actions among the mappable observations.
        injected = []
        for index, name in enumerate(observations):
            if noise[name] > 0:
                noise[name] -= 1
                injected.append(index)
        record.update(num_observations=len(observations), unmappable=len(unmappable),
                      injected=injected, has_executed=executed is not None,
                      executed_length=len(executed) if executed else None)
        methods = (
            ('strict', lambda: segmented.recognise(task, observations, workdir,
                                                   time_limit=time_limit)),
            ('penalty2', lambda: segmented.recognise_tolerant(
                task, observations, workdir, skip_penalty=2, time_limit=time_limit)),
            ('penalty4', lambda: segmented.recognise_tolerant(
                task, observations, workdir, skip_penalty=4, time_limit=time_limit)),
            ('blind', lambda: segmented.recognise(task, [], workdir,
                                                  time_limit=time_limit)))
        for name, method in methods:
            if only_tolerant and name in ('strict', 'blind'):
                continue
            method_started = time.time()
            result = method()
            if name == 'blind':
                result.skipped = list(range(len(observations)))
            record[name] = summarise(task, workdir, result, observations, executed,
                                     time.time() - method_started)
        # The exact optimum of the same objective: the observations compiled
        # into the task with a paid skip for each, solved by A* with LM-cut.
        for penalty in (2, 4):
            cost, status, elapsed = baseline_compiled.optimal_complying_cost(
                workdir, observations, max_time=int(time_limit), skip_penalty=penalty)
            record['compiled%d' % penalty] = {'cost': cost, 'status': status,
                                              'time': elapsed}
    except Exception as error:                        # keep the batch going
        record['error'] = repr(error)
    record['time'] = time.time() - started
    shutil.rmtree(workdir, ignore_errors=True)
    print('%s %s %s %.1fs %s' % (
        job, instance,
        ' '.join('%s=%s/%s' % (name, record[name]['status'], record[name]['cost'])
                 for name in ('strict', 'penalty2', 'penalty4', 'blind') if name in record),
        record['time'], record.get('error', '')), flush=True)
    return record


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('base_path')
    parser.add_argument('tag')
    parser.add_argument('--stride', type=int, default=10)
    parser.add_argument('--offset', type=int, default=0)
    parser.add_argument('--time-limit', type=float, default=20.0)
    parser.add_argument('--only', default=None)
    parser.add_argument('--only-tolerant', action='store_true',
                        help="skip the strict and the blind plans")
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
            instance = os.path.basename(archive).replace('.tar.bz2', '')
            if 'noisy' not in job or (job, instance) in done:
                continue
            record = run(arguments.base_path, job, obs, archive, arguments.tag,
                         arguments.time_limit, arguments.only_tolerant)
            records.append(record)
            out.write(json.dumps(record) + '\n')
            out.flush()
    with open(os.path.join(OUT, arguments.tag + '.json'), 'w') as out:
        json.dump({'settings': vars(arguments), 'records': records}, out)
    print('finished: %d records' % len(records))


if __name__ == '__main__':
    main(sys.argv[1:])
