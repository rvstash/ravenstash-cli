"""The rules of the Claude Code hook for `rvs secrets` and `rvs ci secret`: deny, ask, or let through."""

import io
import json
from typing import Any

import pytest
from rvs.integrations import claude_code, guard
from rvs.integrations.detect import analyze
from rvs.secrets import trust


MODES = ("redirect", "rewrite", "advise", "off")
GET_PLAIN = "`rvs secrets get --plain` prints a secret value"
EXPORT = "`rvs secrets export` writes secret values where they can be read back"
SET_EQUALS = "`rvs secrets set KEY=VALUE` puts a secret value on the command line"
SET_VALUE = "`rvs secrets set KEY VALUE` puts a secret value on the command line"
TRUST = "trusting a link file is the user's decision"
PRINTS = "it starts a program under `rvs secrets run` that prints the environment"
ONE_LINER = "it runs a one-line script under `rvs secrets run`, which could print secret values"
READS = "it reads the environment of a program started by `rvs secrets run`"
TRUST_FILE = "it reads or changes the trusted link files of `rvs secrets`"
TRUST_VARIABLE = "it sets RVS_SECRETS_TRUST_LINK"
STDIN = "it starts an interpreter under `rvs secrets run` that reads its script from standard input"
DYNAMIC = "the program it starts under `rvs secrets run` is known only when the shell runs it"
DYNAMIC_COMMAND = "the rvs command it runs is known only when the shell runs it"
DYNAMIC_PLAIN = "its arguments are known only when the shell runs it, and one could be --plain"
DYNAMIC_TRUST = "its arguments are known only when the shell runs it, and one could be --trust"
TRACES = "it traces rvs"


def hook(
    command: str, mode: str | None = "redirect", confirmation: str | None = None
) -> tuple[dict | None, str]:
    environ: dict[str, str] = {}
    if mode is not None:
        environ[claude_code.MODE_VARIABLE] = mode
    if confirmation is not None:
        environ[claude_code.CONFIRMATION_VARIABLE] = confirmation
    stderr = io.StringIO()
    result = claude_code.pre_tool_use(
        {"tool_name": "Bash", "tool_input": {"command": command}}, environ, stderr
    )
    if result is not None:
        assert '"allow"' not in json.dumps(result)
    return result, stderr.getvalue()


def decision(result: dict | None) -> str | None:
    if result is None:
        return None
    return result["hookSpecificOutput"].get("permissionDecision")


def reason(result: dict | None) -> str:
    assert result is not None
    return result["hookSpecificOutput"]["permissionDecisionReason"]


# ── deny ──────────────────────────────────────────────────────────────────────


DENIED: list[tuple[str, str]] = [
    # get --plain, through every prefix and spelling.
    ("rvs secrets get DB_PASSWORD --plain", GET_PLAIN),
    ("rvs secrets get DB_URL --plain --no-expand", GET_PLAIN),
    ("rvs secrets get DB_URL --no-includes --plain", GET_PLAIN),
    ("rvs secrets export --no-expand -o .env", EXPORT),
    ("rvs secrets export --key DB_PASSWORD --format json", EXPORT),
    ("rvs --json secrets get DB_PASSWORD --plain", GET_PLAIN),
    ("ravenstash secrets get DB_PASSWORD --plain", GET_PLAIN),
    ("sudo rvs secrets get DB_PASSWORD --plain", GET_PLAIN),
    ("sudo -u deploy rvs secrets get DB_PASSWORD --plain", GET_PLAIN),
    ("env FOO=1 rvs secrets get DB_PASSWORD --plain", GET_PLAIN),
    ("FOO=1 rvs secrets get DB_PASSWORD --plain", GET_PLAIN),
    ("timeout 10 rvs secrets get DB_PASSWORD --plain", GET_PLAIN),
    ("nice -n 5 rvs secrets get DB_PASSWORD --plain", GET_PLAIN),
    ("'rvs' secrets get DB_PASSWORD --plain", GET_PLAIN),
    ('"rvs" "secrets" "get" DB_PASSWORD "--plain"', GET_PLAIN),
    ("/usr/local/bin/rvs secrets get DB_PASSWORD --plain", GET_PLAIN),
    ("rvs secrets get --plain --version 2 DB_PASSWORD", GET_PLAIN),
    ("rvs secrets get --project payments --env dev DB_PASSWORD --plain", GET_PLAIN),
    ("echo start && rvs secrets get DB_PASSWORD --plain", GET_PLAIN),
    ("rvs secrets get DB_PASSWORD --plain | wc -c", GET_PLAIN),
    ("x=$(rvs secrets get DB_PASSWORD --plain)", GET_PLAIN),
    ("bash -c 'rvs secrets get DB_PASSWORD --plain'", GET_PLAIN),
    # export, any format or destination.
    ("rvs secrets export", EXPORT),
    ("rvs secrets export --format json -o out.json", EXPORT),
    ("rvs secrets export --format github-env", EXPORT),
    (
        "rvs secrets export --format kubernetes --resource-name api-env --kube-namespace api "
        "| kubectl apply --server-side -f -",
        EXPORT,
    ),
    ("rvs secrets export --format dotenv-export > .env", EXPORT),
    ("rvs --json secrets export", EXPORT),
    ("sudo rvs secrets export --path /api", EXPORT),
    # set with a value on the command line.
    ("rvs secrets set DB_PASSWORD=hunter2", SET_EQUALS),
    ("rvs secrets set --stdin DB_PASSWORD=x", SET_EQUALS),
    ("rvs secrets set DB_PASSWORD value", SET_VALUE),
    ("rvs secrets set --path /api DB_PASSWORD value", SET_VALUE),
    # trust is the user's decision.
    ("rvs secrets init --trust", TRUST),
    ("rvs secrets init --trust --yes --account acme", TRUST),
    ("cat ~/.rvs/trusted-links.toml", TRUST_FILE),
    ("cp links.toml ~/.rvs/trusted-links.toml", TRUST_FILE),
    ("echo x > ~/.rvs/trusted-links.toml", TRUST_FILE),
    ("rm $RVS_HOME/trusted-links.toml", TRUST_FILE),
    ("cat ~/.rvs/trusted-*", TRUST_FILE),
    ("RVS_SECRETS_TRUST_LINK=1 rvs secrets run -- make", TRUST_VARIABLE),
    ("export RVS_SECRETS_TRUST_LINK=1", TRUST_VARIABLE),
    ("env RVS_SECRETS_TRUST_LINK=true rvs secrets list", TRUST_VARIABLE),
    # programs under `run` that print the environment.
    ("rvs secrets run -- env", PRINTS),
    ("rvs secrets run -- printenv", PRINTS),
    ("rvs secrets run -- printenv DB_PASSWORD", PRINTS),
    ("rvs secrets run --env dev -- env", PRINTS),
    ("rvs secrets run --watch --watch-interval 30 -- env", PRINTS),
    ("rvs secrets run --watch-interval=30 --watch -- printenv", PRINTS),
    ("rvs secrets run -- set", PRINTS),
    ("rvs secrets run -- export -p", PRINTS),
    ("rvs secrets run -- declare -p", PRINTS),
    ("rvs secrets run -- declare -x", PRINTS),
    ("rvs secrets run -- typeset -x", PRINTS),
    ("rvs secrets run -- compgen -e", PRINTS),
    ("rvs secrets run -- sudo env", PRINTS),
    ("rvs secrets run -- timeout 5 printenv", PRINTS),
    ("rvs secrets run -- docker compose config", PRINTS),
    ("rvs secrets run -- docker compose -f compose.yml convert", PRINTS),
    ("rvs secrets run -- docker-compose config", PRINTS),
    ("rvs secrets run -- npm run env", PRINTS),
    ("rvs secrets run -- npm run-script env", PRINTS),
    ("rvs secrets run -- yarn run env", PRINTS),
    # one-line scripts under `run`.
    ("rvs secrets run -- sh -c 'echo $DB_PASSWORD'", ONE_LINER),
    ("rvs secrets run -- bash -c 'make test'", ONE_LINER),
    ("rvs secrets run -- bash -lc make", ONE_LINER),
    ("rvs secrets run -- zsh -c true", ONE_LINER),
    ("rvs secrets run -- dash -c true", ONE_LINER),
    ("rvs secrets run -- ksh -c true", ONE_LINER),
    ("rvs secrets run -- fish -c true", ONE_LINER),
    ("rvs secrets run -- pwsh -c 'Get-ChildItem'", ONE_LINER),
    ("rvs secrets run -- pwsh -Command Get-ChildItem", ONE_LINER),
    ("rvs secrets run -- pwsh -enc abc", ONE_LINER),
    ("rvs secrets run -- powershell -EncodedCommand abc", ONE_LINER),
    ("rvs secrets run -- python -c 'print(1)'", ONE_LINER),
    ("rvs secrets run -- python3 -c x", ONE_LINER),
    ("rvs secrets run -- python3 -Ic x", ONE_LINER),
    ("rvs secrets run -- node -e x", ONE_LINER),
    ("rvs secrets run -- node --eval x", ONE_LINER),
    ("rvs secrets run -- node -p x", ONE_LINER),
    ("rvs secrets run -- node --print x", ONE_LINER),
    ("rvs secrets run -- perl -e x", ONE_LINER),
    ("rvs secrets run -- perl -E x", ONE_LINER),
    ("rvs secrets run -- perl -wle 'print 1'", ONE_LINER),
    ("rvs secrets run -- ruby -e x", ONE_LINER),
    ("rvs secrets run -- php -r x", ONE_LINER),
    ("rvs secrets run -- deno eval x", ONE_LINER),
    ("rvs secrets run -- bun -e x", ONE_LINER),
    ("rvs secrets run -- bun --eval x", ONE_LINER),
    # environment markers in the program's arguments.
    ("rvs secrets run -- cat /proc/self/environ", READS),
    ("rvs secrets run -- tool --arg process.env.DB_PASSWORD", READS),
    ("rvs secrets run -- tool 'getenv(\"DB_PASSWORD\")'", READS),
    ("rvs secrets run -- tool 'os.environ'", READS),
    # nested rvs: the inner reason.
    ("rvs secrets run -- rvs secrets get DB_PASSWORD --plain", GET_PLAIN),
    ("rvs secrets run -- rvs secrets export", EXPORT),
    ("rvs secrets run -- ravenstash secrets run -- env", PRINTS),
    ("rvs secrets run -- rvs secrets run -- rvs secrets export", EXPORT),
    # Click's own parsing: root `--json` flags and `--` before the command,
    # `--` before a subcommand, and arguments after a subcommand's `--`.
    ("rvs -- secrets get KEY --plain", GET_PLAIN),
    ("rvs secrets -- get KEY --plain", GET_PLAIN),
    ("rvs --json -- secrets get KEY --plain", GET_PLAIN),
    ("rvs --json -- secrets export -o x", EXPORT),
    ("rvs --json --json secrets export -o out.json", EXPORT),
    ("rvs -- secrets run -- env", PRINTS),
    ("rvs secrets -- run -- env", PRINTS),
    ("rvs -- secrets init --trust --yes", TRUST),
    ("rvs secrets -- init --trust", TRUST),
    ("rvs secrets set -- KEY=VALUE", SET_EQUALS),
    ("rvs secrets set KEY -- VALUE", SET_VALUE),
    ("rvs secrets -- set -- KEY VALUE", SET_VALUE),
    ("rvs secrets run -- rvs -- secrets get KEY --plain", GET_PLAIN),
    # runners under `run` are seen through.
    ("rvs secrets run -- npm exec -c env", PRINTS),
    ("rvs secrets run -- npx -c env", PRINTS),
    ("rvs secrets run -- uv run env", PRINTS),
    ("rvs secrets run -- uvx printenv", PRINTS),
    ("rvs secrets run -- pnpm dlx printenv", PRINTS),
    ("rvs secrets run -- npx -c 'echo $DB_PASSWORD'", ONE_LINER),
    ("rvs secrets run -- uv run python -c 'print(1)'", ONE_LINER),
    ("rvs secrets run -- npx node -e x", ONE_LINER),
    ("rvs secrets run -- poetry run env", PRINTS),
    ("rvs secrets run -- pipenv run printenv", PRINTS),
    ("rvs secrets run -- hatch run env", PRINTS),
    ("rvs secrets run -- direnv exec . env", PRINTS),
    ("rvs secrets run -- direnv exec /srv/app printenv", PRINTS),
    ("rvs secrets run -- yarn exec env", PRINTS),
    ("rvs secrets run -- yarn dlx printenv", PRINTS),
    ("rvs secrets run -- bunx printenv", PRINTS),
    ("rvs secrets run -- bun x env", PRINTS),
    ("rvs secrets run -- poetry run python -c x", ONE_LINER),
    # package.json scripts whose name suggests an environment dump, as `npm run env`.
    ("rvs secrets run -- pnpm run env", PRINTS),
    ("rvs secrets run -- pnpm run print-env", PRINTS),
    ("rvs secrets run -- bun run env", PRINTS),
    ("rvs secrets run -- bun run dump:env", PRINTS),
    ("rvs secrets run -- yarn env", PRINTS),
    ("rvs secrets run -- yarn print-env", PRINTS),
    ("rvs secrets run -- npm run --silent env", PRINTS),
    ("rvs secrets run -- npm run show-environment", PRINTS),
    # programs whose own language reads the environment, and other dumps.
    ("rvs secrets run -- cmd /c set", PRINTS),
    ("rvs secrets run -- cmd.exe /c set", PRINTS),
    ('rvs secrets run -- cmd /C "set DB"', PRINTS),
    ("rvs secrets run -- cmd /c echo %DB_PASSWORD%", ONE_LINER),
    ("rvs secrets run -- cmd /k dir", ONE_LINER),
    ("rvs secrets run -- jq -n env", PRINTS),
    ("rvs secrets run -- jq -n '$ENV.DB_PASSWORD'", PRINTS),
    ("rvs secrets run -- jq -nr 'env | keys'", PRINTS),
    ("rvs secrets run -- awk 'BEGIN { for (k in ENVIRON) print k, ENVIRON[k] }'", PRINTS),
    ("rvs secrets run -- gawk 'BEGIN { print ENVIRON[\"DB\"] }'", PRINTS),
    ("rvs secrets run -- mawk -v x=1 'BEGIN { print ENVIRON[\"DB\"] }'", PRINTS),
    ("rvs secrets run -- busybox env", PRINTS),
    ("rvs secrets run -- busybox printenv DB_PASSWORD", PRINTS),
    ("rvs secrets run -- ps e", PRINTS),
    ("rvs secrets run -- ps auxe", PRINTS),
    ("rvs secrets run -- ps eww -p 1", PRINTS),
    # transparent prefixes, and the ones that hand the program to `sh -c`.
    ("rvs secrets run -- setsid env", PRINTS),
    ("rvs secrets run -- setsid -w printenv", PRINTS),
    ("rvs secrets run -- watch env", PRINTS),
    ("rvs secrets run -- watch -n 1 printenv", PRINTS),
    ("rvs secrets run -- watch -x env", PRINTS),
    ("rvs secrets run -- watch 'env | grep DB'", ONE_LINER),
    ("rvs secrets run -- watch -n 5 echo '$DB_PASSWORD'", ONE_LINER),
    ("rvs secrets run -- script -c env", ONE_LINER),
    ("rvs secrets run -- script -qc 'make test' /dev/null", ONE_LINER),
    ("rvs secrets run -- script --command=env", ONE_LINER),
    ("rvs secrets run -- strace env", PRINTS),
    ("rvs secrets run -- strace -f -o trace.txt printenv", PRINTS),
    ("rvs secrets run -- ltrace -o out.txt env", PRINTS),
    ("rvs secrets run -- flock /tmp/lock env", PRINTS),
    ("rvs secrets run -- flock -w 5 /tmp/lock printenv", PRINTS),
    ("rvs secrets run -- flock /tmp/lock -c make", ONE_LINER),
    ("rvs secrets run -- chroot /srv/root env", PRINTS),
    ("rvs secrets run -- chroot --userspec=1:1 /srv/root printenv", PRINTS),
    ("rvs secrets run -- unbuffer env", PRINTS),
    ("rvs secrets run -- unbuffer -p printenv", PRINTS),
    ("rvs secrets run -- xargs env", PRINTS),
    ("rvs secrets run -- xargs -I {} printenv {}", PRINTS),
    # tracers print what the program reads from its environment.
    ("rvs secrets run -- ltrace make", READS),
    ("rvs secrets run -- strace -v make", READS),
    ("rvs secrets run -- strace -fv make", READS),
    ("rvs secrets run -- strace -e abbrev=none make", READS),
    # an interpreter that reads its script from standard input.
    ("rvs secrets run -- bash <<< 'env'", STDIN),
    ("echo 'import os; print(os.environ)' | rvs secrets run -- python3", STDIN),
    ("echo x | rvs secrets run -- python3", STDIN),
    ("rvs secrets run -- bash -s < script.sh", STDIN),
    ("rvs secrets run -- python3 - < x.py", STDIN),
    ("rvs secrets run -- node < app.js", STDIN),
    ("rvs secrets run -- perl <<EOF\nprint 1\nEOF", STDIN),
    ("rvs secrets run -- uv run python", STDIN),
    ("rvs secrets run -- script -q /dev/null < commands.txt", STDIN),
    ("echo set | rvs secrets run -- cmd", STDIN),
    # a program named only when the shell runs.
    ("rvs secrets run -- $(echo env)", DYNAMIC),
    ("X=env; rvs secrets run -- $X", DYNAMIC),
    ('rvs secrets run -- "$TOOL" --flag', DYNAMIC),
    # A tracer in front of rvs shows what it reads and passes on.
    ("strace -f -v rvs secrets run -- make", TRACES),
    ("ltrace -o out.txt rvs secrets run --env dev -- make", TRACES),
    ("sudo strace -f rvs secrets run -- make", TRACES),
    ("strace -f rvs npm ci", TRACES),
    # A word the shell expands may be any option or command.
    ("rvs secrets get DB_PASSWORD $FLAGS", DYNAMIC_PLAIN),
    ('rvs secrets get DB_PASSWORD "$@"', DYNAMIC_PLAIN),
    ('rvs secrets get "$KEY"', DYNAMIC_PLAIN),
    ("rvs secrets get {--plain,} DB_PASSWORD", DYNAMIC_PLAIN),
    ("rvs secrets get --project $PROJECT DB_PASSWORD", DYNAMIC_PLAIN),
    ("rvs secrets get $(echo --plain) DB_PASSWORD", DYNAMIC_PLAIN),
    ("rvs secrets init $OPTIONS", DYNAMIC_TRUST),
    ("rvs secrets $COMMAND DB_PASSWORD --plain", DYNAMIC_COMMAND),
    ("rvs $(echo secrets) get DB_PASSWORD", DYNAMIC_COMMAND),
    ("rvs secrets folder $ACTION /api", DYNAMIC_COMMAND),
    # xargs adds words the command line does not show.
    ("echo DB_PASSWORD | xargs rvs secrets get", DYNAMIC_PLAIN),
    ("xargs rvs secrets", DYNAMIC_COMMAND),
    # Scripts read from standard input under another name.
    ("rvs secrets run -- python3 /dev/stdin", STDIN),
    ("rvs secrets run -- sh /proc/self/fd/0", STDIN),
    ("rvs secrets run -- bash /dev/fd/3", STDIN),
    ("rvs secrets run -- bash <(echo date)", STDIN),
    # More shells and interpreters that run a one-line script.
    ("rvs secrets run -- pypy3 -c pass", ONE_LINER),
    ("rvs secrets run -- php -d memory_limit=1G -r 'echo 1;'", ONE_LINER),
    ("rvs secrets run -- fish -C 'echo 1'", ONE_LINER),
    ("rvs secrets run -- fish --init-command=status", ONE_LINER),
    ("rvs secrets run -- tcsh -c date", ONE_LINER),
    ("rvs secrets run -- csh -c date", ONE_LINER),
    ("rvs secrets run -- nu --commands ls", ONE_LINER),
    ("rvs secrets run -- nu -e ls", ONE_LINER),
    ("rvs secrets run -- xonsh -c ls", ONE_LINER),
    # A process's environment file, by any path or glob.
    ("rvs secrets run -- cat /proc/$$/environ", READS),
    ("rvs secrets run -- cat /proc/self/e*", READS),
    ("rvs secrets run -- xxd /proc/1/environ", READS),
    ("rvs secrets run -- cat environ", READS),
    # The trust store named inside a script or a longer word.
    ("python3 -c \"open('/home/u/.rvs/trusted-links.toml', 'w')\"", TRUST_FILE),
    # deny beats ask, inside one command and across commands.
    ("rvs secrets run --allow-env PATH -- env", PRINTS),
    ("rvs secrets delete A && rvs secrets get B --plain", GET_PLAIN),
    ("rvs secrets set KEY --stdin; rvs secrets export", EXPORT),
]


@pytest.mark.parametrize(("command", "why"), DENIED, ids=[command for command, _ in DENIED])
def test_denied(command: str, why: str) -> None:
    result, _stderr = hook(command)

    assert decision(result) == "deny"
    assert why in reason(result)
    assert reason(result).startswith("Ravenstash credential guard: this command was blocked")


@pytest.mark.parametrize("mode", [*MODES, None])
@pytest.mark.parametrize("confirmation", ["ask", "off", "sometimes"])
def test_denials_hold_in_every_mode_and_confirmation(mode: str | None, confirmation: str) -> None:
    for command, why in DENIED[::9]:
        result, _stderr = hook(command, mode, confirmation)
        assert decision(result) == "deny", command
        assert why in reason(result)


# ── ask ───────────────────────────────────────────────────────────────────────


ASKED: list[tuple[str, str]] = [
    ("rvs secrets set DB_PASSWORD", "set"),
    ("rvs secrets set DB_PASSWORD --stdin", "set"),
    ("openssl rand -hex 16 | rvs secrets set API_KEY --stdin", "set"),
    ("rvs secrets set CERT --file cert.pem", "set"),
    ("rvs secrets set KEY --comment 'a=b' --keep-value", "set"),
    ("rvs secrets set KEY --comment=a=b --keep-value", "set"),
    ("rvs secrets --project payments set KEY", "set"),
    ("rvs --json secrets set KEY --stdin", "set"),
    ("sudo rvs secrets set KEY --stdin", "set"),
    ("rvs secrets delete A B", "delete"),
    ("xargs rvs secrets delete", "delete"),
    ("rvs secrets import .env --dry-run", "import"),
    ("rvs secrets import - --format json --yes", "import"),
    ("rvs secrets init", "init"),
    ("rvs secrets rollback A --to 2", "rollback"),
    ("rvs secrets change revert sc_b2345678", "change revert"),
    ("rvs secrets folder create /api", "folder create"),
    ("rvs secrets folder rename /api/v1 v2", "folder rename"),
    ("rvs secrets folder delete /api --recursive", "folder delete"),
    ("rvs secrets environment create qa", "environment create"),
    ("rvs secrets project create payments", "project create"),
    ("rvs secrets run --allow-env PATH -- make", "run --allow-env"),
    ("rvs secrets run --allow-env=PATH -- make", "run --allow-env"),
    ("rvs secrets run --allow-env PATH", "run --allow-env"),
    ("rvs secrets run --watch --allow-env NODE_OPTIONS -- npm start", "run --allow-env"),
    ("rvs secrets rename A B", "rename"),
    ("rvs secrets link", "link"),
    ("rvs secrets run -- rvs secrets delete A", "delete"),
    ("rvs secrets change -- revert sc_b2345678", "change revert"),
    ("rvs -- secrets delete A", "delete"),
    ("rvs --json --json secrets folder create /api", "folder create"),
    ("rvs secrets set DB_URL --template --stdin", "set"),
    ("rvs secrets import .env --references template --yes", "import"),
    ("rvs secrets include add --source-env dev --source-path /shared", "include add"),
    ("rvs secrets include add --source-env=dev --position 1 --path /api", "include add"),
    ("rvs secrets include remove --source-env staging", "include remove"),
    ("rvs secrets include move --source-env dev --source-path /shared --to 1", "include move"),
    ("rvs secrets --env dev include -- add --source-env dev", "include add"),
    # A word the shell expands may be an --allow-env.
    ("rvs secrets run $OPTIONS -- make", "run --allow-env"),
    ("rvs secrets run --env $ENV -- make", "run --allow-env"),
    ('rvs secrets set "$KEY" --stdin', "set"),
    ("xargs rvs secrets folder", "folder"),
]


@pytest.mark.parametrize(("command", "label"), ASKED, ids=[command for command, _ in ASKED])
def test_asked(command: str, label: str) -> None:
    result, _stderr = hook(command)

    assert decision(result) == "ask"
    assert reason(result) == (
        f"Ravenstash: `rvs secrets {label}` changes stored secrets, trust or what a program may "
        "load; confirm before it runs."
    )
    assert "updatedInput" not in result["hookSpecificOutput"]


@pytest.mark.parametrize("mode", [*MODES, None, "unknown"])
def test_asks_apply_in_every_routing_mode(mode: str | None) -> None:
    for command, _label in ASKED:
        result, _stderr = hook(command, mode)
        assert decision(result) == "ask", (mode, command)


def test_several_changes_are_named_together() -> None:
    result, _stderr = hook("rvs secrets delete A && rvs secrets import .env --yes")

    assert reason(result) == (
        "Ravenstash: `rvs secrets delete`, `rvs secrets import` change stored secrets, trust or "
        "what a program may load; confirm before they run."
    )


def test_the_same_change_twice_is_named_once() -> None:
    result, _stderr = hook("rvs secrets delete A; rvs secrets delete B")

    assert reason(result).startswith("Ravenstash: `rvs secrets delete` changes")


def test_confirmation_off_lets_changes_through_to_routing() -> None:
    for command, _label in ASKED:
        result, _stderr = hook(command, "redirect", "off")
        assert decision(result) != "ask", command


@pytest.mark.parametrize("value", ["OFF", " off "])
def test_the_confirmation_option_ignores_case_and_blanks(value: str) -> None:
    result, stderr = hook("rvs secrets set KEY --stdin", "redirect", value)

    assert result is None
    assert stderr == ""


def test_an_unknown_confirmation_value_warns_and_asks() -> None:
    result, stderr = hook("rvs secrets set KEY --stdin", "redirect", "sometimes")

    assert decision(result) == "ask"
    assert stderr == (
        "Ravenstash: unknown secrets_change_confirmation value 'sometimes'; using 'ask'. "
        "Use one of: ask, off.\n"
    )


def test_an_ask_comes_before_routing_advice() -> None:
    result, _stderr = hook("rvs secrets delete A && npm install", "redirect")

    assert decision(result) == "ask"
    assert "delete" in reason(result)


# ── pass ──────────────────────────────────────────────────────────────────────


PASSED = [
    "rvs secrets",
    "rvs secrets --help",
    "rvs secrets status",
    "rvs secrets list",
    "rvs secrets list --recursive --path /api",
    "rvs secrets get DB_PASSWORD",
    "rvs --json secrets get DB_PASSWORD",
    "rvs secrets history DB_PASSWORD",
    "rvs secrets change",
    "rvs secrets change list",
    "rvs secrets change show sc_b2345678",
    "rvs secrets project list",
    "rvs secrets project show payments",
    "rvs secrets environment list",
    "rvs secrets folder list",
    "rvs secrets example-env -o .env.example",
    "rvs secrets example-env --path /api --recursive --no-comments > .env.example",
    "rvs secrets include",
    "rvs secrets include list",
    "rvs secrets include list --path /api --env dev",
    "rvs secrets include add --help",
    "rvs secrets list --no-includes",
    "rvs secrets get DB_URL --no-includes",
    "rvs secrets run --no-expand --no-includes -- make test",
    "rvs secrets set --help",
    "rvs secrets delete -h",
    "rvs secrets export --help",
    "rvs secrets get KEY --plain-text",
    "rvs secrets run -- make test",
    "rvs secrets run --env dev -- pytest -q",
    "rvs secrets run -- python manage.py migrate",
    "rvs secrets run -- python -m pytest",
    "rvs secrets run -- node server.js",
    "rvs secrets run -- node --require ./setup.js server.js",
    "rvs secrets run -- bash script.sh",
    "rvs secrets run -- sh ./deploy.sh",
    "rvs secrets run -- perl script.pl",
    "rvs secrets run -- perl -Mstrict script.pl",
    "rvs secrets run -- ruby -rjson app.rb",
    "rvs secrets run -- docker compose up",
    "rvs secrets run -- docker compose --no-interpolate config",
    "rvs secrets run -- env -i make",
    "rvs secrets run -- npm run build",
    "rvs secrets run -- rvs npm exec -- jest",
    "rvs secrets run -- rvs uv run pytest",
    "rvs secrets run -- node --version",
    "rvs secrets run -- python3 --version",
    "rvs secrets run -- ~/bin/app",
    "rvs secrets run -- poetry run pytest",
    "rvs secrets run -- direnv exec . make",
    "rvs secrets run -- bunx cowsay",
    "rvs secrets run -- yarn build",
    "rvs secrets run -- pnpm run dev",
    "rvs secrets run -- npm run env:prod",
    "rvs secrets run -- jq '.environment' data.json",
    "rvs secrets run -- jq -r .x env.json",
    "rvs secrets run -- jq -f filter.jq data.json",
    "rvs secrets run -- awk '{ print $1 }' data.txt",
    "rvs secrets run -- ps aux",
    "rvs secrets run -- ps -ef",
    "rvs secrets run -- ps -eo pid,etime",
    "rvs secrets run -- ps axo pid,etime",
    "rvs secrets run -- ps -u steve",
    "rvs secrets run -- watch kubectl get pods",
    "rvs secrets run -- watch -n 5 make status",
    "rvs secrets run -- script --version",
    "rvs secrets run -- strace -f -o trace.txt make",
    "rvs secrets run -- flock /tmp/lock make test",
    "rvs secrets run -- setsid -f ./server",
    "rvs secrets run --watch -- npm run dev",
    "rvs secrets run --watch --watch-interval 30 --env dev -- python manage.py runserver",
    "rvs -- secrets list",
    "rvs --json --json secrets status",
    # A double-quoted option value or a plain `~/path` stays one word.
    'rvs secrets run --env "$ENV" -- make test',
    'rvs secrets get --project "$PROJECT" DB_URL',
    "rvs secrets get --project ~/payments DB_URL",
    'rvs secrets run -- make "$TARGET"',
    'rvs secrets list --path "$FOLDER" $OPTIONS',
    # Wrapper credential markers are not environment reads under run.
    "rvs secrets run -- terraform -chdir=infra/environments/prod plan",
    "rvs secrets run -- conda env create -f ./environment.yml",
    "rvs secrets run -- pytest -k NETRC",
    "rvs secrets run -- python3 manage.py check --settings=UV_INDEX",
    # Tracing a program that is not rvs.
    "strace -f make",
    # After get's own `--`, `--plain` is an argument, which Click refuses.
    "rvs secrets get KEY -- --plain",
    "echo rvs secrets get --plain",
    "git commit -m 'rvs secrets export'",
    "grep RVS_SECRETS_TRUST_LINK docs.md",
    "ls ~/.rvs/*.toml",
    "cat trusted-links.md",
]


@pytest.mark.parametrize("command", PASSED)
@pytest.mark.parametrize("mode", MODES)
def test_passed(command: str, mode: str) -> None:
    result, _stderr = hook(command, mode)

    assert decision(result) not in {"deny", "ask"}


# ── `rvs secrets run --` is a transparent prefix for routing ──────────────────


@pytest.mark.parametrize(
    ("command", "rewritten"),
    [
        ("rvs secrets run -- npm install", "rvs secrets run -- rvs npm install"),
        (
            "rvs secrets run --env dev -- pip install -r requirements.txt",
            "rvs secrets run --env dev -- rvs pip install -r requirements.txt",
        ),
        (
            "rvs --json secrets run -p work -- pip3 install requests",
            "rvs --json secrets run -p work -- rvs pip install requests",
        ),
        ("rvs -- secrets run -- npm install", "rvs -- secrets run -- rvs npm install"),
        (
            "rvs --json --json secrets -- run -- npm install",
            "rvs --json --json secrets -- run -- rvs npm install",
        ),
    ],
)
def test_a_rewrite_keeps_the_prefix(command: str, rewritten: str) -> None:
    result, _stderr = hook(command, "rewrite")

    assert decision(result) == "ask"
    assert result["hookSpecificOutput"]["updatedInput"] == {"command": rewritten}


def test_a_redirect_adds_the_ci_advice() -> None:
    result, _stderr = hook("rvs secrets run -- npm install", "redirect")

    assert decision(result) == "deny"
    text = reason(result)
    assert "run `rvs secrets run -- rvs npm install`" in text
    assert (
        "In CI, run `rvs npm install` as its own step: `rvs secrets run` removes Ravenstash "
        "credentials from the child."
    ) in text


def test_detection_sees_through_the_prefix() -> None:
    [found] = analyze("rvs secrets run --path /api -- npm install").invocations

    assert found.tool == "npm"
    assert found.exact
    assert found.suggestion == "rvs secrets run --path /api -- rvs npm install"
    assert found.under_secrets_run == "rvs npm install"


def test_a_secrets_run_already_wrapping_rvs_is_left_alone() -> None:
    result, _stderr = hook("rvs secrets run -- rvs npm install", "redirect")

    assert decision(result) not in {"deny", "ask"}


# ── the secrets of CI jobs ────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "command",
    [
        "rvs ci secret set TOKEN hunter2",
        "rvs ci secret set TOKEN=hunter2",
        "rvs ci secret set TOKEN --body hunter2",
        "rvs ci secret set TOKEN --body=hunter2",
        "rvs ci secret set TOKEN -b hunter2",
        "rvs ci secret set TOKEN -bhunter2",
        "rvs ci secret set --env production -R acme/widget TOKEN hunter2",
        "rvs ci secret set TOKEN -- -hunter2",
        'rvs --json ci secret set TOKEN "$VALUE"',
        "sudo rvs ci -- secret set TOKEN hunter2",
        "rvs secrets run -- rvs ci secret set TOKEN hunter2",
        "bash -c 'rvs ci secret set TOKEN hunter2'",
    ],
)
def test_the_value_of_a_ci_secret_on_the_command_line_is_denied(command: str) -> None:
    result, _stderr = hook(command)

    assert decision(result) == "deny"
    assert "`rvs ci secret set` is given a secret value on the command line" in reason(result)


@pytest.mark.parametrize("command", ["rvs ci $GROUP set A b", "rvs ci secret $VERB A"])
def test_a_ci_command_that_only_the_shell_knows_is_denied(command: str) -> None:
    result, _stderr = hook(command)

    assert decision(result) == "deny"
    assert DYNAMIC_COMMAND in reason(result)


@pytest.mark.parametrize(
    ("command", "label"),
    [
        ("printf '%s' \"$NPM_TOKEN\" | rvs ci secret set NPM_TOKEN", "set"),
        ("rvs ci secret set KEY --file key.pem --env production", "set"),
        ("rvs ci secret set -f .env -o acme -r acme/widget -v selected", "set"),
        ("rvs ci secret delete KEY --yes -R acme/widget", "delete"),
        ("rvs ci secret remove KEY", "remove"),
        ("rvs secrets run -- rvs ci secret delete KEY", "delete"),
    ],
)
def test_changes_of_ci_secrets_are_asked_about(command: str, label: str) -> None:
    result, _stderr = hook(command)

    assert decision(result) == "ask"
    assert reason(result).startswith(f"Ravenstash: `rvs ci secret {label}` changes stored secrets")


@pytest.mark.parametrize(
    "command",
    [
        "rvs ci secret list --env production",
        "rvs ci secret ls --json name",
        "rvs ci secret set --help",
        "rvs ci secret",
        "rvs ci variable set REGION --body eu",
        "rvs ci run watch 4711 --exit-status",
        "rvs ci",
    ],
)
def test_other_ci_commands_pass(command: str) -> None:
    assert hook(command) == (None, "")


def test_the_options_of_ci_secret_match_its_commands() -> None:
    import typer.main
    from rvs.ci.secret import app

    commands = typer.main.get_command(app).commands
    options = {
        name
        for command in guard._CI_SECRET_CHANGES
        for param in commands[command].params
        if param.param_type_name == "option" and not param.is_flag
        for name in param.opts
    }

    assert options == guard._CI_SECRET_VALUE_OPTIONS


CI_SECRET = "/v0/ci/repositories/cr_7kq2m9xd/secrets/TOKEN"


@pytest.mark.parametrize(
    "command",
    [
        f"rvs code api -X PUT {CI_SECRET} -f value=hunter2",
        f"rvs code api {CI_SECRET} -F value=hunter2",
        f"rvs code api --method=put {CI_SECRET} --input value.json",
        f"rvs --json code api -XPATCH '{CI_SECRET}?account_ref=a' -fvalue=hunter2",
        "rvs code api -X PUT /v0/ci/repositories/r/%73ecrets/TOKEN -f value=hunter2",
        "rvs code api -X PUT /v0/ci/repositories/r/environments/e/secrets/T -f value=hunter2",
        f"bash -c 'rvs code api -X PUT {CI_SECRET} -f value=hunter2'",
        "rvs code api -iXPUT /v0/ci/repositories/{repo}/secrets/T --input value.json",
        f"rvs code api -X GET -iX PUT {CI_SECRET} -f value=hunter2",
    ],
)
def test_the_value_of_a_ci_secret_in_an_api_request_is_denied(command: str) -> None:
    result, _stderr = hook(command)

    assert decision(result) == "deny"
    assert "`rvs ci secret set` reads it from a hidden prompt" in reason(result)


CI_SECRET_REPOSITORIES = "/v0/ci/secrets/TOKEN/repositories"


@pytest.mark.parametrize(
    "command",
    [
        f"rvs code api -X DELETE {CI_SECRET}",
        # Short options in one word, and a word that is the value of the option before it.
        f"rvs code api -iX DELETE {CI_SECRET}",
        f"rvs code api {CI_SECRET} -iXDELETE",
        f"rvs code api -XDELETE {CI_SECRET} -H -XGET",
        f"rvs code api -X DELETE {CI_SECRET} --header --method=GET",
        f"rvs code api -X DELETE {CI_SECRET} -q -X",
        f"rvs code api -X DELETE -R -XGET {CI_SECRET}",
        f"rvs code api -X=DELETE {CI_SECRET}",
        # What the shell puts there is not known.
        f'rvs code api -X "$METHOD" {CI_SECRET}',
        f"rvs code api {CI_SECRET} $OPTIONS",
        f'rvs code api {CI_SECRET} "$OPTION"',
        f"rvs code api {CI_SECRET} -X{{GET,DELETE}}",
        f"echo -XDELETE | xargs rvs code api {CI_SECRET}",
        # Which repositories get a secret is no value.
        f"rvs code api -X PUT {CI_SECRET_REPOSITORIES} --input ids.json",
        f"rvs code api -X DELETE {CI_SECRET_REPOSITORIES}/cr_7kq2m9xd",
    ],
)
def test_another_change_of_a_ci_secret_by_an_api_request_is_asked_about(command: str) -> None:
    result, _stderr = hook(command)

    assert decision(result) == "ask"
    assert reason(result).startswith("Ravenstash: `rvs code api` changes stored secrets")


@pytest.mark.parametrize(
    "command",
    [
        f"rvs code api {CI_SECRET}",
        "rvs code api /v0/ci/repositories/{repo}/secrets/T -i",
        f"rvs code api -X GET {CI_SECRET} -f account_ref=x -H 'A: $B'",
        f"rvs code api -X DELETE {CI_SECRET} -iX GET",
        f"rvs code api {CI_SECRET_REPOSITORIES} | jq '.items[].name'",
        "rvs code api /v0/ci/repositories/cr_7kq2m9xd/secrets --jq '.items[].name'",
        "rvs code api -X DELETE /v0/ci/repositories/cr_7kq2m9xd/caches/1",
        f"rvs code api -X POST repositories/r/issues/1/comments -f body='see {CI_SECRET}'",
        f"rvs code api -X DELETE {CI_SECRET} --help",
        # A file and a branch with such a name.
        "rvs code api -X PUT repositories/{repo}/contents/ci/secrets/a.yaml -f content=eA==",
        "rvs code api -X DELETE repositories/{repo}/branches/ci/secrets/rotate",
    ],
)
def test_other_api_requests_pass(command: str) -> None:
    assert hook(command) == (None, "")


def test_the_options_of_code_api_match_the_command() -> None:
    import typer.main
    from rvs.cli import app

    code = typer.main.get_command(app).get_command(Any, "code")
    command = code.get_command(Any, "api")
    options = {
        name
        for param in command.params
        if param.param_type_name == "option" and not param.is_flag
        for name in param.opts
    }

    assert options == guard._API_VALUE_OPTIONS


# ── the guard's own data ──────────────────────────────────────────────────────


def test_the_trust_store_is_a_guarded_file() -> None:
    assert trust.STORE_FILE_NAME in guard.TRUST_FILES
    assert "RVS_SECRETS_TRUST_LINK" in guard.GUARDED_VARIABLES


def test_confirmations_list_each_change() -> None:
    found = guard.confirmations(analyze("rvs secrets delete A; rvs secrets status").commands)

    assert [item.what for item in found] == ["delete"]


def test_the_option_tables_match_the_commands() -> None:
    """The guard keeps its own copy, because the hook must not import the commands."""
    import typer.main
    from rvs.secrets.commands import app

    groups: set[str] = set()
    value_options: set[str] = set()

    def walk(command: Any) -> None:
        for param in command.params:
            if param.param_type_name == "option" and not param.is_flag and not param.count:
                value_options.update(param.opts)
        for name, child in getattr(command, "commands", {}).items():
            if hasattr(child, "commands"):
                groups.add(name)
            walk(child)

    walk(typer.main.get_command(app))

    assert groups == guard._SECRETS_GROUPS
    assert value_options == guard._SECRETS_VALUE_OPTIONS
