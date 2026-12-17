"""`rvs code`: Git hosting commands that follow the grammar of GitHub's `gh`.

Command modules stay thin. Shared behavior lives in this package:

- :mod:`.cli` - the Typer classes every group uses (bare ``--json``, ``--``
  passthrough, usage errors in the JSON envelope) and the common options;
- :mod:`.errors` - error codes, exit statuses, and the error envelope;
- :mod:`.meta` - Git hosts and features discovered from ``GET /v0/code/meta``;
- :mod:`.selectors` - which Git repository a command acts on;
- :mod:`.fields` - ``--json FIELDS`` with gh's field names;
- :mod:`.paging` - ``-L/--limit`` over cursor pages;
- :mod:`.gitlocal` - running git in the current checkout;
- :mod:`.client` - the API client for Code routes.
"""

# Private beta switch: `rvs code` is listed in `rvs --help` for everyone. Flip it
# to hide the group (commands keep working) if the beta stays invitation-only.
CODE_COMMANDS_HIDDEN = False
