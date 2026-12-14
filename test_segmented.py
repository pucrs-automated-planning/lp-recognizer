#!/usr/bin/env python3

import tempfile
import unittest

import segmented

from master_problem import find_cplex
from sas_task import Operator, SASTask
from segmented import (build_program, conditional_cut, contains_in_order, explain_failure,
                       recognise, recognise_tolerant, sequence_segment, shorten)
from test_plan_extraction import chain_task


def fuel_task():
    """A plane flies A -> B -> C and burns one unit of fuel per flight.

    The cheap operators are flow-feasible on each variable alone but need the
    opposite order on location and on fuel, so they do not sequence.
    """
    def fly(name, origin, destination, before, after, cost, index):
        return Operator(name, [], [([], 0, origin, destination),
                                   ([], 1, before, after)], cost, index)
    operators = [fly("ab-full", 0, 1, 0, 1, 2, 0), fly("bc-half", 1, 2, 1, 2, 2, 1),
                 fly("ab-half", 0, 1, 1, 2, 1, 2), fly("bc-full", 1, 2, 0, 1, 1, 3)]
    return SASTask(["location", "fuel"], [["a", "b", "c"], ["2", "1", "0"]],
                   (0, 0), [(0, 2)], operators)


class TestSegment(unittest.TestCase):

    def test_segment_is_sequenced_towards_a_complete_state(self):
        task = chain_task(3)
        attempt = sequence_segment(task, task.init, {0: 1, 1: 1}, (1, 1, 0))
        self.assertEqual(attempt.plan, ["o0", "o1"])

    def test_failure_is_explained_by_the_two_variables(self):
        task = fuel_task()
        counts = {2: 1, 3: 1}
        attempt = sequence_segment(task, task.init, counts, (2, 2))
        self.assertIsNone(attempt.plan)
        self.assertTrue(attempt.exhausted)
        explanations = explain_failure(task, task.init, counts, (2, 2))
        self.assertEqual(explanations[0].variables, (0, 1))

    def test_single_variables_do_not_explain_it(self):
        task = fuel_task()
        for variables in ((0,), (1,)):
            attempt = sequence_segment(task, task.init, {2: 1, 3: 1}, (2, 2),
                                       variables=variables)
            self.assertIsNotNone(attempt.plan)

    def test_cut_names_blocked_operators_and_the_end_state(self):
        task = fuel_task()
        attempt = explain_failure(task, task.init, {2: 1, 3: 1}, (2, 2))[0]
        rows, binaries = conditional_cut('t', 0, attempt, task.init, (2, 2), set())
        self.assertEqual(sorted(attempt.blocked), [0])       # only ab-full applies
        self.assertEqual(binaries, ['ct_0'])
        self.assertIn('s0_0_2', rows[-1])
        self.assertIn('s0_1_2', rows[-1])


class TestShorten(unittest.TestCase):

    def toggle_task(self):
        operators = [Operator("on", [], [([], 0, 0, 1)], 1, 0),
                     Operator("off", [], [([], 0, 1, 0)], 1, 1),
                     Operator("go", [(0, 1)], [([], 1, 0, 1)], 1, 2)]
        return SASTask(["switch", "done"], [["0", "1"]] * 2, (0, 0), [(1, 1)], operators)

    def test_loop_without_observations_is_cut(self):
        task = self.toggle_task()
        self.assertEqual(shorten(task, ["on", "off", "on", "go"], []), ["on", "go"])

    def test_loop_with_an_observation_is_kept(self):
        task = self.toggle_task()
        plan = ["on", "off", "on", "go"]
        self.assertEqual(shorten(task, plan, ["off"]), plan)


class TestProgram(unittest.TestCase):

    def test_one_segment_more_than_observations(self):
        task = chain_task(4)
        program = build_program(task, ["o1", "o3"])
        self.assertEqual(program.num_segments, 3)
        self.assertEqual(program.observation_cost, 2)
        self.assertIn('y2_0', program.text)

    def test_merge_adds_joint_values(self):
        task = fuel_task()
        plain = build_program(task, [])
        merged = build_program(task, [], merges=[(0, 1)])
        self.assertGreater(merged.rows, plain.rows)
        self.assertIn('m0_0_8', merged.text)                 # 3 x 3 joint values


@unittest.skipUnless(find_cplex(), "the CPLEX interactive optimizer is required")
class TestRecognise(unittest.TestCase):

    def test_plan_is_proven_optimal(self):
        task = chain_task(4)
        with tempfile.TemporaryDirectory() as workdir:
            result = recognise(task, ["o1", "o3"], workdir)
        self.assertEqual(result.plan, ["o0", "o1", "o2", "o3"])
        self.assertEqual(result.status, 'solved')
        self.assertEqual(result.lower_bound, 4)

    def test_refinement_rejects_the_unsequenceable_optimum(self):
        task = fuel_task()
        with tempfile.TemporaryDirectory() as workdir:
            result = recognise(task, [], workdir, fallback=False)
        self.assertEqual(result.plan, ["ab-full", "bc-half"])
        self.assertEqual(result.cost, 4)
        self.assertEqual(result.lower_bound, 4)
        self.assertGreater(result.iterations, 1)

    def test_incumbent_from_the_ladder_is_proven_optimal(self):
        task = fuel_task()
        with tempfile.TemporaryDirectory() as workdir:
            result = recognise(task, [], workdir)
        self.assertEqual(result.cost, 4)
        self.assertEqual(result.status, 'solved')

    def test_observations_in_an_impossible_order(self):
        task = chain_task(3)
        with tempfile.TemporaryDirectory() as workdir:
            result = recognise(task, ["o1", "o0"], workdir)
        self.assertEqual(result.status, 'infeasible')
        self.assertIsNone(result.plan)


@unittest.skipUnless(find_cplex(), "the CPLEX interactive optimizer is required")
class TestBlocks(unittest.TestCase):

    def test_coarse_segments_give_the_same_plan(self):
        task = chain_task(6)
        observations = ["o1", "o2", "o3", "o5"]
        with tempfile.TemporaryDirectory() as workdir:
            result = recognise(task, observations, workdir, block=2)
        self.assertEqual(result.status, 'solved')
        self.assertEqual(result.cost, 6)
        self.assertTrue(contains_in_order(result.plan, observations))

    def test_segment_is_split_when_its_observations_are_out_of_order(self):
        # Counted without positions, o1 and o0 fit in one segment; only their
        # order is impossible, which the split brings back into the program.
        task = chain_task(3)
        with tempfile.TemporaryDirectory() as workdir:
            result = recognise(task, ["o1", "o0", "o2"], workdir, block=3)
        self.assertEqual(result.status, 'infeasible')
        self.assertGreater(result.splits, 0)


@unittest.skipUnless(find_cplex(), "the CPLEX interactive optimizer is required")
class TestTolerant(unittest.TestCase):

    def check(self, **options):
        # o0 cannot follow o1, so one of the two is left unexplained.
        task = chain_task(4)
        with tempfile.TemporaryDirectory() as workdir:
            result = recognise_tolerant(task, ["o1", "o0", "o3"], workdir, skip_penalty=2,
                                        **options)
        self.assertEqual(result.status, 'solved')
        self.assertEqual(result.plan, ["o0", "o1", "o2", "o3"])
        self.assertEqual(len(result.skipped), 1)
        self.assertEqual(result.penalised_cost, 6)
        self.assertEqual(result.lower_bound, 6)

    def test_an_observation_is_skipped_at_a_price(self):
        self.check()

    def test_with_coarse_segments(self):
        self.check(block=2)

    def test_with_merged_variables(self):
        self.check(static_merges=10)

    def test_with_coarse_segments_and_merged_variables(self):
        self.check(block=2, static_merges=10, most_merges=2)

    def test_with_refinement_of_the_selecting_program(self):
        task = chain_task(4)
        with tempfile.TemporaryDirectory() as workdir:
            result = segmented.refine_selection(task, ["o1", "o0", "o3"], workdir)
        self.assertEqual(result.status, 'solved')
        self.assertEqual(result.plan, ["o0", "o1", "o2", "o3"])
        self.assertEqual(result.penalised_cost, 6)
        self.assertEqual(result.lower_bound, 6)

    def test_with_landmarks(self):
        self.check(landmarks=True)

    def test_landmarks_of_a_chain_are_its_operators(self):
        task = chain_task(4)
        found = segmented.lmcut_landmarks(task)
        self.assertEqual(sorted(sorted(landmark) for landmark in found),
                         [[task.by_name["o%d" % n].index] for n in range(4)])


if __name__ == '__main__':
    unittest.main()
