"""Native package-manager wrapper commands."""

# `rvs --help` lists `rvs cargo`, `rvs dotnet`, `rvs go`, and `rvs composer`, and
# `rvs art package --help` lists `publish`. True hides them; the commands still run.
NEW_FORMAT_COMMANDS_HIDDEN = False
