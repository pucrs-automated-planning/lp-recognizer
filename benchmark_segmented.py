#!/usr/bin/env python3
"""Run segmented operator counting over a sample of the dataset.

Usage:
    ./benchmark_segmented.py <base_path> <tag> [--stride N] [--offset K]
        [--time-limit S] [--workers W] [--only substring] [option=value ...]

Every N-th experiment of each data set is run (all of them with --stride 1).
Extra ``option=value`` pairs are passed to segmented.recognise. Records go to
segmented-output/<tag>.json.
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
from sas_task import parse_sas

TYPES = ['optimal', 'suboptimal', 'optimal-old-noisy', 'suboptimal-old-noisy']
DOMAINS = ['blocks-world', 'depots', 'driverlog', 'dwr', 'easy-ipc-grid', 'ferry',
           'logistics', 'miconic', 'rovers', 'satellite', 'sokoban', 'zeno-travel']
OBSERVABILITY = ['10', '30', '50', '70', '100']
OUT = 'segmented-output'


def tasks(base_path, stride, offset, only):
    selected = []
    position = 0
    for domain in DOMAINS:
        for kind in TYPES:
            job = '%s-%s' % (domain, kind)
            for obs in OBSERVABILITY:
                directory = os.path.join(base_path, job, obs)
                if not os.path.isdir(directory):
                    continue
                for name in sorted(os.listdir(directory)):
                    if not name.endswith('.tar.bz2'):
                        continue
                    if domain == 'depots' and 'p05_hyp-2_' in name:
                        continue
                    position += 1
                    if position % stride != offset % stride:
                        continue
                    if only and only not in job + '/' + name:
                        continue
                    selected.append((job, obs, os.path.join(directory, name)))
    return selected


def run(item):
    job, obs, archive, tag, settings = item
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
        record.update(num_operators=len(task.operators),
                      num_observations=len(observations),
                      num_unmappable=len(unmappable),
                      translate_time=time.time() - started)
        started = time.time()
        result = segmented.recognise(task, observations, workdir, **settings)
        record.update(time=time.time() - started, status=result.status,
                      cost=result.cost, lower_bound=result.lower_bound,
                      iterations=result.iterations, solves=result.solves,
                      solve_time=result.solve_time,
                      sequencing_time=result.sequencing_time,
                      expanded=result.expanded, rows=result.rows,
                      columns=result.columns, cuts=result.cuts,
                      merges=len(result.merges), source=result.source,
                      fallback_time=result.fallback_time)
        if result.plan is not None:
            extract_plan.write_plan(workdir, result.plan, result.cost)
            valid, _ = extract_plan.validate(workdir)
            record.update(val_valid=valid,
                          complies=extract_plan.is_ordered_subsequence(observations,
                                                                       result.plan),
                          plan_length=len(result.plan),
                          certified_optimal=result.cost == result.lower_bound)
    except Exception as error:                        # keep the batch going
        record.update(status='ERROR', error=repr(error))
    shutil.rmtree(workdir, ignore_errors=True)
    print('%s %s %s cost=%s lb=%s it=%s %.1fs' % (
        job, instance, record.get('status'), record.get('cost'),
        record.get('lower_bound'), record.get('iterations'), record.get('time', 0)),
        flush=True)
    return record


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('base_path')
    parser.add_argument('tag')
    parser.add_argument('--stride', type=int, default=10)
    parser.add_argument('--offset', type=int, default=0)
    parser.add_argument('--time-limit', type=float, default=30.0)
    parser.add_argument('--workers', type=int, default=1)
    parser.add_argument('--only', default=None)
    parser.add_argument('settings', nargs='*')
    arguments = parser.parse_args(argv)
    settings = {'time_limit': arguments.time_limit}
    for pair in arguments.settings:
        key, value = pair.split('=')
        settings[key] = json.loads(value)
    items = [(job, obs, archive, arguments.tag, settings)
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
        json.dump({'settings': settings, 'records': records}, out, indent=1)
    print('finished: %d records' % len(records))


if __name__ == '__main__':
    main(sys.argv[1:])
