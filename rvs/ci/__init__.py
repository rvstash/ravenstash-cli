"""`rvs ci`: workflows, runs, and CI settings of a Git repository, with `gh`'s words.

Command modules stay thin. Shared behavior lives in this package:

- :mod:`.context` - the Git repository a command acts on, its API paths, and
  how a run, a workflow, an environment, or an account is named;
- :mod:`.errors` - `rvs code`'s error envelope, with CI's own refusals;
- :mod:`.fields` - ``--json FIELDS`` with gh's field names, and Ravenstash's own;
- :mod:`.render` - states, durations, and the lines of a run;
- :mod:`.logs` - reading a job's log with the call that waits for new lines;
- :mod:`.targets` - whose secrets and variables a command changes.

Options, ``--json``, and ``--jq`` come from :mod:`rvs.code`.
"""

# Private beta switch: `rvs ci` is left out of `rvs --help` while CI is
# invitation-only; the commands work either way.
CI_COMMANDS_HIDDEN = True
