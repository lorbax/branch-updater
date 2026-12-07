#!/usr/bin/env bash
set -euo pipefail

fail() {
    printf '%s\n' "$1" >&2
    exit 1
}

shell_quote() {
    printf "'%s'" "${1//\'/\'\\\'\'}"
}

project_dir=$(cd -P -- "$(dirname -- "${BASH_SOURCE[0]}")" >/dev/null && pwd)
job="cd $(shell_quote "$project_dir") && PATH=$(shell_quote "$PATH")"
job+=" python3 ./branch-updater --config branches.toml run >> branch-updater.log 2>&1"
[[ $job != *$'\n'* && $job != *$'\r'* ]] || fail "Cron needs the command on one line."
job="${job//%/\\%} # branch-updater daily"
(( $(printf '%s' "$job" | wc -c) <= 998 )) || fail "The cron command exceeds 998 bytes. Shorten PATH or the checkout path."

errors=$(mktemp)
trap 'rm -f -- "$errors"' EXIT
if ! current=$(LC_ALL=C crontab -l 2>"$errors"); then
    case $(<"$errors") in
        "no crontab for "* | "crontab: no crontab for "* | "crontab: can't open "*": No such file or directory") current="" ;;
        *) fail "$(<"$errors")" ;;
    esac
fi

current=$(awk '!/ # branch-updater daily$/' <<<"$current")
[[ -z $current ]] || current+=$'\n'
crontab - <<<"${current}0 5 * * * $job"
printf 'Scheduled branch-updater daily at 5:00 a.m.\nThe first scheduled run writes to %s\n' "$project_dir/branch-updater.log"
