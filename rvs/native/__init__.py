"""Native package-manager wrapper commands."""

# Until Cargo, NuGet, Go, and Composer repositories are announced, `rvs --help` does
# not list `rvs cargo`, `rvs dotnet`, `rvs go`, and `rvs composer`; the commands run.
NEW_FORMAT_COMMANDS_HIDDEN = True
