"""`rvs art audit`: read a project's npm and PyPI dependencies and audit them.

The readers only parse local files; nothing here resolves a version range or
runs package code. Only package names, versions, and a direct/transitive flag
are sent to Ravenstash.
"""
