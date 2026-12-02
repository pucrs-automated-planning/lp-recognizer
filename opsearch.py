#!/usr/bin/env python3
"""Sequence operator counts under ordered observations, repairing them on failure.

This adapts OpSearch (Kaizer, Pereira, and Ritt 2020) to plan recognition. The
count vector of the observation-constrained integer program is the *master*
solution; a state-space search over

    (state, observation pointer, remaining count of each operator)

is the *subproblem*. When the search fails, the nodes it expanded say which
operators were applicable but had no count left. At least one of them needs a
higher count, which is a generalized landmark constraint

    [Y_o1 >= C(o1) + 1] + ... + [Y_on >= C(on) + 1] >= 1

that the master problem must satisfy next. The observation pointer is part of
the search node, so the constraint already accounts for the order of the
observations: an operator is blocked where the *complying* prefixes got stuck.

A constraint is *admissible* (no complying plan violates it) when the search
exhausted the space and every expanded node contributes its blocked operators.
Recognition does not need an optimal plan, which allows three shortcuts:

* the search is greedy and bounded, so a failure is cheap;
* a constraint may use only the most promising expanded nodes (``focus``),
  which makes it shorter and stronger, at the price of admissibility;
* the counts may be repaired directly (``repair='local'``), raising the count
  of the blocked operators without solving the integer program again.

While every constraint added so far is admissible and the master problem is
solved to optimality, its objective value stays a lower bound on the cost of
any complying plan, so a plan that meets it is certified optimal.
"""

import heapq
import itertools
import time
from dataclasses import dataclass, field


# Named settings of repair_and_sequence. 'full' is the faithful adaptation and
# the only one that keeps the lower bound valid; the others trade it for speed.
REPAIR_STRATEGIES = {
    'full': dict(repair='ip', focus=None, gap=0.0),
    'focused': dict(repair='ip', focus=5, per_node=True, gap=0.1),
    'first': dict(repair='ip', focus=5, per_node=True, first=True),
    'local': dict(repair='local', focus=5),
}


@dataclass
class Attempt:
    """Outcome of one sequencing attempt."""

    plan: list              # operator names, or None
    expanded: int
    generated: int
    exhausted: bool         # the search space was emptied (not cut by the limit)
    blocked: list           # per constraint: {operator index: count it needs}
    covers_all: bool        # blocked operators were collected from every node
    best_estimate: int = 0  # lowest estimate among the expanded nodes


@dataclass
class RepairResult:
    plan: list = None
    iterations: int = 0     # sequencing attempts
    master_solves: int = 0
    expanded: int = 0
    generated: int = 0
    counts_total: int = 0   # size of the count vector that was sequenced
    lower_bound: float = None
    bound_is_valid: bool = True
    reason: str = ''
    constraint_sizes: list = field(default_factory=list)
    sequencing_time: float = 0.0
    master_time: float = 0.0


def sequence_counts(task, counts, observations, max_expansions=20000,
                    focus=None, per_node=False, collect_limit=2000):
    """Greedy best-first search for a complying plan within ``counts``.

    ``counts`` maps operator index to the number of times it may be applied.
    On failure, ``blocked`` holds the operators that were applicable in one of
    the ``focus`` most promising expanded nodes (all of them when ``focus`` is
    None, up to ``collect_limit``) with no count left, as one set, or as one
    set per node with ``per_node``.
    """
    operators = [op for op in task.operators if counts.get(op.index, 0) > 0]
    slot_of = {op.index: slot for slot, op in enumerate(operators)}
    num_observations = len(observations)

    def estimate(state, pointer):
        return task.unsatisfied_goals(state) + (num_observations - pointer)

    budget = tuple(counts[op.index] for op in operators)
    initial = (task.init, 0, budget)
    parent = {initial: None}
    tie = itertools.count()
    # Fewer remaining counts first: among equally promising nodes prefer the
    # deepest one, which makes the search behave like a guided depth-first one.
    queue = [(estimate(task.init, 0), sum(budget), next(tie), initial)]
    expanded_nodes = []
    expanded = generated = 0

    while queue and expanded < max_expansions:
        value, remaining, _, node = heapq.heappop(queue)
        state, pointer, budget = node
        expanded += 1
        if pointer == num_observations and task.goal_reached(state):
            plan = []
            while parent[node] is not None:
                node, name = parent[node]
                plan.append(name)
            plan.reverse()
            return Attempt(plan, expanded, generated, False, [], False)
        expanded_nodes.append((value, remaining, expanded, node))

        for slot, operator in enumerate(operators):
            if budget[slot] <= 0 or not operator.applicable(state):
                continue
            successor = operator.apply(state)
            successor_budget = budget[:slot] + (budget[slot] - 1,) + budget[slot + 1:]
            pointers = [pointer]
            if pointer < num_observations and operator.name == observations[pointer]:
                # The operator may explain the observation or be an ordinary step.
                pointers = [pointer + 1, pointer]
            for next_pointer in pointers:
                successor_node = (successor, next_pointer, successor_budget)
                if successor_node in parent:
                    continue
                parent[successor_node] = (node, operator.name)
                generated += 1
                heapq.heappush(queue, (estimate(successor, next_pointer),
                                       remaining - 1, next(tie), successor_node))

    exhausted = not queue
    limit = collect_limit if focus is None else focus
    covers_all = len(expanded_nodes) <= limit
    chosen = (expanded_nodes if covers_all
              else heapq.nsmallest(limit, expanded_nodes))
    # One set of blocked operators for all nodes (a single disjunction), or one
    # per node when ``per_node`` asks for a separate constraint for each.
    groups = [[entry] for entry in chosen] if per_node else [chosen]
    blocked = []
    for group in groups:
        needed = {}
        seen_states = set()
        for _, _, _, (state, _, budget) in group:
            first_visit = state not in seen_states
            seen_states.add(state)
            for operator in task.operators:
                if operator.index in needed:
                    continue
                slot = slot_of.get(operator.index)
                if slot is None:
                    # No count at all: blocked in every node with this state.
                    if first_visit and operator.applicable(state):
                        needed[operator.index] = 1
                elif budget[slot] <= 0 and operator.applicable(state):
                    needed[operator.index] = counts[operator.index] + 1
        if needed and needed not in blocked:
            blocked.append(needed)
    best = min(expanded_nodes)[0] if expanded_nodes else 0
    return Attempt(None, expanded, generated, exhausted, blocked,
                   covers_all and focus is None, best)


def repair_and_sequence(task, counts, observations, master=None, repair='ip',
                        focus=None, per_node=False, gap=0.0,
                        max_expansions=20000, max_iterations=500,
                        time_limit=60.0, lower_bound=None,
                        master_time_limit=30.0, first=False):
    """Sequence ``counts``; on failure repair them and try again.

    ``repair`` is 'ip' (add the learned constraints to ``master`` and solve it
    again) or 'local' (raise the count of every blocked operator by one). With
    a ``focus``, the number of nodes that contribute blocked operators doubles
    whenever an attempt gets no closer to the goal than the previous one. With
    ``first`` the master problem returns the first integer solution it finds.
    """
    result = RepairResult(lower_bound=lower_bound)
    counts = dict(counts)
    started = time.time()
    previous_best = None
    while True:
        attempt_started = time.time()
        attempt = sequence_counts(task, counts, observations,
                                  max_expansions=max_expansions, focus=focus,
                                  per_node=per_node)
        result.sequencing_time += time.time() - attempt_started
        result.iterations += 1
        result.expanded += attempt.expanded
        result.generated += attempt.generated
        result.counts_total = sum(counts.values())
        admissible = attempt.exhausted and attempt.covers_all
        if attempt.plan is not None:
            result.plan = attempt.plan
            result.reason = 'solved'
            break
        if not attempt.blocked:
            # Nothing applicable is missing anywhere: no complying plan exists.
            result.reason = 'no-solution' if admissible else 'no-blocked-operator'
            break
        if result.iterations >= max_iterations:
            result.reason = 'iteration-limit'
            break
        if time.time() - started > time_limit:
            result.reason = 'time-limit'
            break
        if focus is not None:
            if previous_best is not None and attempt.best_estimate >= previous_best:
                focus *= 2
            previous_best = attempt.best_estimate

        result.constraint_sizes.append(sum(len(b) for b in attempt.blocked))
        if repair == 'local':
            result.bound_is_valid = False
            for needed in attempt.blocked:
                counts.update(needed)
            continue

        solve_started = time.time()
        remaining = max(1.0, time_limit - (solve_started - started))
        mark = master.mark()
        for needed in attempt.blocked:
            master.add_constraint(list(needed.items()))
        counts, objective, optimal = master.solve(
            time_limit=min(master_time_limit, remaining), gap=gap,
                first=first)
        result.master_solves += 1
        if (counts is None and master.last_status == 'infeasible'
                and len(attempt.blocked) > 1):
            # One constraint per node can ask for more than any plan provides.
            # Their union as a single disjunction is weaker and always safer.
            master.rollback(mark)
            union = {}
            for needed in attempt.blocked:
                for operator, bound in needed.items():
                    union[operator] = min(bound, union.get(operator, bound))
            master.add_constraint(list(union.items()))
            remaining = max(1.0, time_limit - (time.time() - started))
            counts, objective, optimal = master.solve(
                time_limit=min(master_time_limit, remaining), gap=gap,
                first=first)
            result.master_solves += 1
        result.master_time += time.time() - solve_started
        if counts is None:
            if master.last_status != 'infeasible':
                # The solver ran out of time; this proves nothing.
                result.reason = 'time-limit'
            elif admissible and result.bound_is_valid:
                result.reason = 'no-solution'
            else:
                result.reason = 'master-infeasible'
            break
        if admissible and optimal and not first and result.bound_is_valid:
            result.lower_bound = objective
        else:
            result.bound_is_valid = False
    return result
