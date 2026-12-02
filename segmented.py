#!/usr/bin/env python3
"""Segmented operator counting for plan recognition.

The observation-constrained program of the goal recogniser has one count per
operator for the whole plan, so it cannot see the *order* of the observations.
Here the plan is cut at the observations. With observations o_1 .. o_k there
are k + 1 segments, and segment j holds the operators applied after o_j and
before o_{j+1}. The program has

    Y[j][o]     how often operator o is applied in segment j
    E[j][v][d]  whether variable v has value d at the end of segment j

and, for every segment, the net-change (state equation) constraints between
the state at its beginning and the state at its end. The state at the
beginning of segment j + 1 is the state at the end of segment j with the
effects of o_{j+1} applied, and o_{j+1} must be applicable at the end of
segment j. The goal must hold at the end of the last segment.

Every plan that contains the observations in order is a solution, so the
optimal value is a lower bound on the cost of such a plan. Unlike the single
count vector, a solution says *where* each operator goes and which state each
observation is applied in, so each segment can be sequenced on its own, towards
a known complete state.
"""

import heapq
import math
import itertools
import os
import re
import subprocess
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field

from master_problem import find_cplex


class Unsupported(Exception):
    """The task uses a feature the segmented program does not model."""


def effect_lists(task):
    """Classify how each operator changes each atom (Pommerening et al. 2014).

    Returns four maps from (var, value) to operator indices: always produces,
    sometimes produces, always consumes, sometimes consumes.
    """
    always_p, sometimes_p, always_c, sometimes_c = {}, {}, {}, {}
    domain = [len(names) for names in task.fact_names]
    for operator in task.operators:
        prevail = dict(operator.prevail)
        for conditions, var, pre, post in operator.effects:
            if conditions:
                raise Unsupported("conditional effects")
            if pre == -1:
                pre = prevail.get(var, -1)
            if pre == post:
                continue
            if pre != -1:
                always_p.setdefault((var, post), []).append(operator.index)
                always_c.setdefault((var, pre), []).append(operator.index)
            else:
                sometimes_p.setdefault((var, post), []).append(operator.index)
                for value in range(domain[var]):
                    if value != post:
                        sometimes_c.setdefault((var, value), []).append(operator.index)
    return always_p, sometimes_p, always_c, sometimes_c


def preconditions(operator):
    result = list(operator.prevail)
    result += [(var, pre) for _, var, pre, _ in operator.effects if pre != -1]
    return result


class Expression:
    """A linear expression: {variable name: coefficient} plus a constant."""

    __slots__ = ('terms', 'constant')

    def __init__(self, terms=None, constant=0):
        self.terms = dict(terms or {})
        self.constant = constant

    def add(self, other, factor=1):
        for name, coefficient in other.terms.items():
            value = self.terms.get(name, 0) + factor * coefficient
            if value:
                self.terms[name] = value
            else:
                self.terms.pop(name, None)
        self.constant += factor * other.constant
        return self


def format_row(name, expression, sense, rhs):
    """One constraint in CPLEX LP format, variables left, constant right."""
    pieces = []
    for variable, coefficient in expression.terms.items():
        sign = '+' if coefficient > 0 else '-'
        magnitude = abs(coefficient)
        pieces.append('%s %s%s' % (sign, '' if magnitude == 1 else '%g ' % magnitude,
                                   variable))
    lines = [' %s:' % name]
    for start in range(0, len(pieces), 8):
        lines.append('  ' + ' '.join(pieces[start:start + 8]))
    lines.append('  %s %g' % (sense, rhs - expression.constant))
    return '\n'.join(lines)


@dataclass
class Program:
    text: str
    num_segments: int
    observation_cost: int
    rows: int
    columns: int


def build_program(task, observations, start=None, prevail_support=True,
                  count_bound=1000, relax_states=False, extra_rows=()):
    """The segmented program for ``observations`` from state ``start``.

    ``prevail_support`` adds, for each operator and each of its preconditions,
    the requirement that the atom holds at the beginning of the segment or is
    produced in it. ``count_bound`` must be an upper bound on the count of an
    operator in a segment of an optimal plan. ``extra_rows`` are constraints
    learned from failed sequencing attempts, as LP-format text.
    """
    start = task.init if start is None else start
    always_p, sometimes_p, always_c, sometimes_c = effect_lists(task)
    domain = [len(names) for names in task.fact_names]
    num_segments = len(observations) + 1
    rows, binaries, generals = [], [], set()
    objective = Expression()

    def y(segment, index):
        name = 'y%d_%d' % (segment, index)
        generals.add(name)
        return name

    def end_atom(segment, var, value):
        return Expression({'s%d_%d_%d' % (segment, var, value): 1})

    def begin_atom(segment, var, value, observed):
        """Value of the atom at the beginning of a segment, as an expression."""
        if segment == 0:
            return Expression(constant=1 if start[var] == value else 0)
        post = observed[segment - 1].get(var)
        if post is not None:
            return Expression(constant=1 if post == value else 0)
        return end_atom(segment - 1, var, value)

    observed_effects = []
    observation_cost = 0
    for name in observations:
        operator = task.by_name[name]
        if any(conditions for conditions, _, _, _ in operator.effects):
            raise Unsupported("conditional effects")
        observed_effects.append({var: post for _, var, _, post in operator.effects})
        observation_cost += operator.cost

    for segment in range(num_segments):
        for var in range(len(domain)):
            total = Expression()
            for value in range(domain[var]):
                binaries.append('s%d_%d_%d' % (segment, var, value))
                total.add(end_atom(segment, var, value))
                change = end_atom(segment, var, value)
                change.add(begin_atom(segment, var, value, observed_effects), -1)
                gain = Expression()
                for index in always_p.get((var, value), ()):
                    gain.add(Expression({y(segment, index): 1}))
                for index in always_c.get((var, value), ()):
                    gain.add(Expression({y(segment, index): 1}), -1)
                upper = Expression(gain.terms)
                for index in sometimes_p.get((var, value), ()):
                    upper.add(Expression({y(segment, index): 1}))
                lower = Expression(gain.terms)
                for index in sometimes_c.get((var, value), ()):
                    lower.add(Expression({y(segment, index): 1}), -1)
                tag = '%d_%d_%d' % (segment, var, value)
                if upper.terms == lower.terms:
                    rows.append(format_row('n' + tag, upper.add(change, -1), '=', 0))
                else:
                    rows.append(format_row('u' + tag, upper.add(change, -1), '>=', 0))
                    rows.append(format_row('l' + tag, lower.add(change, -1), '<=', 0))
            rows.append(format_row('d%d_%d' % (segment, var), total, '=', 1))

        if segment < len(observations):
            for var, value in preconditions(task.by_name[observations[segment]]):
                rows.append(format_row('o%d_%d' % (segment, var),
                                       end_atom(segment, var, value), '=', 1))
        else:
            for var, value in task.goal:
                rows.append(format_row('g%d' % var, end_atom(segment, var, value), '=', 1))

        if prevail_support:
            for operator in task.operators:
                for var, value in preconditions(operator):
                    support = begin_atom(segment, var, value, observed_effects)
                    for index in always_p.get((var, value), ()):
                        support.add(Expression({y(segment, index): 1}))
                    for index in sometimes_p.get((var, value), ()):
                        support.add(Expression({y(segment, index): 1}))
                    if support.constant >= 1:
                        continue
                    row = Expression({y(segment, operator.index): 1})
                    row.add(support, -count_bound)
                    rows.append(format_row('p%d_%d_%d' % (segment, operator.index, var),
                                           row, '<=', 0))

        for operator in task.operators:
            name = y(segment, operator.index)
            if operator.cost:
                objective.add(Expression({name: operator.cost}))

    pieces = ['+ %g %s' % (cost, name) for name, cost in objective.terms.items()]
    if not pieces:
        pieces = ['+ 0 %s' % y(0, 0)]
    text = ['Minimize', ' obj:']
    for position in range(0, len(pieces), 6):
        text.append('  ' + ' '.join(pieces[position:position + 6]))
    text += ['Subject To'] + rows + list(extra_rows)
    text.append('Bounds')
    if relax_states:
        text += [' 0 <= %s <= 1' % name for name in binaries]
    else:
        text.append('Binaries')
        for position in range(0, len(binaries), 8):
            text.append(' ' + ' '.join(binaries[position:position + 8]))
    names = sorted(generals)
    text.append('Generals')
    for position in range(0, len(names), 8):
        text.append(' ' + ' '.join(names[position:position + 8]))
    text.append('End')
    return Program('\n'.join(text) + '\n', num_segments, observation_cost,
                   len(rows), len(binaries) + len(names))


@dataclass
class Solution:
    status: str                  # 'optimal', 'feasible', 'infeasible', 'unknown'
    objective: float = None      # of the incumbent, without the observations
    bound: float = None          # proven lower bound, without the observations
    counts: list = None          # per segment: {operator index: count}
    states: list = None          # per segment: complete state at its end
    time: float = 0.0


def solve_program(program, task, workdir, time_limit=60.0, gap=0.0, threads=1,
                  cplex=None, name='segmented'):
    """Solve with the CPLEX interactive optimizer and read the solution back."""
    cplex = cplex or find_cplex()
    lp_path = os.path.join(workdir, name + '.lp')
    sol_path = os.path.join(workdir, name + '.sol')
    log_path = os.path.join(workdir, name + '.log')
    with open(lp_path, 'w') as out:
        out.write(program.text)
    if os.path.exists(sol_path):
        os.remove(sol_path)
    commands = ['read %s.lp' % name, 'set threads %d' % threads,
                'set timelimit %g' % time_limit,
                'set mip tolerances mipgap %g' % gap,
                'set mip tolerances absmipgap 0', 'optimize',
                'write %s.sol' % name, 'quit']
    started = time.time()
    with open(log_path, 'w') as log:
        subprocess.call([cplex, '-c'] + commands, cwd=workdir, stdout=log,
                        stderr=subprocess.STDOUT)
    elapsed = time.time() - started
    with open(log_path) as log:
        text = log.read()
    bound = None
    match = re.findall(r'Current MIP best bound =\s*([-+0-9.eE]+)', text)
    if match:
        bound = float(match[-1])
    if not os.path.exists(sol_path):
        proven = 'infeasible' in text.lower() and 'Time limit exceeded' not in text
        return Solution('infeasible' if proven else 'unknown', bound=bound, time=elapsed)

    root = ET.parse(sol_path).getroot()
    header = root.find('header')
    objective = float(header.get('objectiveValue'))
    optimal = header.get('solutionStatusString') == 'integer optimal solution'
    counts = [dict() for _ in range(program.num_segments)]
    states = [[None] * len(task.fact_names) for _ in range(program.num_segments)]
    for variable in root.find('variables'):
        value = float(variable.get('value'))
        if value < 0.5:
            continue
        label = variable.get('name')
        if label[0] == 'y':
            segment, index = label[1:].split('_')
            counts[int(segment)][int(index)] = int(round(value))
        elif label[0] == 's':
            segment, var, atom = label[1:].split('_')
            states[int(segment)][int(var)] = int(atom)
    if optimal and gap == 0.0:
        bound = objective
    return Solution('optimal' if optimal else 'feasible', objective, bound, counts,
                    [tuple(state) for state in states], elapsed)


@dataclass
class SegmentAttempt:
    plan: list = None
    expanded: int = 0
    exhausted: bool = False
    blocked: dict = field(default_factory=dict)   # operator index -> count needed
    relevant: set = field(default_factory=set)    # variables the proof depends on


def sequence_segment(task, state, counts, target, max_expansions=20000):
    """Order the operators of one segment so that ``state`` becomes ``target``.

    ``target`` is a complete state. The search is over (state, remaining
    counts) and is guided by the number of variables that differ from the
    target. On failure, ``blocked`` holds the operators that were applicable in
    an expanded node with no count left.
    """
    operators = [op for op in task.operators if counts.get(op.index, 0) > 0]
    budget = tuple(counts[op.index] for op in operators)

    def distance(current):
        return sum(1 for a, b in zip(current, target) if a != b)

    initial = (state, budget)
    parent = {initial: None}
    tie = itertools.count()
    queue = [(distance(state), sum(budget), next(tie), initial)]
    expanded = 0
    visited_states = set()
    while queue and expanded < max_expansions:
        _, remaining, _, node = heapq.heappop(queue)
        current, budget = node
        expanded += 1
        if current == target:
            plan = []
            while parent[node] is not None:
                node, name = parent[node]
                plan.append(name)
            plan.reverse()
            return SegmentAttempt(plan, expanded)
        visited_states.add((current, budget))
        for slot, operator in enumerate(operators):
            if budget[slot] <= 0 or not operator.applicable(current):
                continue
            successor = operator.apply(current)
            successor_node = (successor, budget[:slot] + (budget[slot] - 1,)
                              + budget[slot + 1:])
            if successor_node in parent:
                continue
            parent[successor_node] = (node, operator.name)
            heapq.heappush(queue, (distance(successor), remaining - 1, next(tie),
                                   successor_node))

    attempt = SegmentAttempt(None, expanded, exhausted=not queue)
    # The failure depends only on the variables that the counted operators
    # read or write, and on those that differ between the two states: the
    # search never changes any other variable. Blocked operators are judged
    # on these variables alone, so that the conclusion "one of them needs a
    # higher count" holds whatever the value of the other variables.
    relevant = {var for var, (a, b) in enumerate(zip(state, target)) if a != b}
    for operator in operators:
        relevant.update(var for var, _ in operator.prevail)
        relevant.update(var for _, var, _, _ in operator.effects)
    attempt.relevant = relevant
    conditions = {}
    for operator in task.operators:
        conditions[operator.index] = [(var, value) for var, value in preconditions(operator)
                                      if var in relevant]
    slot_of = {op.index: slot for slot, op in enumerate(operators)}
    uncounted = [op.index for op in task.operators if op.index not in slot_of]
    seen_states = set()
    for current, budget in visited_states:
        if current not in seen_states:
            seen_states.add(current)
            for index in uncounted:
                if index not in attempt.blocked and all(
                        current[var] == value for var, value in conditions[index]):
                    attempt.blocked[index] = 1
        for slot, operator in enumerate(operators):
            if (budget[slot] <= 0 and operator.index not in attempt.blocked
                    and operator.applicable(current)):
                attempt.blocked[operator.index] = counts[operator.index] + 1
    return attempt


@dataclass
class SegmentedResult:
    plan: list = None
    cost: int = None
    lower_bound: float = None       # proven bound on the cost of a complying plan
    status: str = ''
    failed_segment: int = None
    solves: int = 0
    solve_time: float = 0.0
    sequencing_time: float = 0.0
    expanded: int = 0
    rows: int = 0
    columns: int = 0
    iterations: int = 0


def conditional_cut(tag, segment, counts, blocked, begin_state, end_state,
                    observed_vars, relevant=None):
    """A constraint that excludes a segment that provably does not sequence.

    The search showed that no ordering of at most ``counts`` leads from
    ``begin_state`` to ``end_state``. So a solution must raise the count of a
    blocked operator in this segment, or begin or end the segment in a
    different state. Each alternative gets a binary variable.

    ``observed_vars`` are the variables whose value at the beginning of the
    segment is fixed by the observation before it; they cannot differ. With
    ``relevant``, only those variables of the two states are named, which
    excludes every solution that agrees on them.
    """
    rows, binaries = [], []
    disjunction = Expression()
    for index, needed in blocked.items():
        binary = 'c%s_%d' % (tag, index)
        binaries.append(binary)
        rows.append(format_row('k%s_%d' % (tag, index),
                               Expression({'y%d_%d' % (segment, index): 1,
                                           binary: -needed}), '>=', 0))
        disjunction.add(Expression({binary: 1}))
    # Changing the state at either end: 1 - e for every atom that now holds.
    for var, value in enumerate(end_state):
        if relevant is not None and var not in relevant:
            continue
        disjunction.add(Expression({'s%d_%d_%d' % (segment, var, value): -1},
                                   constant=1))
    if segment > 0:
        for var, value in enumerate(begin_state):
            if var not in observed_vars and (relevant is None or var in relevant):
                disjunction.add(Expression({'s%d_%d_%d' % (segment - 1, var, value): -1},
                                           constant=1))
    rows.append(format_row('q%s' % tag, disjunction, '>=', 1))
    return rows, binaries


def recognise(task, observations, workdir, time_limit=60.0, solve_limit=30.0,
              max_expansions=20000, max_iterations=200, prevail_support=True,
              gap=0.0, threads=1, refine=True, project=True):
    """Solve the segmented program and sequence its segments, refining on failure.

    When a segment does not sequence and the search proved it, a conditional
    constraint is added and the program is solved again (``refine``). The
    lower bound stays valid throughout, so a plan whose cost equals it is
    optimal.
    """
    result = SegmentedResult()
    started = time.time()
    extra_rows, extra_binaries = [], []
    observed_vars = [set()] + [
        {var for _, var, _, _ in task.by_name[name].effects} for name in observations]
    observed_cost = sum(task.by_name[name].cost for name in observations)
    while True:
        result.iterations += 1
        program = build_program(task, observations, prevail_support=prevail_support,
                                extra_rows=extra_rows)
        if extra_binaries:
            program.text = program.text.replace(
                '\nGenerals\n', '\n ' + ' '.join(extra_binaries) + '\nGenerals\n', 1)
        result.rows, result.columns = program.rows, program.columns
        remaining = time_limit - (time.time() - started)
        if remaining <= 1.0:
            result.status = 'time-limit'
            break
        solution = solve_program(program, task, workdir, gap=gap, threads=threads,
                                 time_limit=min(solve_limit, remaining))
        result.solves += 1
        result.solve_time += solution.time
        if solution.bound is not None:
            # Costs are integers, so the bound can be rounded up.
            bound = float(math.ceil(solution.bound + observed_cost - 1e-6))
            if result.lower_bound is None or bound > result.lower_bound:
                result.lower_bound = bound
        if solution.status == 'infeasible':
            result.status = 'infeasible'
            break
        if solution.counts is None:
            result.status = 'time-limit'
            break

        sequencing_started = time.time()
        state = task.init
        plan = []
        failure = None
        for segment in range(program.num_segments):
            attempt = sequence_segment(task, state, solution.counts[segment],
                                       solution.states[segment], max_expansions)
            result.expanded += attempt.expanded
            if attempt.plan is None:
                failure = (segment, attempt, state)
                break
            plan += attempt.plan
            state = solution.states[segment]
            if segment < len(observations):
                operator = task.by_name[observations[segment]]
                if not operator.applicable(state):
                    failure = (segment, None, state)
                    break
                plan.append(operator.name)
                state = operator.apply(state)
        result.sequencing_time += time.time() - sequencing_started
        if failure is None:
            result.plan = plan
            result.cost = sum(task.by_name[name].cost for name in plan)
            result.status = 'solved'
            break
        segment, attempt, begin_state = failure
        result.failed_segment = segment
        if not refine or attempt is None or not attempt.exhausted:
            result.status = 'segment-failed'
            break
        if result.iterations >= max_iterations:
            result.status = 'iteration-limit'
            break
        rows, binaries = conditional_cut('%d' % result.iterations, segment,
                                         solution.counts[segment], attempt.blocked,
                                         begin_state, solution.states[segment],
                                         observed_vars[segment],
                                         attempt.relevant if project else None)
        extra_rows += rows
        extra_binaries += binaries
    return result
