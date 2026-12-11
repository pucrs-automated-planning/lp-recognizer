#!/usr/bin/env python3
"""Sequence LP operator counts into a valid, observation-respecting plan.

The operator-counting heuristic returns a *multiset* of operators: how often
each operator appears in some solution of the LP. Operator-counting constraints
are necessary but not sufficient, so a count vector need not be sequenceable
into an executable plan -- the classic failure is a disconnected cycle in the
state-equation flow. Validity therefore comes from this search, not from the LP.

We search over triples (state, observation_pointer, remaining_budget):

* applicable actions are those with budget left whose preconditions hold in
  ``state``;
* applying the action at ``observations[pointer]`` may advance the pointer. We
  branch on advancing so that a repeated action can serve either as the
  observation or as an ordinary step;
* a state is a goal when the SAS+ goal holds *and* the pointer has consumed
  every observation.

Order-consistency is thus enforced by construction in the search state. Nothing
is added to the domain and no compilation is involved.

When the counts do not sequence we relax them in rungs, reporting which rung
produced the plan so that callers can tell an LP-derived plan from a fallback.
"""

import heapq
import itertools
import math
import time
from dataclasses import dataclass

# Rungs of the relaxation ladder, in the order they are tried.
EXACT_COUNTS = 0
COUNTS_PLUS_ONE = 1
SUPPORT_UNBOUNDED = 2
ALL_OPERATORS = 3

RUNG_NAMES = {
    EXACT_COUNTS: "exact-counts",
    COUNTS_PLUS_ONE: "counts+1",
    SUPPORT_UNBOUNDED: "support-unbounded",
    ALL_OPERATORS: "all-operators",
}

# Weight on the goal-distance estimate. The search is deliberately greedy: any
# valid plan is acceptable, and h_c already certifies optimality when it is met.
HEURISTIC_WEIGHT = 3

# Priority penalty per applied operator the LP did not select. It only matters
# on the last rung, where it is the one way the counts still steer the search.
OFF_SUPPORT_PENALTY = 2

# The LP solver reports integer counts as floats, e.g. 0.9999999.
COUNT_TOLERANCE = 1e-6


@dataclass
class SequencingResult:
    plan: list                  # list of operator names, or None on failure
    rung: int
    expanded: int
    generated: int

    @property
    def rung_name(self):
        return RUNG_NAMES[self.rung]


def support_counts(task, counts):
    """Map operator index to its count, for operators the LP selected.

    Counts are rounded up: without MIP they may be fractional, and an operator
    selected 0.4 times must still be available once.
    """
    support = {}
    for name, count in counts.items():
        operator = task.by_name.get(name)
        if operator is not None and count > COUNT_TOLERANCE:
            support[operator.index] = int(math.ceil(count - COUNT_TOLERANCE))
    return support


def budget_and_action_set(task, counts, rung):
    """Return (budget, allowed_operator_indexes) for a rung of the ladder.

    A budget of None means operators may be applied without limit.
    """
    support = support_counts(task, counts)
    if rung == EXACT_COUNTS:
        return support, set(support)
    if rung == COUNTS_PLUS_ONE:
        return {i: c + 1 for i, c in support.items()}, set(support)
    if rung == SUPPORT_UNBOUNDED:
        return None, set(support)
    return None, set(op.index for op in task.operators)


def sequence(task, counts, observations, rung, max_expansions=200000,
             greedy_match=False, deadline=None):
    """Best-first search for a valid plan explaining the observations in order.

    ``observations`` are SAS+ operator names; unmappable observations must be
    filtered out by the caller, mirroring the heuristic's own pruning.
    """
    limits, allowed = budget_and_action_set(task, counts, rung)
    operators = [op for op in task.operators if op.index in allowed]
    in_support = set(support_counts(task, counts))
    num_observations = len(observations)

    def estimate(state, pointer):
        return task.unsatisfied_goals(state) + (num_observations - pointer)

    # The budget is a tuple aligned with `operators`, or None when unbounded.
    budget = (tuple(limits[op.index] for op in operators)
              if limits is not None else None)
    initial = (task.init, 0, budget)
    best_cost = {initial: 0}
    parent = {initial: None}
    tie = itertools.count()         # keeps the heap from comparing nodes
    queue = [(HEURISTIC_WEIGHT * estimate(task.init, 0), next(tie), 0, 0, initial)]
    expanded = generated = 0

    while queue and expanded < max_expansions:
        _, _, cost, off_support, node = heapq.heappop(queue)
        if best_cost[node] < cost:
            continue
        state, pointer, budget = node
        expanded += 1
        if deadline is not None and expanded % 64 == 0 and time.time() > deadline:
            break
        if pointer == num_observations and task.goal_reached(state):
            return SequencingResult(extract_path(parent, node), rung,
                                    expanded, generated)

        for slot, operator in enumerate(operators):
            if budget is not None and budget[slot] <= 0:
                continue
            if not operator.applicable(state):
                continue
            successor = operator.apply(state)
            if budget is None:
                successor_budget = None
            else:
                successor_budget = (budget[:slot] + (budget[slot] - 1,)
                                    + budget[slot + 1:])
            successor_cost = cost + operator.cost
            successor_off = off_support + (operator.index not in in_support)

            explains = (pointer < num_observations
                        and operator.name == observations[pointer])
            if explains:
                pointers = [pointer + 1] if greedy_match else [pointer + 1, pointer]
            else:
                pointers = [pointer]

            for next_pointer in pointers:
                successor_node = (successor, next_pointer, successor_budget)
                if best_cost.get(successor_node, math.inf) <= successor_cost:
                    continue
                best_cost[successor_node] = successor_cost
                parent[successor_node] = (node, operator.name)
                generated += 1
                priority = (successor_cost
                            + HEURISTIC_WEIGHT * estimate(successor, next_pointer)
                            + OFF_SUPPORT_PENALTY * successor_off)
                heapq.heappush(queue, (priority, next(tie), successor_cost,
                                       successor_off, successor_node))

    return SequencingResult(None, rung, expanded, generated)


def extract_path(parent, node):
    plan = []
    while parent[node] is not None:
        node, name = parent[node]
        plan.append(name)
    plan.reverse()
    return plan


def sequence_with_fallback(task, counts, observations,
                           max_rung=ALL_OPERATORS, **kwargs):
    """Try each rung of the relaxation ladder until one yields a plan."""
    expanded = generated = 0
    for rung in range(EXACT_COUNTS, max_rung + 1):
        result = sequence(task, counts, observations, rung, **kwargs)
        expanded += result.expanded
        generated += result.generated
        if result.plan is not None:
            break
        if kwargs.get('deadline') is not None and time.time() > kwargs['deadline']:
            break
    return SequencingResult(result.plan, result.rung, expanded, generated)
