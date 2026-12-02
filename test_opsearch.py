#!/usr/bin/env python3

import os
import tempfile
import unittest

from master_problem import LP_FILE, MasterProblem, find_cplex
from opsearch import repair_and_sequence, sequence_counts
from sas_task import Operator, SASTask
from test_plan_extraction import chain_task


class TestSequenceCounts(unittest.TestCase):

    def test_sequenceable_counts(self):
        task = chain_task(4)
        attempt = sequence_counts(task, {0: 1, 1: 1, 2: 1, 3: 1}, ["o1", "o3"])
        self.assertEqual(attempt.plan, ["o0", "o1", "o2", "o3"])

    def test_failure_reports_the_blocked_operator(self):
        # o2 has no count; it becomes applicable after o0 and o1.
        task = chain_task(4)
        attempt = sequence_counts(task, {0: 1, 1: 1, 3: 1}, [])
        self.assertIsNone(attempt.plan)
        self.assertTrue(attempt.exhausted)
        self.assertTrue(attempt.covers_all)
        self.assertEqual(attempt.blocked, [{2: 1}])

    def test_blocked_operator_needs_one_more_than_its_count(self):
        # "inc" is always applicable and observed twice, but has a single count.
        operators = [Operator("inc", [], [([], 0, -1, 1)], 1, 0),
                     Operator("fin", [(0, 1)], [([], 1, 0, 1)], 1, 1)]
        task = SASTask(["v0", "v1"], [["false", "true"]] * 2, (0, 0),
                       [(1, 1)], operators)
        attempt = sequence_counts(task, {0: 1, 1: 1}, ["inc", "inc"])
        self.assertIsNone(attempt.plan)
        self.assertEqual(attempt.blocked, [{0: 2}])

    def test_focus_gives_up_admissibility(self):
        task = chain_task(4)
        attempt = sequence_counts(task, {0: 1, 1: 1, 3: 1}, [], focus=1)
        self.assertFalse(attempt.covers_all)

    def test_observation_order_is_enforced(self):
        task = chain_task(3)
        attempt = sequence_counts(task, {0: 1, 1: 1, 2: 1}, ["o1", "o0"])
        self.assertIsNone(attempt.plan)


class TestLocalRepair(unittest.TestCase):

    def test_local_repair_adds_the_missing_operator(self):
        task = chain_task(4)
        result = repair_and_sequence(task, {0: 1, 1: 1, 3: 1}, [], repair='local')
        self.assertEqual(result.plan, ["o0", "o1", "o2", "o3"])
        self.assertEqual(result.iterations, 2)
        self.assertFalse(result.bound_is_valid)

    def test_no_solution_is_detected(self):
        # Nothing is blocked and the space is exhausted: the order of the
        # observations cannot be met by any plan.
        task = chain_task(2)
        result = repair_and_sequence(task, {0: 1, 1: 1}, ["o1", "o0"],
                                     repair='local')
        self.assertIsNone(result.plan)


LP_TEXT = """Minimize
 obj1: x1 + x2 + x3 + x4
Subject To
 c1: x1 >= 1
 c2: x4 >= 1
Bounds
 x1 >= 0
Generals
 x1 x2 x3 x4
End
"""


@unittest.skipUnless(find_cplex(), "the CPLEX interactive optimizer is required")
class TestMasterProblem(unittest.TestCase):

    def setUp(self):
        self.workdir = tempfile.mkdtemp()
        with open(os.path.join(self.workdir, LP_FILE), 'w') as out:
            out.write(LP_TEXT)

    def test_solve_and_add_constraints(self):
        master = MasterProblem(self.workdir, 4)
        counts, objective, optimal = master.solve()
        self.assertEqual((counts, objective, optimal), ({0: 1, 3: 1}, 2.0, True))
        master.add_constraint([(1, 1), (2, 2)])
        counts, objective, _ = master.solve()
        self.assertEqual((counts, objective), ({0: 1, 1: 1, 3: 1}, 3.0))
        mark = master.mark()
        master.add_constraint([(2, 1)])
        self.assertEqual(master.solve()[1], 4.0)
        master.rollback(mark)
        self.assertEqual(master.solve()[1], 3.0)

    def test_repair_loop_with_the_master_problem(self):
        # The program only asks for o0 and o3; the search learns o1, then o2.
        task = chain_task(4)
        master = MasterProblem(self.workdir, 4)
        counts, objective, _ = master.solve()
        result = repair_and_sequence(task, counts, [], master=master,
                                     lower_bound=objective)
        self.assertEqual(result.plan, ["o0", "o1", "o2", "o3"])
        self.assertEqual(result.master_solves, 2)
        self.assertEqual(result.lower_bound, 4.0)
        self.assertTrue(result.bound_is_valid)


if __name__ == '__main__':
    unittest.main()
