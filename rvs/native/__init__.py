"""Native package-manager wrapper commands."""

# While Cargo, NuGet, Go, and Composer repositories are in private beta, `rvs --help`
# does not list `rvs cargo`, `rvs dotnet`, `rvs go`, and `rvs composer`; the commands run.
NEW_FORMAT_COMMANDS_HIDDEN = True
