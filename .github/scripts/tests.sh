#!/usr/bin/env bash
# Runs one group of the Python tests. Usage: tests.sh GROUP
#
#   fast-1 fast-2 fast-3   everything that needs no Docker, in three parts
#   units                  the Docker tests of every file that no other group names
#   grader tasks agents job crash-1 crash-2 setup installed
#   licences               needs `npm ci` in frontend/
#
# A new test file needs no change here: it lands in the fast parts and in `units`.
#
# A skipped test fails the group. Tests skip themselves when Docker or another tool is missing, and
# a green check must mean that they ran. (So on a Mac the fast parts fail at the end: two tests need
# Linux. There, run pytest itself.) The tests in tests/test_live.py, which call real providers
# and cost money, are in no group.
set -euo pipefail
cd "$(dirname "$0")/../.."
unset SWARM_LIVE

group=${1:?which group?}
every=(tests/test_*.py)
grader=(tests/test_grader*.py)
tasks=(tests/test_seedtasks.py)
agents=(tests/test_e2e_agent.py tests/test_e2e_chat.py tests/test_e2e_swarm.py tests/test_e2e_talk.py tests/test_e2e_crew.py tests/test_e2e_experiment.py)
job=(tests/test_e2e_job.py)
crash=(tests/test_crash_matrix.py)
setup=(tests/test_e2e_setup.py)
installed=(tests/test_installed.py)
licences=(tests/test_third_party.py)
named=" ${grader[*]} ${tasks[*]} ${agents[*]} ${job[*]} ${crash[*]} ${setup[*]} ${installed[*]} ${licences[*]} tests/test_live.py "

# the crash points of the first half; the second half is every other one
first="reserve or dispatch or container_start or mid_session or artifacts or screen or freeze or rehold"

files=()
marks="(docker or slow) and not live"
only=""
case $group in
  fast-[123])
    marks="not docker and not slow and not live"
    for i in "${!every[@]}"; do
      if (( i % 3 == ${group#fast-} - 1 )); then files+=("${every[i]}"); fi
    done ;;
  units)
    for f in "${every[@]}"; do
      if [[ $named != *" $f "* ]]; then files+=("$f"); fi
    done ;;
  grader) files=("${grader[@]}") ;;
  tasks) files=("${tasks[@]}") ;;
  agents) files=("${agents[@]}") ;;
  job) files=("${job[@]}") ;;
  crash-1) files=("${crash[@]}"); only=$first ;;
  crash-2) files=("${crash[@]}"); only="not ($first)" ;;
  setup) files=("${setup[@]}") ;;
  installed) files=("${installed[@]}") ;;
  licences) files=("${licences[@]}") ;;
  *) echo "unknown group: $group" >&2; exit 2 ;;
esac

report=$(mktemp)
trap 'rm -f "$report"' EXIT
uv run --frozen pytest -m "$marks" -k "$only" -rs --durations=10 --junitxml="$report" "${files[@]}"
if grep -q '<skipped' "$report"; then
  echo "::error::tests were skipped in the group $group; the reasons are above"
  exit 1
fi
