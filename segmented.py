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
from plan_sequencer import sequence_with_fallback


# recognise_tolerant with block='auto': programs with more operator-count
# variables than AUTO_BLOCK_SIZE start with AUTO_BLOCK observations a segment.
AUTO_BLOCK_SIZE = 150000
AUTO_BLOCK = 8


class OutOfTime(Exception):
    """The time limit was reached before the program was built."""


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


def merged_transitions(task, merge, domain):
    """How each operator moves the joint value of the variables in ``merge``.

    Returns {operator index: (free, [(context, before, after)])}. ``free`` are
    the positions of ``merge`` whose value the operator neither requires nor
    is told by its preconditions; one entry is listed per assignment
    (``context``) to them. ``before`` and ``after`` are joint values, equal
    when the operator leaves the joint value unchanged in that context.
    """
    positions = {var: position for position, var in enumerate(merge)}
    transitions = {}
    for operator in task.operators:
        known = {}
        for var, value in preconditions(operator):
            if var in positions:
                known[positions[var]] = value
        effect = {positions[var]: post for _, var, _, post in operator.effects
                  if var in positions}
        if not effect or all(known.get(pos) == post for pos, post in effect.items()):
            continue
        free = [pos for pos in range(len(merge)) if pos not in known]
        entries = []
        for context in itertools.product(*[range(domain[merge[pos]]) for pos in free]):
            before = [known.get(pos) for pos in range(len(merge))]
            for pos, value in zip(free, context):
                before[pos] = value
            after = list(before)
            for pos, post in effect.items():
                after[pos] = post
            entries.append((context, tuple(before), tuple(after)))
        transitions[operator.index] = (free, entries)
    return transitions


def build_program(task, observations, start=None, prevail_support=True,
                  count_bound=1000, relax_states=False, extra_rows=(),
                  merges=(), max_skipped=0, skip_penalty=0,
                  deadline=None, cost_cuts=(), positions=None, inner=()):
    """The segmented program for ``observations`` from state ``start``.

    ``prevail_support`` adds, for each operator and each of its preconditions,
    the requirement that the atom holds at the beginning of the segment or is
    produced in it. ``count_bound`` must be an upper bound on the count of an
    operator in a segment of an optimal plan. ``extra_rows`` are constraints
    learned from failed sequencing attempts, as LP-format text. ``merges`` are
    tuples of variables whose joint value gets its own net-change constraints,
    which see orderings that the single variables cannot.

    With ``max_skipped`` above zero, up to that many observations may be left
    unexplained (noise): a skipped observation requires nothing and changes
    nothing, so its two segments act as one. The cost of the explained
    observations is then part of the objective, and ``observation_cost`` is 0.

    With skippable observations, ``inner`` lists further observations as
    (segment, index, name): each is counted in its segment when it is kept,
    without a position in it. ``positions`` then gives the index, among all
    the observations, of each one in ``observations``; the variable of
    observation i is k_i.
    """
    start = task.init if start is None else start
    if positions is None:
        positions = list(range(len(observations)))
    always_p, sometimes_p, always_c, sometimes_c = effect_lists(task)
    domain = [len(names) for names in task.fact_names]
    num_segments = len(observations) + 1
    rows, binaries, generals, continuous = [], [], set(), []
    objective = Expression()
    soft_begin = set()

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
        if post is None:
            return end_atom(segment - 1, var, value)
        if not max_skipped:
            return Expression(constant=1 if post == value else 0)
        # The effect of the observation if it is kept, the old value if not.
        name = 'b%d_%d_%d' % (segment, var, value)
        if name not in soft_begin:
            soft_begin.add(name)
            binaries.append(name)
            kept = 'k%d' % positions[segment - 1]
            previous = 's%d_%d_%d' % (segment - 1, var, value)
            tag = '%d_%d_%d' % (segment, var, value)
            rows.append(format_row('ba' + tag, Expression(
                {name: 1, previous: -1, kept: 1}), '>=', 0))
            rows.append(format_row('bb' + tag, Expression(
                {name: 1, previous: -1, kept: -1}), '<=', 0))
            if post == value:
                rows.append(format_row('bc' + tag, Expression({name: 1, kept: -1}),
                                       '>=', 0))
            else:
                rows.append(format_row('bc' + tag, Expression({name: 1, kept: 1}),
                                       '<=', 1))
        return Expression({name: 1})

    observed_effects = []
    observation_cost = 0
    for name in observations:
        operator = task.by_name[name]
        if any(conditions for conditions, _, _, _ in operator.effects):
            raise Unsupported("conditional effects")
        observed_effects.append({var: post for _, var, _, post in operator.effects})
        observation_cost += operator.cost

    merge_info = []
    for number, merge in enumerate(merges):
        values = list(itertools.product(*[range(domain[var]) for var in merge]))
        merge_info.append((number, merge, values, {value: k for k, value in enumerate(values)},
                           merged_transitions(task, merge, domain)))

    def joint(number, segment, key):
        return 'm%d_%d_%d' % (number, segment, key)

    for segment in range(num_segments):
        if deadline is not None and time.time() > deadline:
            raise OutOfTime("time limit reached while building the program")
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
                if max_skipped:
                    required = end_atom(segment, var, value)
                    required.add(Expression({'k%d' % positions[segment]: -1}))
                    rows.append(format_row('o%d_%d' % (segment, var), required, '>=', 0))
                else:
                    rows.append(format_row('o%d_%d' % (segment, var),
                                           end_atom(segment, var, value), '=', 1))
        else:
            for var, value in task.goal:
                rows.append(format_row('g%d' % var, end_atom(segment, var, value), '=', 1))

        for number, merge, values, key_of, transitions in merge_info:
            tag = '%d_%d' % (number, segment)
            # The joint value agrees with the value of each of its variables.
            for position, var in enumerate(merge):
                for value in range(domain[var]):
                    marginal = Expression({'s%d_%d_%d' % (segment, var, value): -1})
                    for key, joint_value in enumerate(values):
                        if joint_value[position] == value:
                            marginal.add(Expression({joint(number, segment, key): 1}))
                    rows.append(format_row('a%s_%d_%d' % (tag, position, value),
                                           marginal, '=', 0))
            continuous.extend(joint(number, segment, key) for key in range(len(values)))
            net = [Expression() for _ in values]
            for index, (free, entries) in transitions.items():
                if not free:
                    _, before, after = entries[0]
                    net[key_of[after]].add(Expression({y(segment, index): 1}))
                    net[key_of[before]].add(Expression({y(segment, index): 1}), -1)
                    continue
                split = Expression({y(segment, index): -1})
                for number_of_context, (_, before, after) in enumerate(entries):
                    copy = 'z%s_%d_%d' % (tag, index, number_of_context)
                    split.add(Expression({copy: 1}))
                    if before != after:
                        net[key_of[after]].add(Expression({copy: 1}))
                        net[key_of[before]].add(Expression({copy: 1}), -1)
                rows.append(format_row('x%s_%d' % (tag, index), split, '=', 0))
            fixed = observed_effects[segment - 1] if segment > 0 else {}
            for key, joint_value in enumerate(values):
                if segment == 0:
                    begin = Expression(constant=1 if all(
                        start[var] == value for var, value in zip(merge, joint_value)) else 0)
                elif any(var in fixed and fixed[var] != value
                         for var, value in zip(merge, joint_value)):
                    begin = Expression()
                elif all(var in fixed for var in merge):
                    begin = Expression(constant=1)
                else:
                    # Sum over the values that the observation overwrote.
                    begin = Expression()
                    for other_key, other in enumerate(values):
                        if all(var in fixed or a == b
                               for var, a, b in zip(merge, other, joint_value)):
                            begin.add(Expression({joint(number, segment - 1, other_key): 1}))
                if (max_skipped and segment > 0
                        and any(var in fixed for var in merge)):
                    # The joint value after the observation if it is kept, and
                    # the one before it if not.
                    name = 'w%s_%d' % (tag, key)
                    continuous.append(name)
                    kept = 'k%d' % positions[segment - 1]
                    previous = joint(number, segment - 1, key)
                    rows.append(format_row('wa%s_%d' % (tag, key), Expression(
                        {name: 1, previous: -1, kept: -1}), '<=', 0))
                    rows.append(format_row('wb%s_%d' % (tag, key), Expression(
                        {name: 1, previous: -1, kept: 1}), '>=', 0))
                    upper = Expression({name: 1, kept: 1})
                    upper.add(begin, -1)
                    rows.append(format_row('wc%s_%d' % (tag, key), upper, '<=', 1))
                    lower = Expression({name: 1, kept: -1})
                    lower.add(begin, -1)
                    rows.append(format_row('wd%s_%d' % (tag, key), lower, '>=', -1))
                    begin = Expression({name: 1})
                row = net[key]
                row.add(Expression({joint(number, segment, key): -1}))
                row.add(begin)
                rows.append(format_row('f%s_%d' % (tag, key), row, '=', 0))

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

    if max_skipped:
        kept = Expression()
        everyone = list(positions) + [index for _, index, _ in inner]
        for number in everyone:
            binaries.append('k%d' % number)
            kept.add(Expression({'k%d' % number: 1}))
        for number, name in zip(positions, observations):
            if task.by_name[name].cost:
                objective.add(Expression({'k%d' % number: task.by_name[name].cost}))
        # An inner observation that is kept is one of the operators of its
        # segment, where its cost is counted.
        required = {}
        for segment, number, name in inner:
            required.setdefault((segment, task.by_name[name].index), []).append(number)
        for (segment, index), numbers in required.items():
            row = Expression({y(segment, index): 1})
            row.add(Expression({'k%d' % number: -1 for number in numbers}))
            rows.append(format_row('in%d_%d' % (segment, index), row, '>=', 0))
        rows.append(format_row('kept', kept, '>=', len(everyone) - max_skipped))
        observation_cost = 0
        if skip_penalty:
            # Each skipped observation costs skip_penalty: a constant for all
            # of them, taken back for the ones that are kept.
            for number in everyone:
                objective.add(Expression({'k%d' % number: -skip_penalty}))
            observation_cost = skip_penalty * len(everyone)
        # (kept, cost): a plan that contains the observations of ``kept``, and
        # possibly others, costs at least ``cost``. The cost of the plan is the
        # objective with the penalties taken out.
        for number, (indices, cost) in enumerate(cost_cuts):
            row = Expression()
            row.add(objective)
            row.add(Expression({'k%d' % index: skip_penalty for index in everyone}))
            row.add(Expression({'k%d' % index: -cost for index in indices}))
            rows.append(format_row('cc%d' % number, row, '>=',
                                   cost - cost * len(indices)))
    pieces = ['%s %g %s' % ('-' if cost < 0 else '+', abs(cost), name)
              for name, cost in objective.terms.items()]
    if not pieces:
        pieces = ['+ 0 %s' % y(0, 0)]
    text = ['Minimize', ' obj:']
    for position in range(0, len(pieces), 6):
        text.append('  ' + ' '.join(pieces[position:position + 6]))
    text += ['Subject To'] + rows + list(extra_rows)
    text.append('Bounds')
    text += [' 0 <= %s <= 1' % name for name in continuous]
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
                   len(rows), len(binaries) + len(names) + len(continuous))


@dataclass
class Solution:
    status: str                  # 'optimal', 'feasible', 'infeasible', 'unknown'
    objective: float = None      # of the incumbent, without the observations
    bound: float = None          # proven lower bound, without the observations
    counts: list = None          # per segment: {operator index: count}
    states: list = None          # per segment: complete state at its end
    time: float = 0.0
    kept: list = None            # indices of the observations that are not skipped


def solve_program(program, task, workdir, time_limit=60.0, gap=0.0, threads=1,
                  cplex=None, name='segmented', cutoff=None, root_algorithm=0,
                  deadline=None):
    """Solve with the CPLEX interactive optimizer and read the solution back.

    The solver does not count reading and presolving a large program against
    ``time_limit``, so it is stopped at ``deadline`` when it is still running.

    With ``cutoff`` only solutions of at most that objective value are wanted;
    the status is 'infeasible' when there is none.
    """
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
                'set mip tolerances absmipgap 0']
    if root_algorithm:
        # 4 is the barrier method, which solves the root relaxation of large
        # programs faster than the default dual simplex.
        commands.append('set mip strategy startalgorithm %d' % root_algorithm)
    if cutoff is not None:
        commands.append('set mip tolerances uppercutoff %g' % (cutoff + 0.5))
    commands += ['optimize', 'write %s.sol' % name, 'quit']
    started = time.time()
    with open(log_path, 'w') as log:
        process = subprocess.Popen([cplex, '-c'] + commands, cwd=workdir, stdout=log,
                                   stderr=subprocess.STDOUT)
        try:
            process.wait(None if deadline is None else max(1.0, deadline - started))
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
            # A solution file that was being written is not complete.
            if os.path.exists(sol_path):
                os.remove(sol_path)
    elapsed = time.time() - started
    with open(log_path) as log:
        text = log.read()
    bound = None
    match = re.findall(r'Current MIP best bound =\s*([-+0-9.eE]+)', text)
    if match:
        bound = float(match[-1])
    if 'No file read' in text or 'CPLEX Error  16' in text or 'CPLEX Error  14' in text:
        raise RuntimeError("CPLEX could not read %s; see %s" % (lp_path, log_path))
    if not os.path.exists(sol_path):
        # Only the solver's own verdict counts: any other way of ending
        # without a solution proves nothing.
        proven = 'MIP - Integer infeasible' in text
        return Solution('infeasible' if proven else 'unknown', bound=bound, time=elapsed)

    root = ET.parse(sol_path).getroot()
    header = root.find('header')
    objective = float(header.get('objectiveValue'))
    optimal = header.get('solutionStatusString') == 'integer optimal solution'
    counts = [dict() for _ in range(program.num_segments)]
    states = [[None] * len(task.fact_names) for _ in range(program.num_segments)]
    kept = []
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
        elif label[0] == 'k':
            kept.append(int(label[1:]))
    if optimal and gap == 0.0:
        bound = objective
    return Solution('optimal' if optimal else 'feasible', objective, bound, counts,
                    [tuple(state) for state in states], elapsed, sorted(kept))


@dataclass
class SegmentAttempt:
    plan: list = None
    expanded: int = 0
    exhausted: bool = False
    blocked: dict = field(default_factory=dict)   # operator index -> count needed
    variables: tuple = None                       # variables the failure depends on


def sequence_segment(task, state, counts, target, max_expansions=20000,
                     variables=None, deadline=None):
    """Order the operators of one segment so that ``state`` becomes ``target``.

    ``target`` is a complete state. The search is over (state, remaining
    counts) and is guided by the number of variables that differ from the
    target. With ``variables`` the search runs in the projection onto them:
    conditions and effects on other variables are ignored, and operators
    without an effect on them are left out. A failure in a projection proves a
    failure in the task.

    On failure, ``blocked`` holds the operators that change one of the
    variables, were applicable (as far as those variables tell) in an expanded
    node, and had no count left there.
    """
    if variables is None:
        variables = tuple(range(len(state)))
    position = {var: pos for pos, var in enumerate(variables)}
    compiled = []
    for operator in task.operators:
        effects = [(position[var], post) for _, var, _, post in operator.effects
                   if var in position]
        if not effects:
            continue
        conditions = [(position[var], value) for var, value in preconditions(operator)
                      if var in position]
        compiled.append((operator, conditions, effects))
    counted = [entry for entry in compiled if counts.get(entry[0].index, 0) > 0]
    uncounted = [entry for entry in compiled if counts.get(entry[0].index, 0) <= 0]
    budget = tuple(counts[entry[0].index] for entry in counted)
    start = tuple(state[var] for var in variables)
    goal = tuple(target[var] for var in variables)

    def distance(current):
        return sum(1 for a, b in zip(current, goal) if a != b)

    initial = (start, budget)
    parent = {initial: None}
    tie = itertools.count()
    queue = [(distance(start), sum(budget), next(tie), initial)]
    expanded = 0
    visited = []
    while queue and expanded < max_expansions:
        if deadline is not None and expanded % 64 == 0 and time.time() > deadline:
            break                   # the queue is not empty, so nothing is proven
        _, remaining, _, node = heapq.heappop(queue)
        current, budget = node
        expanded += 1
        if current == goal:
            plan = []
            while parent[node] is not None:
                node, name = parent[node]
                plan.append(name)
            plan.reverse()
            return SegmentAttempt(plan, expanded)
        visited.append(node)
        for slot, (operator, conditions, effects) in enumerate(counted):
            if budget[slot] <= 0 or any(current[pos] != value for pos, value in conditions):
                continue
            successor = list(current)
            for pos, post in effects:
                successor[pos] = post
            successor_node = (tuple(successor), budget[:slot] + (budget[slot] - 1,)
                              + budget[slot + 1:])
            if successor_node in parent:
                continue
            parent[successor_node] = (node, operator.name)
            heapq.heappush(queue, (distance(successor_node[0]), remaining - 1,
                                   next(tie), successor_node))

    attempt = SegmentAttempt(None, expanded, exhausted=not queue, variables=variables)
    seen = set()
    for current, budget in visited:
        if current not in seen:
            seen.add(current)
            for operator, conditions, _ in uncounted:
                if operator.index not in attempt.blocked and all(
                        current[pos] == value for pos, value in conditions):
                    attempt.blocked[operator.index] = 1
        for slot, (operator, conditions, _) in enumerate(counted):
            if (budget[slot] <= 0 and operator.index not in attempt.blocked
                    and all(current[pos] == value for pos, value in conditions)):
                attempt.blocked[operator.index] = counts[operator.index] + 1
    return attempt


def explain_failure(task, state, counts, target, max_size=3, max_subsets=400,
                    max_expansions=5000, limit=1, deadline=None):
    """The smallest sets of variables whose projection already fails.

    Tries the variables that the counted operators read or write, alone, then
    in pairs, then in triples, and stops at the first size with a failure.
    Returns up to ``limit`` failed attempts of that size, in projections that
    share no variable where possible.
    """
    relevant = {var for var, (a, b) in enumerate(zip(state, target)) if a != b}
    for operator in task.operators:
        if counts.get(operator.index, 0) > 0:
            relevant.update(var for var, _ in preconditions(operator))
            relevant.update(var for _, var, _, _ in operator.effects)
    relevant = sorted(relevant)
    tried = 0
    found = []
    for size in range(1, max_size + 1):
        for subset in itertools.combinations(relevant, size):
            tried += 1
            if tried > max_subsets or (deadline is not None and time.time() > deadline):
                return found
            attempt = sequence_segment(task, state, counts, target, max_expansions,
                                       variables=subset, deadline=deadline)
            if attempt.plan is None and attempt.exhausted:
                found.append(attempt)
        if found:
            break
    # Prefer explanations over different variables: they say different things.
    chosen, covered = [], set()
    for attempt in found:
        if not covered & set(attempt.variables):
            chosen.append(attempt)
            covered |= set(attempt.variables)
    for attempt in found:
        if attempt not in chosen:
            chosen.append(attempt)
    return chosen[:limit]


def repair_segment(task, state, counts, target, partial, max_expansions=20000,
                   weight=3, penalty=2, deadline=None):
    """Reach the end of a segment with any operators, preferring the counted ones.

    The search goes from ``state`` to the complete state ``target``; every
    operator is allowed, and applying one beyond its count adds ``penalty`` to
    the priority of the node. When ``target`` is not reached within the limit,
    the first node that satisfies ``partial`` (the conditions the next
    observation or the goal needs) is returned instead; with ``target`` None
    the search stops at that node. Returns (plan, state, expanded), with a plan
    of None on failure.
    """
    def satisfies(current):
        return all(current[var] == value for var, value in partial)

    if target is None:
        def distance(current):
            return sum(1 for var, value in partial if current[var] != value)
    else:
        def distance(current):
            return sum(1 for a, b in zip(current, target) if a != b)

    best_cost = {state: 0}
    parent = {state: None}
    used = {state: {}}
    tie = itertools.count()
    queue = [(weight * distance(state), next(tie), 0, 0, state)]
    expanded = 0
    fallback = None
    while queue and expanded < max_expansions:
        _, _, cost, excess, current = heapq.heappop(queue)
        if best_cost[current] < cost:
            continue
        expanded += 1
        if deadline is not None and expanded % 16 == 0 and time.time() > deadline:
            break
        if fallback is None and satisfies(current):
            fallback = current
            if target is None:
                break
        if current == target:
            fallback = current
            break
        applied = used[current]
        for operator in task.operators:
            if not operator.applicable(current):
                continue
            successor = operator.apply(current)
            successor_cost = cost + operator.cost
            if best_cost.get(successor, math.inf) <= successor_cost:
                continue
            over = applied.get(operator.index, 0) >= counts.get(operator.index, 0)
            best_cost[successor] = successor_cost
            parent[successor] = (current, operator.name)
            successor_used = dict(applied)
            successor_used[operator.index] = applied.get(operator.index, 0) + 1
            used[successor] = successor_used
            successor_excess = excess + (1 if over else 0)
            heapq.heappush(queue, (successor_cost + weight * distance(successor)
                                   + penalty * successor_excess, next(tie),
                                   successor_cost, successor_excess, successor))
    if fallback is None:
        return None, None, expanded
    plan, node = [], fallback
    while parent[node] is not None:
        node, name = parent[node]
        plan.append(name)
    plan.reverse()
    return plan, fallback, expanded


def repair_solution(task, observations, solution=None, max_expansions=20000,
                    deadline=None):
    """A complying plan that follows a solution segment by segment.

    Each segment is searched on its own, towards the state the solution gives
    for its end, so the plan stays close to the solution even where the counts
    do not sequence. Returns (plan, expanded); the plan is None when a segment
    cannot be completed. Without a solution, each segment only aims at the
    conditions of the next observation, and at the goal in the last one.
    """
    state = task.init
    plan = []
    total = 0
    for segment in range(len(observations) + 1):
        if segment < len(observations):
            operator = task.by_name[observations[segment]]
            partial = preconditions(operator)
        else:
            operator, partial = None, task.goal
        counts = solution.counts[segment] if solution is not None else {}
        target = solution.states[segment] if solution is not None else None
        piece, state, expanded = repair_segment(task, state, counts, target, partial,
                                                max_expansions, deadline=deadline)
        total += expanded
        if piece is None:
            return None, total
        plan += piece
        if operator is not None:
            plan.append(operator.name)
            state = operator.apply(state)
    return plan, total


def coupled_pairs(task, limit, most=None):
    """Pairs of variables where one is a prevail condition of a change in the other.

    The state equation ignores prevail conditions, so it does not see that a
    truck must be where the package is loaded. Merging such a pair restores
    that. Only pairs with at most ``limit`` joint values are returned, the
    smallest first, and only the ``most`` pairs coupled by the most operators
    when that is given.
    """
    domain = [len(names) for names in task.fact_names]
    changed = set()
    for operator in task.operators:
        changed.update(var for _, var, pre, post in operator.effects if pre != post)
    pairs = {}
    for operator in task.operators:
        for prevail_var, _ in operator.prevail:
            if prevail_var not in changed:
                continue
            for _, var, pre, post in operator.effects:
                if var != prevail_var and pre != post:
                    pair = tuple(sorted((prevail_var, var)))
                    if domain[pair[0]] * domain[pair[1]] <= limit:
                        pairs[pair] = pairs.get(pair, 0) + 1
    if most is not None:
        # The pairs that the most operators couple.
        kept = sorted(pairs, key=lambda pair: (-pairs[pair], pair))[:most]
        pairs = {pair: pairs[pair] for pair in kept}
    return sorted(pairs, key=lambda pair: (domain[pair[0]] * domain[pair[1]], pair))


def probed_merges(task, workdir, limit=100, most=3, gain=0.05, budget=3.0):
    """The most coupled pairs, when merging them raises the bound of the task.

    The program for the task without observations has one segment and is
    solved quickly, so it shows what the merges are worth before they are paid
    for in every segment. The ``most`` pairs coupled by the most operators are
    returned when together they raise that bound by at least the fraction
    ``gain``; an empty list otherwise, or when ``budget`` seconds do not
    suffice to tell. Pairs are tried together because one alone often changes
    nothing: with two grippers, the trips of the robot show only when both are
    merged with its position.
    """
    started = time.time()
    chosen = coupled_pairs(task, limit, most)
    if not chosen:
        return []

    def bound(merges):
        remaining = budget - (time.time() - started)
        if remaining <= 0.2:
            return None
        solution = solve_program(build_program(task, [], merges=merges), task, workdir,
                                 name='probe', time_limit=remaining,
                                 deadline=time.time() + remaining + 1.0)
        return solution.bound if solution.status == 'optimal' else None

    base = bound([])
    merged = None if base is None else bound(chosen)
    if merged is None or merged < (1.0 + gain) * base:
        return []
    return chosen


def lmcut_landmarks(task, state=None):
    """The disjunctive action landmarks that LM-cut finds from ``state``.

    Each is a set of operator indices of which every plan from ``state`` uses
    at least one: a cut of the justification graph of the delete relaxation
    between the state and the goal. The cuts are found as LM-cut finds them,
    lowering the costs of each cut before the next, which is what makes them
    differ. An empty list when the goal is unreachable in the relaxation or
    already holds.
    """
    state = task.init if state is None else state
    goal = ('goal',)
    operators = [[frozenset(preconditions(operator)),
                  frozenset((var, post) for _, var, _, post in operator.effects),
                  operator.cost, operator.index] for operator in task.operators]
    operators.append([frozenset(task.goal), frozenset([goal]), 0, -1])
    start = frozenset(enumerate(state))
    by_precondition = {}
    for number, (pre, _, _, _) in enumerate(operators):
        for fact in pre:
            by_precondition.setdefault(fact, []).append(number)
    cuts = []
    while True:
        # h^max, remembering for each operator the precondition reached last.
        value = {fact: 0 for fact in start}
        missing = [len(pre) for pre, _, _, _ in operators]
        supporter = [None] * len(operators)
        queue = [(0, tick, fact) for tick, fact in enumerate(start)]
        heapq.heapify(queue)
        tick = len(queue)
        closed = set()

        def reach(number, cost):
            nonlocal tick
            for fact in operators[number][1]:
                if value.get(fact, math.inf) > cost:
                    value[fact] = cost
                    tick += 1
                    heapq.heappush(queue, (cost, tick, fact))

        for number, (pre, _, cost, _) in enumerate(operators):
            if not pre:
                reach(number, cost)
        while queue:
            distance, _, fact = heapq.heappop(queue)
            if fact in closed or distance > value[fact]:
                continue
            closed.add(fact)
            for number in by_precondition.get(fact, ()):
                missing[number] -= 1
                if missing[number] == 0:
                    supporter[number] = fact
                    reach(number, distance + operators[number][2])
        if value.get(goal, math.inf) in (0, math.inf):
            return cuts
        # The facts from which the goal is reached at no cost.
        achievers = {}
        for number, (pre, add, _, _) in enumerate(operators):
            if missing[number] == 0:
                for fact in add:
                    achievers.setdefault(fact, []).append(number)
        zone, stack = {goal}, [goal]
        while stack:
            for number in achievers.get(stack.pop(), ()):
                fact = supporter[number]
                if operators[number][2] == 0 and fact is not None and fact not in zone:
                    zone.add(fact)
                    stack.append(fact)
        # The operators that enter that zone from what the state reaches.
        by_supporter = {}
        for number, fact in enumerate(supporter):
            if fact is not None:
                by_supporter.setdefault(fact, []).append(number)
        reached = {fact for fact in start if fact not in zone}
        stack = list(reached)
        cut = set()

        def fire(number):
            if operators[number][1] & zone:
                cut.add(number)
                return
            for fact in operators[number][1]:
                if fact not in reached:
                    reached.add(fact)
                    stack.append(fact)

        for number, (pre, _, _, _) in enumerate(operators):
            if not pre:
                fire(number)
        while stack:
            for number in by_supporter.get(stack.pop(), ()):
                fire(number)
        lowest = min(operators[number][2] for number in cut)
        for number in cut:
            operators[number][2] -= lowest
        cuts.append(frozenset(operators[number][3] for number in cut))


def landmark_rows(landmarks, num_segments, observed=()):
    """One row for each landmark: its operators are used at least once.

    ``observed`` gives (operator index, variable or None) for the observations
    that are not among the counts of a segment: a landmark that one of them
    satisfies needs nothing when the observation is certain (None), and counts
    its variable otherwise.
    """
    rows = []
    for number, landmark in enumerate(landmarks):
        inside = [variable for index, variable in observed if index in landmark]
        if None in inside:
            continue
        row = Expression({'y%d_%d' % (segment, index): 1
                          for segment in range(num_segments) for index in landmark})
        row.add(Expression({variable: 1 for variable in inside}))
        rows.append(format_row('lm%d' % number, row, '>=', 1))
    return rows


def contains_in_order(plan, observations):
    remaining = iter(plan)
    return all(any(action == observation for action in remaining)
               for observation in observations)


def shorten(task, plan, observations):
    """Cut loops out of a plan while it still contains the observations.

    Whenever the same state occurs twice, the actions in between can go,
    provided the observations remain an ordered subsequence of what is left.
    The longest such cut is taken first, and the process repeats.
    """
    plan = list(plan)
    while True:
        states = [task.init]
        for name in plan:
            states.append(task.by_name[name].apply(states[-1]))
        positions = {}
        for position, state in enumerate(states):
            positions.setdefault(state, []).append(position)
        best = None
        for where in positions.values():
            for a in range(len(where)):
                for b in range(len(where) - 1, a, -1):
                    if best is not None and where[b] - where[a] <= best[1] - best[0]:
                        break
                    if contains_in_order(plan[:where[a]] + plan[where[b]:], observations):
                        best = (where[a], where[b])
                        break
        if best is None:
            return plan
        plan = plan[:best[0]] + plan[best[1]:]


@dataclass
class SegmentedResult:
    plan: list = None
    cost: int = None
    lower_bound: float = None       # proven bound on the cost of a complying plan
    status: str = ''
    solves: int = 0
    solve_time: float = 0.0
    sequencing_time: float = 0.0
    build_time: float = 0.0
    expanded: int = 0
    rows: int = 0
    columns: int = 0
    iterations: int = 0
    cuts: int = 0
    merges: list = field(default_factory=list)
    source: str = None              # 'segments', 'repair' or 'ladder'
    fallback_time: float = 0.0
    skipped: list = field(default_factory=list)   # indices of unexplained observations
    selections: int = 0             # sets of observations tried by recognise_tolerant
    penalised_cost: int = None      # plan cost plus the penalties of the skipped ones
    splits: int = 0                 # segments split because of the order of their observations


def conditional_cut(tag, segment, attempt, begin_state, end_state, observed_vars,
                    otherwise=None):
    """A constraint that excludes a segment that provably does not sequence.

    The search showed, looking only at ``attempt.variables``, that no ordering
    within the counts leads from ``begin_state`` to ``end_state``. So a
    solution must raise the count of a blocked operator in this segment, or
    give one of those variables a different value at the beginning or at the
    end of the segment. Each alternative gets a binary variable.

    ``observed_vars`` are the variables whose value at the beginning of the
    segment is fixed by the observation before it; they cannot differ.
    """
    rows, binaries = [], []
    disjunction = Expression()
    for index, needed in attempt.blocked.items():
        binary = 'c%s_%d' % (tag, index)
        binaries.append(binary)
        rows.append(format_row('k%s_%d' % (tag, index),
                               Expression({'y%d_%d' % (segment, index): 1,
                                           binary: -needed}), '>=', 0))
        disjunction.add(Expression({binary: 1}))
    for var in attempt.variables:
        disjunction.add(Expression({'s%d_%d_%d' % (segment, var, end_state[var]): -1},
                                   constant=1))
        if segment > 0 and var not in observed_vars:
            disjunction.add(Expression(
                {'s%d_%d_%d' % (segment - 1, var, begin_state[var]): -1}, constant=1))
    if otherwise is not None:
        disjunction.add(otherwise)      # a further way out, as an expression
    rows.append(format_row('q%s' % tag, disjunction, '>=', 1))
    return rows, binaries


def recognise(task, observations, workdir, time_limit=60.0, solve_limit=None,
              max_expansions=20000, max_iterations=500, prevail_support=True,
              gap=0.0, threads=1, refine=True, explain=True, merge=True,
              merge_limit=300, merges=(), fallback=True,
              fallback_expansions=50000, explanations=1, merge_budget=40000,
              repair=True, repair_expansions=5000, static_merges=0,
              root_algorithm=0, block=1, landmarks=()):
    """Solve the segmented program and sequence its segments, refining on failure.

    Each segment of a solution is sequenced on its own, from the state the
    solution gives for its beginning to the state it gives for its end. For
    every segment that provably does not sequence, the program gets a
    constraint that excludes it (``refine``), stated on the smallest set of
    variables that explains the failure (``explain``). When that set has
    several variables and at most ``merge_limit`` joint values, it is also
    merged (``merge``), which strengthens every segment. The lower bound stays
    valid throughout, so a plan whose cost equals it is optimal.

    A solution that does not sequence is still followed segment by segment,
    with any operator allowed (``repair``), which usually gives a plan a little
    above the bound. With ``fallback``, the first such solution is also handed
    to the relaxation ladder of plan_sequencer, summed over its segments, when
    the repair finds no plan. A plan found either way is kept as the incumbent: the program is then only asked for
    cheaper solutions, and proving that there is none proves the incumbent optimal.
    The status is 'solved' for a plan proven optimal and 'incumbent' for a
    plan returned without that proof.

    With ``block`` above one, only every ``block``-th observation ends a
    segment at first. The others are counted in their segment without a
    position in it, which is a relaxation with a much smaller program. A
    segment whose sequence does not have its observations in order is split
    in two, so the program is refined only where the order matters.
    """
    result = SegmentedResult()
    started = time.time()
    deadline = started + time_limit
    every_observation = list(observations)
    # Indices of the observations that end a segment; the rest are inner.
    boundaries = [index for index in range(len(every_observation))
                  if block <= 1 or index % block == block - 1]

    def inner_of(segment):
        first = boundaries[segment - 1] + 1 if segment else 0
        last = boundaries[segment] if segment < len(boundaries) else len(every_observation)
        return every_observation[first:last]
    incumbent = None                # (cost, plan, source)
    tried_fallback = False
    merged_size = 0
    if solve_limit is None:
        # Leave time to repair and refine a solution of a solve that is cut short.
        solve_limit = max(5.0, time_limit / 3.0)

    def finish(status):
        nonlocal incumbent
        if incumbent is None and repair and status != 'infeasible':
            # Nothing to return yet: chain the observations greedily.
            chain_started = time.time()
            # The last resort may run a little past the limit.
            chained, expanded = repair_solution(task, every_observation, None,
                                                4 * repair_expansions,
                                                deadline=deadline + 0.1 * time_limit)
            result.expanded += expanded
            result.fallback_time += time.time() - chain_started
            if chained is not None:
                incumbent = (sum(task.by_name[name].cost for name in chained),
                             chained, 'chain')
        if incumbent is not None:
            result.cost, result.plan, result.source = incumbent
            if result.lower_bound is None or result.cost > result.lower_bound:
                result.plan = shorten(task, result.plan, every_observation)
                result.cost = sum(task.by_name[name].cost for name in result.plan)
            proven = result.lower_bound is not None and result.cost <= result.lower_bound
            result.status = 'solved' if proven else 'incumbent'
        else:
            result.status = status
        return result

    extra_rows, extra_binaries = [], []
    merges = [tuple(m) for m in merges]
    if static_merges:
        merges += [pair for pair in coupled_pairs(task, static_merges)
                   if pair not in merges]
    domain = [len(names) for names in task.fact_names]
    while True:
        result.iterations += 1
        build_started = time.time()
        observations = [every_observation[index] for index in boundaries]
        observed_vars = [set()] + [
            {var for _, var, _, _ in task.by_name[name].effects} for name in observations]
        observed_cost = sum(task.by_name[name].cost for name in observations)
        inner_rows = []
        for segment in range(len(observations) + 1):
            needed = {}
            for name in inner_of(segment):
                needed[name] = needed.get(name, 0) + 1
            for name, count in needed.items():
                index = task.by_name[name].index
                inner_rows.append(format_row('in%d_%d' % (segment, index), Expression(
                    {'y%d_%d' % (segment, index): 1}), '>=', count))
        # The landmarks of the task hold for the counts of all segments.
        inner_rows += landmark_rows(landmarks, len(observations) + 1, [
            (task.by_name[name].index, None) for name in observations])
        try:
            program = build_program(task, observations, prevail_support=prevail_support,
                                    extra_rows=extra_rows + inner_rows, merges=merges,
                                    deadline=deadline)
        except OutOfTime:
            return finish('time-limit')
        if extra_binaries:
            lines = [' ' + ' '.join(extra_binaries[position:position + 8])
                     for position in range(0, len(extra_binaries), 8)]
            program.text = program.text.replace(
                '\nGenerals\n', '\n' + '\n'.join(lines) + '\nGenerals\n', 1)
        result.build_time += time.time() - build_started
        result.rows, result.columns = program.rows, program.columns
        remaining = time_limit - (time.time() - started)
        if remaining <= 1.0:
            return finish('time-limit')
        cutoff = None if incumbent is None else incumbent[0] - observed_cost - 1
        # Without a plan yet, a solve that is cut short leaves nothing to work
        # with, so the first one may use most of the time.
        limit = solve_limit if incumbent is not None else max(solve_limit,
                                                              0.6 * time_limit)
        solution = solve_program(program, task, workdir, gap=gap, threads=threads,
                                 root_algorithm=root_algorithm, deadline=deadline,
                                 time_limit=min(limit, remaining), cutoff=cutoff)
        result.solves += 1
        result.solve_time += solution.time
        bound = None
        if solution.status == 'infeasible' and incumbent is not None:
            bound = float(incumbent[0])     # nothing cheaper than the incumbent
        elif solution.bound is not None:
            # Costs are integers, so the bound can be rounded up.
            bound = float(math.ceil(solution.bound + observed_cost - 1e-6))
            if incumbent is not None:
                bound = min(bound, float(incumbent[0]))
        if bound is not None and (result.lower_bound is None or bound > result.lower_bound):
            result.lower_bound = bound
        if solution.status == 'infeasible':
            return finish('infeasible')
        if solution.counts is None:
            return finish('time-limit')

        sequencing_started = time.time()
        plan = []
        failures = []
        unproven = False
        disordered = []
        for segment in range(program.num_segments):
            if segment == 0:
                begin = task.init
            else:
                begin = task.by_name[observations[segment - 1]].apply(
                    solution.states[segment - 1])
            attempt = sequence_segment(task, begin, solution.counts[segment],
                                       solution.states[segment], max_expansions,
                                       deadline=deadline)
            result.expanded += attempt.expanded
            if attempt.plan is None:
                if not attempt.exhausted:
                    unproven = True
                failures.append((segment, attempt, begin))
                continue
            if not contains_in_order(attempt.plan, inner_of(segment)):
                disordered.append(segment)
            plan += attempt.plan
            if segment < len(observations):
                plan.append(observations[segment])
        if disordered:
            # Give the middle observation of each such segment a position. The
            # learned constraints name segments, so they do not carry over.
            current = list(boundaries)
            for segment in disordered:
                first = current[segment - 1] + 1 if segment else 0
                last = (current[segment] if segment < len(current)
                        else len(every_observation))
                boundaries.append((first + last) // 2)
            boundaries.sort()
            extra_rows, extra_binaries = [], []
            result.splits += len(disordered)
            result.sequencing_time += time.time() - sequencing_started
            continue
        if not failures:
            result.sequencing_time += time.time() - sequencing_started
            cost = sum(task.by_name[name].cost for name in plan)
            if incumbent is None or cost < incumbent[0]:
                incumbent = (cost, plan, 'segments')
            if result.lower_bound is not None and incumbent[0] <= result.lower_bound:
                return finish('solved')
            continue                # a solution of a solve cut short by its limit
        if repair and incumbent is None:
            fallback_started = time.time()
            repaired, expanded = repair_solution(task, observations, solution,
                                                 repair_expansions, deadline=deadline)
            result.expanded += expanded
            result.fallback_time += time.time() - fallback_started
            if repaired is not None and contains_in_order(repaired, every_observation):
                cost = sum(task.by_name[name].cost for name in repaired)
                if incumbent is None or cost < incumbent[0]:
                    incumbent = (cost, repaired, 'repair')
                if result.lower_bound is not None and incumbent[0] <= result.lower_bound:
                    return finish('solved')
        if fallback and not tried_fallback:
            tried_fallback = True
            fallback_started = time.time()
            summed = {}
            for segment_counts in solution.counts:
                for index, count in segment_counts.items():
                    name = task.operators[index].name
                    summed[name] = summed.get(name, 0) + count
            for name in observations:
                summed[name] = summed.get(name, 0) + 1
            ladder = sequence_with_fallback(task, summed, every_observation,
                                            max_expansions=fallback_expansions,
                                            deadline=deadline)
            result.expanded += ladder.expanded
            result.fallback_time += time.time() - fallback_started
            if ladder.plan is not None:
                cost = sum(task.by_name[name].cost for name in ladder.plan)
                if incumbent is None or cost < incumbent[0]:
                    incumbent = (cost, ladder.plan, 'ladder')
                if result.lower_bound is not None and incumbent[0] <= result.lower_bound:
                    return finish('solved')
        if not refine:
            return finish('segment-failed')
        if time.time() > deadline:
            return finish('time-limit')
        added = 0
        for segment, attempt, begin in failures:
            end = solution.states[segment]
            attempts = []
            if explain:
                attempts = explain_failure(task, begin, solution.counts[segment], end,
                                           limit=explanations, deadline=deadline)
            if not attempts and attempt.exhausted:
                # Name only the variables the failure can depend on.
                relevant = {var for var, (a, b) in enumerate(zip(begin, end)) if a != b}
                for operator in task.operators:
                    if solution.counts[segment].get(operator.index, 0) > 0:
                        relevant.update(var for var, _ in preconditions(operator))
                        relevant.update(var for _, var, _, _ in operator.effects)
                attempt = sequence_segment(task, begin, solution.counts[segment], end,
                                           max_expansions, variables=tuple(sorted(relevant)),
                                           deadline=deadline)
                if attempt.plan is None and attempt.exhausted:
                    attempts = [attempt]
            for number, attempt in enumerate(attempts):
                result.cuts += 1
                rows, binaries = conditional_cut(
                    '%d_%d_%d' % (result.iterations, segment, number), segment, attempt,
                    begin, end, observed_vars[segment])
                extra_rows += rows
                extra_binaries += binaries
                added += 1
                joint = 1
                for var in attempt.variables:
                    joint *= domain[var]
                size = joint * (len(observations) + 1) * (1 + sum(
                    1 for operator in task.operators
                    if any(var in attempt.variables for _, var, _, _ in operator.effects)))
                if (merge and 1 < len(attempt.variables) and joint <= merge_limit
                        and attempt.variables not in merges
                        and merged_size + size <= merge_budget * 20):
                    merges.append(attempt.variables)
                    merged_size += size
        result.sequencing_time += time.time() - sequencing_started
        result.merges = [list(m) for m in merges]
        if not added:
            return finish('segment-unproven' if unproven else 'segment-failed')
        if result.iterations >= max_iterations:
            return finish('iteration-limit')


def recognise_tolerant(task, observations, workdir, skip_penalty=2, time_limit=60.0,
                       max_selections=20, prevail_support='both', quick_share=0.15,
                       **options):
    """The cheapest plan when leaving an observation unexplained costs ``skip_penalty``.

    See ``tolerant_search`` for the method and the result. The prevail-support
    constraints make the program far larger on some tasks and are what closes
    the gap on others, and each variant is quick when it is the right one. With
    ``prevail_support='both'`` the program without them gets ``quick_share`` of
    the time first, and the full program the rest when that proves nothing;
    the better plan and the higher bound of the two are returned. When the
    full program ends early, the program without them gets the time left.
    """
    refine_share = options.pop('refine_share', 0)
    refine_merges = options.pop('refine_merges', 0)
    refine_prevail = options.pop('refine_prevail', False)
    if refine_share == 'auto':
        # Without prevail conditions the prevail-support constraints say
        # nothing, and the refinement of the selecting program has all that
        # the search over selections has: it then runs alone.
        if not any(operator.prevail for operator in task.operators):
            # A short search over selections first, for the plan it finds.
            started = time.time()
            block = options.get('block', 1)
            first = tolerant_search(task, observations, workdir, skip_penalty,
                                    max(2.0, quick_share * time_limit), max_selections,
                                    False, block=1 if block == 'auto' else block)
            if first.status in ('solved', 'infeasible'):
                return first
            second = refine_selection(task, observations, workdir, skip_penalty,
                                      max(2.0, time_limit - (time.time() - started)),
                                      prevail_support=False,
                                      landmarks=options.get('landmarks', False),
                                      incumbent=first.penalised_cost,
                                      most_merges=refine_merges or 4)
            if second.status in ('solved', 'infeasible'):
                return second
            return combined(first, second)
        refine_share = 0
    if refine_share:
        # The search over selections first, for a plan and what it proves, and
        # the refinement of the program with skippable observations for the
        # rest of the time, whose bound holds for all selections.
        started = time.time()
        landmarks = options.get('landmarks', False)
        if refine_share >= 1:
            return refine_selection(task, observations, workdir, skip_penalty, time_limit,
                                    prevail_support=refine_prevail, landmarks=landmarks,
                                    most_merges=refine_merges)
        first = recognise_tolerant(task, observations, workdir, skip_penalty,
                                   (1.0 - refine_share) * time_limit, max_selections,
                                   prevail_support, quick_share, **options)
        if first.status in ('solved', 'infeasible'):
            return first
        second = refine_selection(task, observations, workdir, skip_penalty,
                                  max(2.0, time_limit - (time.time() - started)),
                                  prevail_support=False, landmarks=landmarks,
                                  incumbent=first.penalised_cost, most_merges=refine_merges)
        if second.status in ('solved', 'infeasible'):
            return second
        return combined(first, second)
    if options.get('block') == 'auto':
        # One segment for each observation while that program is small enough
        # to build and solve, and coarse segments, refined as needed, beyond.
        size = len(task.operators) * (len(observations) + 1)
        options['block'] = 1 if size <= AUTO_BLOCK_SIZE else AUTO_BLOCK
    if options.get('static_merges') == 'probe':
        # Merge only when it raises the bound of the plain task. The merged
        # program proves more and is the one that returns nothing when it is
        # too large, so it gets half of the time and the plain one the rest.
        started = time.time()
        options['static_merges'] = 0
        chosen = probed_merges(task, workdir, most=options.pop('most_merges', None) or 3,
                               budget=0.05 * time_limit)
        if chosen:
            merged = recognise_tolerant(task, observations, workdir, skip_penalty,
                                        0.5 * time_limit, max_selections, prevail_support,
                                        quick_share, merges=chosen, **options)
            if merged.status in ('solved', 'infeasible'):
                return merged
            plain = recognise_tolerant(task, observations, workdir, skip_penalty,
                                       max(2.0, time_limit - (time.time() - started)),
                                       max_selections, prevail_support, quick_share, **options)
            if plain.status in ('solved', 'infeasible'):
                return plain
            return combined(plain, merged)
    if prevail_support != 'both':
        return tolerant_search(task, observations, workdir, skip_penalty, time_limit,
                               max_selections, prevail_support, **options)
    started = time.time()
    quick = tolerant_search(task, observations, workdir, skip_penalty,
                            max(2.0, quick_share * time_limit), max_selections,
                            False, **options)
    if quick.status in ('solved', 'infeasible'):
        return quick
    full = tolerant_search(task, observations, workdir, skip_penalty,
                           max(2.0, time_limit - (time.time() - started)),
                           max_selections, True, fallback=False, **options)
    if full.status in ('solved', 'infeasible'):
        return full
    best = combined(quick, full)
    remaining = time_limit - (time.time() - started)
    if remaining > 0.1 * time_limit:
        # The full program ended early, which it does when it is too large to
        # select anything in its share of the time: the program without
        # prevail support gets what is left.
        rest = tolerant_search(task, observations, workdir, skip_penalty, remaining,
                               max_selections, False, **options)
        if rest.status in ('solved', 'infeasible'):
            return rest
        best = combined(best, rest)
    return best


def refine_selection(task, observations, workdir, skip_penalty=2, time_limit=60.0,
                     prevail_support=True, max_expansions=20000, max_iterations=500,
                     explanations=1, landmarks=False, incumbent=None,
                     merge_limit=300, most_merges=0, ladder_expansions=20000):
    """Refine the program with skippable observations itself.

    Every observation ends a segment, kept or not, and a skipped one changes
    nothing. The segments of each solution are sequenced, and a segment that
    provably does not sequence is excluded by a constraint on that segment
    alone, which holds whatever observations are kept: only when the
    observation before the segment changes from kept to skipped, or back, does
    the constraint let go. So what one choice of observations teaches serves
    all the others, and the bound of the program rises over all choices at
    once. The first solution whose segments all sequence is an optimal plan
    when its solve was.
    With ``incumbent``, the total of a plan already known, the search
    stops when its bound reaches that total.
    Up to ``most_merges`` sets of variables that explain a failure, of at
    most ``merge_limit`` joint values, are merged as in ``recognise``.
    """
    started = time.time()
    deadline = started + time_limit
    result = SegmentedResult(status='time-limit', skipped=[])
    everything = list(range(len(observations)))
    extra_rows, extra_binaries = [], []
    if landmarks:
        extra_rows += landmark_rows(lmcut_landmarks(task), len(observations) + 1, [
            (task.by_name[name].index, 'k%d' % index)
            for index, name in enumerate(observations)])
    effects_of = [{var for _, var, _, _ in task.by_name[name].effects} for name in observations]
    merges = []
    domain = [len(names) for names in task.fact_names]
    while result.iterations < max_iterations:
        result.iterations += 1
        try:
            program = build_program(task, observations, max_skipped=len(observations),
                                    skip_penalty=skip_penalty, extra_rows=extra_rows,
                                    merges=merges,
                                    prevail_support=prevail_support, deadline=deadline)
        except OutOfTime:
            break
        if extra_binaries:
            lines = [' ' + ' '.join(extra_binaries[position:position + 8])
                     for position in range(0, len(extra_binaries), 8)]
            program.text = program.text.replace(
                '\nGenerals\n', '\n' + '\n'.join(lines) + '\nGenerals\n', 1)
        remaining = deadline - time.time()
        if remaining <= 1.0:
            break
        solution = solve_program(program, task, workdir, name='refined', deadline=deadline,
                                 time_limit=remaining)
        result.solves += 1
        if solution.status == 'infeasible':
            result.status = 'infeasible'
            break
        if solution.bound is not None:
            bound = math.ceil(solution.bound - 1e-6) + program.observation_cost
            if result.lower_bound is None or bound > result.lower_bound:
                result.lower_bound = bound
            if incumbent is not None and result.lower_bound >= incumbent:
                break
        if solution.counts is None:
            break
        kept = set(solution.kept)
        plan, failures = [], []
        for segment in range(program.num_segments):
            begin = task.init if segment == 0 else solution.states[segment - 1]
            if segment and segment - 1 in kept:
                begin = task.by_name[observations[segment - 1]].apply(begin)
            attempt = sequence_segment(task, begin, solution.counts[segment],
                                       solution.states[segment], max_expansions,
                                       deadline=deadline)
            result.expanded += attempt.expanded
            if attempt.plan is None:
                failures.append((segment, attempt, begin))
                continue
            plan += attempt.plan
            if segment < len(observations) and segment in kept:
                plan.append(observations[segment])
        if not failures:
            result.plan = plan
            result.cost = sum(task.by_name[name].cost for name in plan)
            result.skipped = [index for index in everything if index not in kept]
            result.penalised_cost = result.cost + skip_penalty * len(result.skipped)
            result.source = 'segments'
            proven = (solution.status == 'optimal' or (
                result.lower_bound is not None and result.penalised_cost <= result.lower_bound))
            result.status = 'solved' if proven else 'incumbent'
            if proven:
                result.lower_bound = result.penalised_cost
            break
        # The counts of the solution, in any order that contains the kept
        # observations, may still give a plan to keep.
        summed = {}
        for segment_counts in solution.counts:
            for index, count in segment_counts.items():
                name = task.operators[index].name
                summed[name] = summed.get(name, 0) + count
        chosen = [observations[index] for index in sorted(kept)]
        for name in chosen:
            summed[name] = summed.get(name, 0) + 1
        ladder = sequence_with_fallback(task, summed, chosen, max_expansions=ladder_expansions,
                                        deadline=deadline)
        result.expanded += ladder.expanded
        if ladder.plan is not None and contains_in_order(ladder.plan, chosen):
            cost = sum(task.by_name[name].cost for name in ladder.plan)
            total = cost + skip_penalty * (len(observations) - len(chosen))
            if result.penalised_cost is None or total < result.penalised_cost:
                result.plan, result.cost, result.penalised_cost = ladder.plan, cost, total
                result.skipped = [index for index in everything if index not in kept]
                result.source = 'ladder'
        best = min(total for total in (incumbent, result.penalised_cost) if total is not None) \
            if (incumbent is not None or result.penalised_cost is not None) else None
        if best is not None and result.lower_bound is not None and result.lower_bound >= best:
            break
        added = 0
        for segment, attempt, begin in failures:
            end = solution.states[segment]
            attempts = explain_failure(task, begin, solution.counts[segment], end,
                                       limit=explanations, deadline=deadline)
            if not attempts and attempt.exhausted:
                attempts = [attempt] if attempt.variables is not None else []
            observed, otherwise = set(), None
            if segment:
                # The constraint is for this observation as it is in the solution.
                name = 'k%d' % (segment - 1)
                if segment - 1 in kept:
                    observed = effects_of[segment - 1]
                    otherwise = Expression({name: -1}, constant=1)
                else:
                    otherwise = Expression({name: 1})
            for number, failed in enumerate(attempts):
                rows, binaries = conditional_cut(
                    'r%d_%d_%d' % (result.iterations, segment, number), segment, failed,
                    begin, end, observed, otherwise)
                extra_rows += rows
                extra_binaries += binaries
                added += 1
                joint = 1
                for var in failed.variables:
                    joint *= domain[var]
                if (1 < len(failed.variables) and joint <= merge_limit
                        and len(merges) < most_merges
                        and tuple(failed.variables) not in merges):
                    merges.append(tuple(failed.variables))
        result.merges = [list(m) for m in merges]
        result.cuts += added
        if not added:
            result.status = 'segment-unproven'
            break
    if result.plan is not None and result.status != 'solved':
        proven = result.lower_bound is not None and result.penalised_cost <= result.lower_bound
        result.status = 'solved' if proven else 'incumbent'
    return result


def combined(first, second):
    """The better plan and the higher bound of two unfinished searches."""
    best = (first if second.penalised_cost is None or (
        first.penalised_cost is not None and first.penalised_cost < second.penalised_cost)
        else second)
    bounds = [bound for bound in (first.lower_bound, second.lower_bound) if bound is not None]
    best.lower_bound = max(bounds) if bounds else None
    best.selections = first.selections + second.selections
    if (best.penalised_cost is not None and best.lower_bound is not None
            and best.penalised_cost <= best.lower_bound):
        best.status = 'solved'
    return best


def tolerant_search(task, observations, workdir, skip_penalty=2, time_limit=60.0,
                    max_selections=20, prevail_support=True, block=1, **options):
    """One search for the cheapest plan with skippable observations.

    One solve of the segmented program with skippable observations selects the
    observations to keep and bounds the total (the cost of the plan plus the
    penalties) from below; ``recognise`` then looks for the cheapest plan that
    contains exactly those, in order. When the total of that plan is above the
    bound, the selection is excluded and another one is made, until the bound
    reaches the best total found, the time runs out, or ``max_selections``
    selections were tried.

    ``skipped`` in the result lists the indices of the observations left
    unexplained, ``penalised_cost`` is the total and ``lower_bound`` bounds
    that total. The status is 'solved' when the total is proven minimal over
    all selections and 'incumbent' for a plan without that proof.
    """
    started = time.time()
    excluded = []
    cost_cuts = []
    tried = set()
    best = None                     # (total, result)
    lower_bound = None
    exact = True                    # every excluded selection was settled exactly
    status = 'time-limit'
    selections = 0
    everything = list(range(len(observations)))
    # With block above one only every block-th observation ends a segment of
    # the selecting program; see recognise.
    positions = [index for index in everything if block <= 1 or index % block == block - 1]
    inner = [(sum(1 for position in positions if position < index), index, observations[index])
             for index in everything if index not in set(positions)]
    # With static_merges, merged variables strengthen the selecting program as
    # they do the others, and the ones a search learns serve the later ones.
    merges = [tuple(m) for m in options.pop('merges', ())]
    static_merges = options.pop('static_merges', 0)
    most_merges = options.pop('most_merges', None)
    # Without ``fallback`` the search ends when a solve selects nothing in
    # time, and leaves the rest of the time to the caller.
    fallback = options.pop('fallback', True)
    if static_merges:
        merges += [pair for pair in coupled_pairs(task, static_merges, most_merges)
                   if pair not in merges]
    landmarks = lmcut_landmarks(task) if options.pop('landmarks', False) else []
    options['landmarks'] = landmarks
    landmark_text = landmark_rows(landmarks, len(positions) + 1, [
        (task.by_name[observations[index]].index, 'k%d' % index) for index in positions])
    while selections < max_selections:
        remaining = time_limit - (time.time() - started)
        if remaining <= 1.0:
            break
        try:
            program = build_program(task, [observations[index] for index in positions],
                                    positions=positions, inner=inner, merges=merges,
                                    max_skipped=len(observations),
                                    skip_penalty=skip_penalty,
                                    extra_rows=excluded + landmark_text,
                                    prevail_support=prevail_support,
                                    deadline=started + time_limit, cost_cuts=cost_cuts)
        except OutOfTime:
            break
        choice = solve_program(program, task, workdir, name='selection',
                               deadline=started + time_limit,
                               time_limit=max(1.0, min(remaining / 3.0, time_limit / 4.0)))
        selections += 1
        if choice.status == 'infeasible':
            # No selection is left: the best one found, if any, is optimal.
            status = 'solved' if exact and best is not None else 'infeasible'
            if exact and best is not None:
                lower_bound = best[0]
            break
        if exact and choice.bound is not None:
            bound = math.ceil(choice.bound - 1e-6) + program.observation_cost
            lower_bound = bound if lower_bound is None else max(lower_bound, bound)
            if best is not None and lower_bound >= best[0]:
                status = 'solved'
                break
        if choice.counts is None:
            if best is not None or not fallback:
                break
            kept = []               # no selection in time: fall back to no observations
        else:
            kept = choice.kept
        remaining = time_limit - (time.time() - started)
        result = recognise(task, [observations[index] for index in kept], workdir,
                           time_limit=max(1.0, remaining / 2.0), block=block,
                           prevail_support=prevail_support, merges=merges, **options)
        if static_merges:
            merges += [tuple(m) for m in result.merges or () if tuple(m) not in merges]
        result.skipped = [index for index in everything if index not in set(kept)]
        if result.plan is not None:
            total = result.cost + skip_penalty * len(result.skipped)
            if best is None or total < best[0]:
                best = (total, result)
            if exact and lower_bound is not None and best[0] <= lower_bound:
                status = 'solved'
                break
        if choice.counts is None:
            break
        # What this selection taught: a plan that contains these observations
        # is at least this expensive, whatever else it contains.
        if result.status == 'infeasible':
            excluded.append(format_row('x%d' % selections,
                                       Expression({'k%d' % index: 1 for index in kept}),
                                       '<=', len(kept) - 1))
        elif result.lower_bound is not None:
            cost_cuts.append((list(kept), int(math.ceil(result.lower_bound - 1e-6))))
        if result.status not in ('solved', 'infeasible'):
            if tuple(kept) in tried:
                break               # the same selection again, and still unsettled
            tried.add(tuple(kept))
    if best is None:
        return SegmentedResult(status=status, lower_bound=lower_bound,
                               selections=selections, skipped=[])
    total, result = best
    result.penalised_cost = total
    # The bound of the last solve holds for the selections not yet excluded,
    # so the bound over all of them is no higher than the best total found.
    result.lower_bound = lower_bound if lower_bound is None else min(lower_bound, total)
    result.selections = selections
    result.status = 'solved' if status == 'solved' else 'incumbent'
    return result
