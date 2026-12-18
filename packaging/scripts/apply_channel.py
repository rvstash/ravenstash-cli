"""Switch a source checkout to the names of one release channel before a build.

A source tree always selects the stable channel. An insiders build runs this
script in its own checkout, before any build step, so that the trusted workflow
decides the channel and a source commit cannot. It rewrites the ``CHANNEL``
line of ``rvs/identity.py`` and replaces ``packaging/identity.env`` with the
channel's profile; it changes nothing else.
"""

from __future__ import annotations

import argparse
import re
import shutil
from pathlib import Path


CHANNEL_LINE = re.compile(r'^CHANNEL = "(?P<channel>[a-z]+)"$', re.MULTILINE)
PROFILES = {"insiders": "packaging/identity-insiders.env"}


def apply_channel(root: Path, channel: str) -> None:
    if channel not in PROFILES:
        raise ValueError(f"unknown release channel: {channel}")
    identity_module = root / "rvs" / "identity.py"
    source = identity_module.read_text(encoding="utf-8")
    matches = list(CHANNEL_LINE.finditer(source))
    if len(matches) != 1 or matches[0]["channel"] != "stable":
        raise ValueError(f'expected one CHANNEL = "stable" line in {identity_module}')
    identity_module.write_text(
        CHANNEL_LINE.sub(f'CHANNEL = "{channel}"', source, count=1), encoding="utf-8"
    )

    profile = root / PROFILES[channel]
    lines = profile.read_text(encoding="utf-8").splitlines()
    if f"RAVENSTASH_CLI_CHANNEL={channel}" not in lines:
        raise ValueError(f"{profile} does not describe the {channel} channel")
    shutil.copyfile(profile, root / "packaging" / "identity.env")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("channel", choices=sorted(PROFILES))
    parser.add_argument("--root", type=Path, default=Path.cwd())
    arguments = parser.parse_args()
    try:
        apply_channel(arguments.root, arguments.channel)
    except ValueError as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
