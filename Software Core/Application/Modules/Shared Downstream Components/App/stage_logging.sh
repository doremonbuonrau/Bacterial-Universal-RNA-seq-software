#!/usr/bin/env bash
# Timings are measured from this shell; no biological result is inferred here.
BRA_STAGE_NAME=''
BRA_STAGE_STARTED=0
BRA_RUN_STARTED=$SECONDS

begin_stage() {
  BRA_STAGE_NAME=$1
  BRA_STAGE_STARTED=$SECONDS
  printf 'STAGE BEGIN\t%s\t%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$BRA_STAGE_NAME"
}

end_stage() {
  local code=$1 status=completed
  if (( code == 130 || code == 143 )); then status=cancelled
  elif (( code != 0 )); then status=failed; fi
  printf 'STAGE END\t%s\t%s\tstatus=%s\texit=%s\tduration_seconds=%s\n' \
    "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$BRA_STAGE_NAME" "$status" "$code" "$((SECONDS-BRA_STAGE_STARTED))"
  BRA_STAGE_NAME=''
}

run_stage() {
  local label=$1 code
  local TIMEFORMAT=$'STAGE RESOURCE\twall_seconds=%3R\tuser_seconds=%3U\tsystem_seconds=%3S\tcpu_percent=%P'
  shift
  begin_stage "$label"
  if { time "$@"; }; then code=0; else code=$?; fi
  end_stage "$code"
  return "$code"
}

finish_logged_run() {
  local code=$1 status=completed
  if [[ -n "$BRA_STAGE_NAME" ]]; then end_stage "$code"; fi
  if (( code == 130 || code == 143 )); then status=cancelled
  elif (( code != 0 )); then status=failed
  elif [[ "${BRA_RUN_PARTIAL:-0}" == 1 ]]; then status=partial; fi
  printf 'RUN END\t%s\tstatus=%s\texit=%s\tduration_seconds=%s\n' \
    "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$status" "$code" "$((SECONDS-BRA_RUN_STARTED))"
}
trap 'finish_logged_run "$?"' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
