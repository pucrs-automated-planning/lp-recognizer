#!/bin/bash
# All the runs for the revised paper, WORKERS processes at a time.
# Usage: caffeinate -i ./run_overnight.sh [WORKERS]   (default 8)
# Every stage resumes from its .jsonl files, so the script can be rerun.
set -u
cd "$(dirname "$0")"
D=/Users/meneguzzi/Documents/workspace-planning/goal-plan-recognition-dataset-lp
B=/Users/meneguzzi/Documents/workspace-planning/pyperplan/benchmarks
W=${1:-8}
L=segmented-output
OC='astar(operatorcounting([state_equation_constraints(),lmcut_constraints()],lpsolver=cplex))'
mkdir -p $L
stamp() { echo "$(date '+%F %T') $*" | tee -a $L/overnight.log; }

# Memory lid. Every 5 s the processes of this run (its process group) are
# measured. A solver call (CPLEX or Fast Downward) above SOLVER_MB is killed,
# and so is the largest solver call when the whole run is above TOTAL_MB; the
# benchmark records that task as unsolved. Kills and peaks go to the log.
SOLVER_MB=${SOLVER_MB:-3000}
TOTAL_MB=${TOTAL_MB:-18000}
watchdog() {
  local group
  group=$(ps -o pgid= -p $$ | tr -d ' ')
  while sleep 5; do
    ps -axo pid=,pgid=,rss=,comm= | awk -v g=$group -v s=$SOLVER_MB -v t=$TOTAL_MB '
      $2 == g { mb = $3 / 1024; total += mb
                if ($4 ~ /cplex|downward/) { if (mb > s) print "kill", $1, int(mb), $4
                                             if (mb > big) { big = mb; who = $1; name = $4 } } }
      END { if (total > t && who) print "kill", who, int(big), name, "(total " int(total) " MB)"
            print "total", int(total) }' | while read what a b c d; do
      if [ "$what" = kill ]; then kill -9 $a 2>/dev/null; stamp "MEMORY: killed $c pid $a at $b MB $d"
      elif [ "$a" -gt "$(cat $L/overnight.peak-mb 2>/dev/null || echo 0)" ]; then echo $a > $L/overnight.peak-mb; fi
    done
  done
}
watchdog &
WATCHDOG=$!
trap 'kill $WATCHDOG 2>/dev/null' EXIT

stamp "1. segmented method, full data set"
./benchmark_segmented.py $D paper-seg --stride 1 --time-limit 30 --workers $W > $L/paper-seg.log 2>&1

stamp "2. compilation baseline, full data set"
PIDS=
for k in $(seq 0 $((W - 1))); do
  ./baseline_compiled.py $D paper-comp-$k --stride $W --offset $k --time-limit 30 > $L/paper-comp-$k.log 2>&1 & PIDS="$PIDS $!"
done; wait $PIDS

stamp "3. skippable observations and compilation with paid skips, noisy sets"
PIDS=
for k in $(seq 0 $((W - 1))); do
  ./benchmark_tolerant.py $D paper-tol-$k --stride $W --offset $k --time-limit 30 > $L/paper-tol-$k.log 2>&1 & PIDS="$PIDS $!"
done; wait $PIDS

DOMAINS="logistics blocks depot gripper miconic rovers satellite zenotravel"
for seed in 0 1; do
  for observed in 0.5 0.3 1.0; do
    tag=paper-scale-o$observed-s$seed
    octag=paper-scaleoc-o$observed-s$seed
    stamp "4. larger tasks, observed $observed, seed $seed: segmented and A* with LM-cut"
    PIDS=
    for domain in $DOMAINS; do
      ./benchmark_scaling.py $B $tag-$domain --domains $domain --tasks 15 --time-limit 60 \
        --observed $observed --seed $seed > $L/$tag-$domain.log 2>&1 & PIDS="$PIDS $!"
    done; wait $PIDS
    stamp "4. larger tasks, observed $observed, seed $seed: A* with operator counting"
    PIDS=
    for domain in $DOMAINS; do
      ./benchmark_scaling.py $B $octag-$domain --domains $domain --tasks 15 --time-limit 60 \
        --observed $observed --seed $seed --skip-segmented --search "$OC" > $L/$octag-$domain.log 2>&1 & PIDS="$PIDS $!"
    done; wait $PIDS
  done
done
stamp "finished"
