#!/usr/bin/env python3
"""Where does each method stop scaling? Larger tasks than the recognition sets.

Usage: ./benchmark_scaling.py <benchmarks_dir> <tag> [--domains a,b] [--tasks N]
        [--time-limit S] [--noise F] [--observed F] [--penalty P] [--seed N]

<benchmarks_dir> holds one directory per domain with domain.pddl and
task01.pddl, task02.pddl, ... of growing size. For each task a plan is found
with greedy best-first search on FF (the executed plan), a fraction of its
actions is kept as observations and a fraction of that number of random other
operators is injected. Two methods then look for the cheapest plan when a
skipped observation costs ``penalty``: the compilation with paid skips, solved
by A* with LM-cut (baseline_compiled), and segmented.recognise_tolerant.
Records go to segmented-output/<tag>.jsonl as they finish (the run resumes
from that file) and to segmented-output/<tag>.json at the end.
"""

import argparse
import json
import os
import random
import shutil
import subprocess
import sys
import time

import baseline_compiled
import extract_plan
import segmented
from benchmark_segmented import OUT
from benchmark_tolerant import overlap, read_actions
from sas_task import parse_sas


def executed_plan(workdir, max_time):
    command = [sys.executable, os.path.join(extract_plan.FD_PATH, 'fast-downward.py'),
               '--search-time-limit', '%ds' % max_time, '--plan-file', 'executed_plan',
               'output.sas', '--search', 'eager_greedy([ff()])']
    subprocess.run(command, cwd=workdir, capture_output=True, text=True)
    path = os.path.join(workdir, 'executed_plan')
    if not os.path.exists(path):
        return None
    with open(path) as plan:
        return read_actions(plan.read())


def run(directory, domain, name, tag, arguments):
    record = {'domain': domain, 'task': name}
    workdir = os.path.join(OUT, 'work', tag, domain, name)
    shutil.rmtree(workdir, ignore_errors=True)
    os.makedirs(workdir)
    try:
        shutil.copy(os.path.join(directory, 'domain.pddl'), workdir)
        shutil.copy(os.path.join(directory, name), os.path.join(workdir, 'problem.pddl'))
        if not extract_plan.run_translator(workdir, max_time=120):
            raise RuntimeError("translator failed")
        task = parse_sas(os.path.join(workdir, 'output.sas'))
        executed = executed_plan(workdir, 60)
        if not executed or any(action not in task.by_name for action in executed):
            raise RuntimeError("no executed plan")
        rng = random.Random('%s/%s/%d' % (domain, name, arguments.seed))
        kept = sorted(rng.sample(range(len(executed)),
                                 max(1, round(arguments.observed * len(executed)))))
        observations = [(executed[index], False) for index in kept]
        others = [operator.name for operator in task.operators
                  if operator.name not in set(executed)]
        for _ in range(round(arguments.noise * len(kept)) if others else 0):
            observations.insert(rng.randrange(len(observations) + 1),
                                (rng.choice(others), True))
        names = [action for action, _ in observations]
        injected = [index for index, (_, noise) in enumerate(observations) if noise]
        record.update(num_operators=len(task.operators), num_variables=len(task.fact_names),
                      executed_length=len(executed), num_observations=len(names),
                      injected=injected)
        cost, status, elapsed = (None, 'skipped', 0.0) if arguments.skip_compiled else \
            baseline_compiled.optimal_complying_cost(
                workdir, names, max_time=int(arguments.time_limit),
                skip_penalty=arguments.penalty, search=arguments.search)
        record['compiled'] = {'cost': cost, 'status': status, 'time': elapsed}
        if arguments.skip_segmented:
            raise StopIteration
        started = time.time()
        result = segmented.recognise_tolerant(task, names, workdir,
                                              skip_penalty=arguments.penalty,
                                              time_limit=arguments.time_limit,
                                              block=arguments.block,
                                              static_merges=arguments.static_merges,
                                              landmarks=arguments.landmarks,
                                              refine_share=arguments.refine_share,
                                              refine_merges=arguments.refine_merges,
                                              refine_prevail=arguments.refine_prevail,
                                              most_merges=arguments.most_merges,
                                              prevail_support=False if arguments.no_prevail else 'both')
        entry = {'status': result.status, 'cost': result.cost,
                 'penalised_cost': result.penalised_cost,
                 'lower_bound': result.lower_bound, 'skipped': list(result.skipped),
                 'selections': result.selections, 'time': time.time() - started}
        if result.plan:
            entry['precision'], entry['recall'] = overlap(result.plan, executed)
        record['segmented'] = entry
    except StopIteration:
        pass
    except Exception as error:                        # keep the batch going
        record['error'] = repr(error)
    shutil.rmtree(workdir, ignore_errors=True)
    print(domain, name, json.dumps({key: record.get(key) for key in (
        'num_operators', 'executed_length', 'num_observations', 'compiled', 'error')}),
          'segmented', {key: record.get('segmented', {}).get(key) for key in (
              'status', 'penalised_cost', 'lower_bound', 'time')}, flush=True)
    return record


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('benchmarks')
    parser.add_argument('tag')
    parser.add_argument('--domains', default=None)
    parser.add_argument('--tasks', type=int, default=12)
    parser.add_argument('--time-limit', type=float, default=60.0)
    parser.add_argument('--noise', type=float, default=0.2)
    parser.add_argument('--observed', type=float, default=0.5)
    parser.add_argument('--penalty', type=int, default=2)
    parser.add_argument('--seed', type=int, default=0)
    parser.add_argument('--no-prevail', action='store_true',
                        help="leave the prevail-support constraints out")
    parser.add_argument('--most-merges', type=int, default=None,
                        help='keep only this many static merges, the most coupled first')
    parser.add_argument('--refine-share', default=0.0,
                        type=lambda v: v if v == 'auto' else float(v),
                        help='fraction of the time for refining the program with skippable observations')
    parser.add_argument('--refine-merges', type=int, default=0,
                        help='most sets of variables that the refinement may merge')
    parser.add_argument('--refine-prevail', action='store_true',
                        help='prevail-support constraints in the refinement run alone')
    parser.add_argument('--landmarks', action='store_true',
                        help='add the LM-cut landmarks of the task to the programs')
    parser.add_argument('--static-merges', type=lambda v: v if v == 'probe' else int(v), default=0,
                        help='merge each pair of variables coupled by a prevail '
                             'condition with at most this many joint values')
    parser.add_argument('--block', type=lambda v: v if v == 'auto' else int(v), default=1,
                        help="observations per segment at first (segmented method)")
    parser.add_argument('--skip-compiled', action='store_true')
    parser.add_argument('--skip-segmented', action='store_true')
    parser.add_argument('--search', default='astar(lmcut())',
                        help="Fast Downward search for the compiled task")
    arguments = parser.parse_args(argv)
    os.makedirs(OUT, exist_ok=True)
    partial = os.path.join(OUT, arguments.tag + '.jsonl')
    records = []
    if os.path.exists(partial):
        with open(partial) as lines:
            records = [json.loads(line) for line in lines if line.strip()]
    done = {(r['domain'], r['task']) for r in records}
    domains = (arguments.domains.split(',') if arguments.domains else
               sorted(d for d in os.listdir(arguments.benchmarks)
                      if os.path.exists(os.path.join(arguments.benchmarks, d, 'domain.pddl'))))
    with open(partial, 'a') as out:
        for domain in domains:
            directory = os.path.join(arguments.benchmarks, domain)
            names = sorted(n for n in os.listdir(directory) if n.startswith('task'))
            for name in names[:arguments.tasks]:
                if (domain, name) in done:
                    continue
                record = run(directory, domain, name, arguments.tag, arguments)
                records.append(record)
                out.write(json.dumps(record) + '\n')
                out.flush()
    with open(os.path.join(OUT, arguments.tag + '.json'), 'w') as out:
        json.dump({'settings': vars(arguments), 'records': records}, out)
    print('finished: %d records' % len(records))


if __name__ == '__main__':
    main(sys.argv[1:])
