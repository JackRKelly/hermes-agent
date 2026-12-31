# Sourced by scripts/run_tests.sh, never executed.
#
# A Kanban card's test run shares the host with other cards, and these runs
# take no crew_slot.py test slot. The runner's default is one pytest process per
# CPU core, so a single card can hold every core. Cap a card at 3 workers
# unless the caller already chose a count (HERMES_TEST_WORKERS, or -j, which
# the runner lets override the variable).
#
# A worker's terminal tool does not pass HERMES_KANBAN_TASK on (measured:
# unset there, while HERMES_KANBAN_WORKSPACE and _BRANCH are set), so the
# card's workspace variable counts as the same signal.
hermes_cap_card_test_workers() {
  [ -n "${HERMES_KANBAN_TASK:-}${HERMES_KANBAN_WORKSPACE:-}" ] || return 0
  [ -z "${HERMES_TEST_WORKERS:-}" ] || return 0
  export HERMES_TEST_WORKERS=3
  echo "▶ Kanban card run: limited to 3 test workers (override: HERMES_TEST_WORKERS=N or -j N)"
}
