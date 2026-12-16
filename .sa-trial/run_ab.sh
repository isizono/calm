#!/bin/bash
# usage: SA=... run_ab.sh <label> <pairs> <sessions> <calls> <rounds> <repoA> <repoB>
label=$1; pairs=$2; S=$3; C=$4; R=$5; A=$6; B=$7
mkdir -p $SA/ab2; out=$SA/ab2/$label.txt; : > $out
for i in $(seq 1 $pairs); do
  order="A B"; [ $((i%2)) = 0 ] && order="B A"
  for which in $order; do
    repo=$A; [ $which = B ] && repo=$B
    line=$(BENCH_ALL_BRIDGE=1 BENCH_MARKS=${MARKS-1} $SA/calm/.venv/bin/python $SA/kit/.sa-trial/bench_toolcall.py $repo $S $C $R 2>&1 | grep '^ALL')
    echo "$which $i $line" >> $out
  done
done
