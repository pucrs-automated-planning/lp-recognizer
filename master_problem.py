#!/usr/bin/env python3
"""Master problem of the operator-count repair loop.

The patched Fast Downward writes the integer program with hard observation
constraints to ``ocsingleshot_h_c.lp`` (option ``write_lp=true``). Columns
``x1..x|O|`` are the operator-counting variables, in operator order. This module
re-solves that program with additional *generalized landmark constraints*
(Davies et al. 2015; Kaizer, Pereira, and Ritt 2020):

    [Y_o1 >= k1] + ... + [Y_on >= kn] >= 1

Each bounds literal ``[Y_o >= k]`` is a binary variable ``b`` linked by
``Y_o - k b >= 0``. Only this direction is needed: the constraints are cuts, so
a literal must force its bound but a bound need not force its literal.

The program is solved with the CPLEX interactive optimizer, so that no Python
bindings are required.
"""

import glob
import os
import shutil
import subprocess
import time
import xml.etree.ElementTree as ET

LP_FILE = 'ocsingleshot_h_c.lp'


def find_cplex():
    """Locate the CPLEX interactive optimizer.

    Tried in order: $CPLEX_BIN, the PATH, $DOWNWARD_CPLEX_ROOT, and the usual
    installation folders of CPLEX Studio.
    """
    candidate = os.environ.get('CPLEX_BIN') or shutil.which('cplex')
    if candidate:
        return candidate
    # DOWNWARD_CPLEX_ROOT is the variable the Fast Downward build already uses.
    roots = [os.environ.get('DOWNWARD_CPLEX_ROOT')]
    for base in ('~/Applications', '/Applications', '/opt/ibm/ILOG'):
        roots += sorted(glob.glob(os.path.join(os.path.expanduser(base),
                                               'CPLEX_Studio*', 'cplex')),
                        reverse=True)
    for root in roots:
        if root:
            for path in sorted(glob.glob(os.path.join(root, 'bin', '*', 'cplex'))):
                return path
    return None


class MasterProblem:
    """The observation-constrained IP plus the constraints learned so far."""

    def __init__(self, workdir, num_operators, cplex=None):
        self.workdir = workdir
        self.num_operators = num_operators
        self.cplex = cplex or find_cplex()
        with open(os.path.join(workdir, LP_FILE)) as source:
            text = source.read()
        # CPLEX writes: objective, "Subject To", "Bounds", optional integrality
        # sections, "End". New rows go before "Bounds"; binaries before "End".
        head, rest = text.split('\nBounds\n', 1)
        body, _ = rest.rsplit('\nEnd', 1)
        self.head, self.body = head, body
        self.rows = []
        self.binaries = []
        self.solves = 0
        self.last_status = None
        self.solve_time = 0.0

    def add_constraint(self, literals):
        """Add [Y_o >= k] + ... >= 1 for ``literals`` = [(operator_index, k)]."""
        literals = sorted(set(literals))
        if not literals:
            raise ValueError("an empty constraint cannot be satisfied")
        tag = len(self.rows)
        if len(literals) == 1:
            operator, bound = literals[0]
            self.rows.append(' glc%d: x%d >= %d' % (tag, operator + 1, bound))
            return
        names = []
        for operator, bound in literals:
            name = 'b%d' % len(self.binaries)
            self.binaries.append(name)
            names.append(name)
            self.rows.append(' lnk%d_%s: x%d - %d %s >= 0'
                             % (tag, name, operator + 1, bound, name))
        # LP format limits line length, so the disjunction is wrapped.
        chunks = [' + '.join(names[i:i + 8]) for i in range(0, len(names), 8)]
        self.rows.append(' glc%d: %s >= 1' % (tag, '\n   + '.join(chunks)))

    def mark(self):
        """A point to which rollback() can return."""
        return len(self.rows), len(self.binaries)

    def rollback(self, mark):
        """Drop every constraint added since ``mark``."""
        del self.rows[mark[0]:]
        del self.binaries[mark[1]:]

    def write(self, path):
        with open(path, 'w') as out:
            out.write(self.head)
            if self.rows:
                out.write('\n' + '\n'.join(self.rows))
            out.write('\nBounds\n' + self.body)
            if self.binaries:
                out.write('\nBinaries\n')
                for i in range(0, len(self.binaries), 8):
                    out.write(' ' + ' '.join(self.binaries[i:i + 8]) + '\n')
            out.write('\nEnd\n')

    def solve(self, time_limit=60, gap=0.0, first=False):
        """Return (counts, objective, optimal); counts is None without a solution.

        ``counts`` maps operator index to its (integer) count, omitting zeros.
        ``gap`` is the relative MIP gap at which the solver may stop, and
        ``optimal`` says whether the solver proved the solution optimal.
        With ``first`` the solver stops at the first integer solution it finds.
        ``last_status`` tells a proven infeasibility ('infeasible') from a
        solve that ran out of time without a solution ('unknown').
        """
        lp_path = os.path.join(self.workdir, 'master.lp')
        sol_path = os.path.join(self.workdir, 'master.sol')
        self.write(lp_path)
        if os.path.exists(sol_path):
            os.remove(sol_path)
        commands = ['read master.lp', 'set threads 1',
                    'set timelimit %g' % time_limit,
                    'set mip tolerances mipgap %g' % gap,
                    'set mip tolerances absmipgap 0']
        if first:
            commands += ['set mip limits solutions 1', 'set emphasis mip 1']
        commands += ['optimize', 'write master.sol', 'quit']
        started = time.time()
        with open(os.path.join(self.workdir, 'master.log'), 'w') as log:
            subprocess.call([self.cplex, '-c'] + commands, cwd=self.workdir,
                            stdout=log, stderr=subprocess.STDOUT)
        self.solves += 1
        self.solve_time += time.time() - started
        if not os.path.exists(sol_path):
            with open(os.path.join(self.workdir, 'master.log')) as log:
                text = log.read()
            proven = 'infeasible' in text and 'Time limit exceeded' not in text
            self.last_status = 'infeasible' if proven else 'unknown'
            return None, None, False
        self.last_status = 'solved'
        root = ET.parse(sol_path).getroot()
        header = root.find('header')
        objective = float(header.get('objectiveValue'))
        optimal = header.get('solutionStatusString') == 'integer optimal solution'
        counts = {}
        for variable in root.find('variables'):
            index = int(variable.get('index'))
            if index < self.num_operators:
                value = int(round(float(variable.get('value'))))
                if value > 0:
                    counts[index] = value
        return counts, objective, optimal
