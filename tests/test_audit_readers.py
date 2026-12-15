"""Readers of `rvs art audit`: lockfiles, installed packages, and SBOMs."""

import json
import subprocess
import textwrap
from pathlib import Path

import pytest
from rvs.artifacts.audit import inputs, npm, pypi, sbom
from rvs.artifacts.audit.model import Package, ReaderError, classify_scopes
from rvs.artifacts.audit.service import merge_packages


def _write(path: Path, content: str | dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(content) if isinstance(content, dict) else textwrap.dedent(content)
    path.write_text(text, encoding="utf-8")
    return path


def _coordinates(packages: list[Package]) -> set[tuple[str, str]]:
    return {(item.name, item.version) for item in packages}


def _by_name(packages: list[Package]) -> dict[str, Package]:
    return {item.name: item for item in packages}


# ── package-lock.json ──

_ROOT_MANIFEST = {
    "name": "app",
    "dependencies": {"foo": "npm:bar@1.0.0", "JSONStream": "^1.3.5", "local": "file:../local"},
    "devDependencies": {"jest": "^29.0.0"},
    "optionalDependencies": {"fsevents": "^2.0.0"},
}


@pytest.mark.parametrize("version", [2, 3])
def test_package_lock_reads_real_names_flags_and_skips_links(tmp_path: Path, version: int):
    lock = _write(
        tmp_path / "package-lock.json",
        {
            "lockfileVersion": version,
            "packages": {
                "": _ROOT_MANIFEST,
                "node_modules/foo": {
                    "name": "bar",
                    "version": "1.0.0",
                    "resolved": "https://registry.npmjs.org/bar/-/bar-1.0.0.tgz",
                },
                "node_modules/JSONStream": {"version": "1.3.5"},
                "node_modules/local": {"resolved": "../local", "link": True},
                "node_modules/jest": {"version": "29.0.0", "dev": True},
                "node_modules/jest/node_modules/chalk": {"version": "4.1.2", "dev": True},
                "node_modules/fsevents": {"version": "2.3.3", "optional": True},
                "node_modules/both": {"version": "1.0.0", "devOptional": True},
                "node_modules/gitdep": {
                    "version": "1.0.0",
                    "resolved": "git+ssh://git@github.com/x/y.git#abc",
                },
                "node_modules/tarball": {
                    "version": "1.0.0",
                    "resolved": "https://example.test/files/tarball.tgz",
                },
                "node_modules/filedep": {"version": "1.0.0", "resolved": "file:../filedep"},
            },
        },
    )

    result = npm.read_package_lock(lock)

    packages = _by_name(result.packages)
    assert set(packages) == {"bar", "JSONStream", "jest", "chalk", "fsevents", "both"}
    assert packages["bar"].direct and packages["JSONStream"].direct
    assert packages["jest"].dev and packages["jest"].direct
    assert packages["chalk"].dev and not packages["chalk"].direct
    assert packages["fsevents"].optional and not packages["fsevents"].dev
    both = packages["both"]
    assert both.dev_optional and not both.dev and not both.optional
    assert not both.omitted(frozenset({"dev"})) and not both.omitted(frozenset({"optional"}))
    assert both.omitted(frozenset({"dev", "optional"}))
    assert {(item.name, item.detail) for item in result.not_from_registry} == {
        ("gitdep", "Git"),
        ("tarball", "tarball URL"),
        ("filedep", "local path"),
        ("local", "local path"),
    }


def test_package_lock_reads_github_packages_tarballs_as_registry_packages(tmp_path):
    lock = _write(
        tmp_path / "package-lock.json",
        {
            "lockfileVersion": 3,
            "packages": {
                "": {"name": "app", "dependencies": {"@o/p": "^1.0.0"}},
                "node_modules/@o/p": {
                    "version": "1.0.0",
                    "resolved": "https://npm.pkg.github.com/download/@o/p/1.0.0/0123abcd",
                    "integrity": "sha512-x",
                },
                "node_modules/q": {
                    "version": "2.0.0",
                    "resolved": "https://npm.pkg.github.com/download/@o/other/2.0.0/0123abcd",
                    "integrity": "sha512-y",
                },
            },
        },
    )
    result = npm.read_package_lock(lock)
    assert _coordinates(result.packages) == {("@o/p", "1.0.0")}
    assert [(item.name, item.detail) for item in result.not_from_registry] == [("q", "tarball URL")]


def test_package_lock_workspaces_object_form_and_local_folders(tmp_path):
    lock = _write(
        tmp_path / "package-lock.json",
        {
            "lockfileVersion": 3,
            "packages": {
                "": {"name": "root", "workspaces": {"packages": ["./apps/*"]}},
                "apps/web": {"name": "web", "version": "1.0.0"},
                "node_modules/web": {"resolved": "apps/web", "link": True},
                "libs/util": {"name": "util", "version": "1.0.0"},
                "node_modules/util": {"resolved": "libs/util", "link": True},
            },
        },
    )
    result = npm.read_package_lock(lock)
    assert result.packages == []
    assert [(item.name, item.detail) for item in result.not_from_registry] == [
        ("util", "local path")
    ]


def test_package_lock_workspace_members_are_skipped_and_their_dependencies_direct(tmp_path):
    lock = _write(
        tmp_path / "package-lock.json",
        {
            "lockfileVersion": 3,
            "packages": {
                "": {"name": "root", "workspaces": ["packages/*"]},
                "packages/web": {"name": "web", "version": "1.0.0", "dependencies": {"x": "1"}},
                "node_modules/web": {"resolved": "packages/web", "link": True},
                "packages/web/node_modules/x": {"version": "1.0.0"},
            },
        },
    )
    result = npm.read_package_lock(lock)
    assert [(item.name, item.direct) for item in result.packages] == [("x", True)]
    assert result.not_from_registry == []


def test_package_lock_version_1_is_refused(tmp_path):
    lock = _write(tmp_path / "package-lock.json", {"lockfileVersion": 1, "dependencies": {}})
    with pytest.raises(ReaderError, match="regenerate with npm 7 or later"):
        npm.read_package_lock(lock)


def test_package_lock_unknown_version_and_bad_json_are_refused(tmp_path):
    with pytest.raises(ReaderError, match="rvs reads versions 2 and 3"):
        npm.read_package_lock(_write(tmp_path / "a" / "package-lock.json", {"lockfileVersion": 9}))
    broken = tmp_path / "b" / "package-lock.json"
    broken.parent.mkdir()
    broken.write_text("{", encoding="utf-8")
    with pytest.raises(ReaderError, match="Cannot read"):
        npm.read_package_lock(broken)
    with pytest.raises(ReaderError, match="not an npm lockfile"):
        npm.read_package_lock(_write(tmp_path / "c" / "package-lock.json", "[]"))


def test_hidden_lockfile_takes_direct_names_from_package_json(tmp_path):
    _write(tmp_path / "package.json", {"dependencies": {"a": "^1"}})
    _write(
        tmp_path / "node_modules" / ".package-lock.json",
        {
            "lockfileVersion": 3,
            "packages": {
                "node_modules/a": {"version": "1.0.0"},
                "node_modules/b": {"version": "2.0.0"},
            },
        },
    )
    result = npm.read_installed(tmp_path)
    assert {(item.name, item.direct) for item in result.packages} == {("a", True), ("b", False)}


def test_installed_package_json_walk_keeps_case_reads_aliases_and_skips_links(tmp_path):
    _write(tmp_path / "package.json", {"dependencies": {"foo": "npm:bar@1", "JSONStream": "1"}})
    modules = tmp_path / "node_modules"
    _write(modules / "foo" / "package.json", {"name": "bar", "version": "1.0.0"})
    _write(modules / "JSONStream" / "package.json", {"name": "JSONStream", "version": "1.3.5"})
    _write(modules / "@scope" / "pkg" / "package.json", {"name": "@scope/pkg", "version": "2.0.0"})
    _write(
        modules / "JSONStream" / "node_modules" / "through" / "package.json",
        {"name": "through", "version": "2.3.8"},
    )
    _write(
        modules / "gitpkg" / "package.json",
        {"name": "gitpkg", "version": "1.0.0", "_resolved": "git+https://example.test/x.git"},
    )
    _write(modules / ".bin" / "package.json", {"name": "bin", "version": "1.0.0"})
    (tmp_path / "member").mkdir()
    _write(tmp_path / "member" / "package.json", {"name": "member", "version": "1.0.0"})
    (modules / "member").symlink_to(tmp_path / "member", target_is_directory=True)

    result = npm.read_installed(tmp_path)

    assert {(item.name, item.version, item.direct) for item in result.packages} == {
        ("bar", "1.0.0", True),
        ("JSONStream", "1.3.5", True),
        ("@scope/pkg", "2.0.0", False),
        ("through", "2.3.8", False),
    }
    assert result.not_from_registry[0].name == "gitpkg"
    assert any("--omit dev needs a lockfile" in note for note in result.notes)


def test_pnpm_node_modules_is_read_through_its_lockfile(tmp_path):
    (tmp_path / "node_modules" / ".pnpm").mkdir(parents=True)
    with pytest.raises(ReaderError, match="installed by pnpm"):
        npm.read_installed(tmp_path)
    _write(
        tmp_path / "node_modules" / ".pnpm" / "lock.yaml",
        """
        lockfileVersion: '9.0'
        importers:
          .:
            dependencies:
              a: {specifier: ^1.0.0, version: 1.0.0}
        packages:
          a@1.0.0: {resolution: {integrity: sha512-x}}
        snapshots:
          a@1.0.0: {}
        """,
    )
    assert _coordinates(npm.read_installed(tmp_path).packages) == {("a", "1.0.0")}


# ── pnpm-lock.yaml ──

_PNPM_9 = """
lockfileVersion: '9.0'
importers:
  .:
    dependencies:
      a:
        specifier: ^1.0.0
        version: 1.0.0(peer@2.0.0)
      alias:
        specifier: npm:real@^3.0.0
        version: real@3.0.0
      ws:
        specifier: link:packages/ws
        version: link:packages/ws
    optionalDependencies:
      opt:
        specifier: ^1.0.0
        version: 1.0.0
    devDependencies:
      tool:
        specifier: ^5.0.0
        version: 5.0.0
packages:
  a@1.0.0:
    resolution: {integrity: sha512-a}
  peer@2.0.0:
    resolution: {integrity: sha512-p}
  real@3.0.0:
    resolution: {integrity: sha512-r}
  opt@1.0.0:
    resolution: {integrity: sha512-o}
  tool@5.0.0:
    resolution: {integrity: sha512-t}
  tooldep@1.0.0:
    resolution: {integrity: sha512-td}
  '@Scope/Mixed@1.0.0':
    resolution: {integrity: sha512-m}
  gitpkg@https://codeload.github.com/x/y/tar.gz/abc:
    resolution: {tarball: https://codeload.github.com/x/y/tar.gz/abc}
    version: 1.0.0
  localpkg@file:vendor/localpkg:
    resolution: {directory: vendor/localpkg, type: directory}
    version: 1.0.0
snapshots:
  a@1.0.0(peer@2.0.0):
    dependencies:
      peer: 2.0.0
  peer@2.0.0: {}
  real@3.0.0:
    dependencies:
      '@Scope/Mixed': 1.0.0
  '@Scope/Mixed@1.0.0': {}
  opt@1.0.0:
    optional: true
  tool@5.0.0:
    dependencies:
      tooldep: 1.0.0
  tooldep@1.0.0: {}
"""


def test_pnpm_9_reads_aliases_peers_scopes_and_flags(tmp_path):
    result = npm.read_pnpm_lock(_write(tmp_path / "pnpm-lock.yaml", _PNPM_9))
    packages = _by_name(result.packages)
    assert set(packages) == {"a", "peer", "real", "opt", "tool", "tooldep", "@Scope/Mixed"}
    assert packages["a"].direct and packages["real"].direct and not packages["peer"].direct
    assert packages["tool"].dev and packages["tooldep"].dev and not packages["a"].dev
    assert packages["opt"].optional and not packages["opt"].dev
    assert not packages["@Scope/Mixed"].dev
    assert {(item.name, item.detail) for item in result.not_from_registry} == {
        ("gitpkg", "Git"),
        ("localpkg", "local path"),
    }


def test_pnpm_6_reads_dev_flags_and_non_registry_keys(tmp_path):
    lock = _write(
        tmp_path / "pnpm-lock.yaml",
        """
        lockfileVersion: '6.0'
        dependencies:
          a:
            specifier: ^1.0.0
            version: 1.0.0(peer@2.0.0)
          alias:
            specifier: npm:real@^3.0.0
            version: /real@3.0.0
        devDependencies:
          tool:
            specifier: ^5.0.0
            version: 5.0.0
        packages:
          /a@1.0.0(peer@2.0.0):
            resolution: {integrity: sha512-a}
            dev: false
          /real@3.0.0:
            resolution: {integrity: sha512-r}
            dev: false
          /tool@5.0.0:
            resolution: {integrity: sha512-t}
            dev: true
          /opt@1.0.0:
            resolution: {integrity: sha512-o}
            optional: true
          github.com/x/y/abc:
            resolution: {tarball: https://codeload.github.com/x/y/tar.gz/abc}
            name: y
            version: 1.0.0
        """,
    )
    result = npm.read_pnpm_lock(lock)
    packages = _by_name(result.packages)
    assert set(packages) == {"a", "real", "tool", "opt"}
    assert packages["a"].direct and packages["real"].direct
    assert packages["tool"].dev and packages["opt"].optional
    assert [(item.name, item.detail) for item in result.not_from_registry] == [("y", "Git")]


@pytest.mark.parametrize("version", ["'5.4'", "'10.0'", "''"])
def test_pnpm_unknown_lockfile_versions_are_refused(tmp_path, version):
    lock = _write(tmp_path / "pnpm-lock.yaml", f"lockfileVersion: {version}\n")
    with pytest.raises(ReaderError, match="versions 6 and 9"):
        npm.read_pnpm_lock(lock)


# ── yarn.lock ──


def test_yarn_classic_reads_aliases_dev_flags_and_non_registry_entries(tmp_path):
    _write(
        tmp_path / "package.json",
        {
            "dependencies": {"left-pad": "^1.0.0", "alias": "npm:real@^2.0.0", "gitdep": "x/y"},
            "devDependencies": {"jest": "^29.0.0"},
        },
    )
    lock = _write(
        tmp_path / "yarn.lock",
        """\
        # THIS IS AN AUTOGENERATED FILE. DO NOT EDIT THIS FILE DIRECTLY.
        # yarn lockfile v1


        "alias@npm:real@^2.0.0":
          version "2.1.0"
          resolved "https://registry.yarnpkg.com/real/-/real-2.1.0.tgz#abc"

        jest@^29.0.0:
          version "29.0.0"
          resolved "https://registry.yarnpkg.com/jest/-/jest-29.0.0.tgz#def"
          dependencies:
            chalk "^4.0.0"

        chalk@^4.0.0, chalk@^4.1.0:
          version "4.1.2"
          resolved "https://registry.yarnpkg.com/chalk/-/chalk-4.1.2.tgz"

        "left-pad@^1.0.0":
          version "1.3.0"
          resolved "https://registry.yarnpkg.com/left-pad/-/left-pad-1.3.0.tgz"
          optionalDependencies:
            "@Scope/opt" "1.0.0"

        "@Scope/opt@1.0.0":
          version "1.0.0"

        "gitdep@x/y":
          version "1.0.0"
          resolved "https://codeload.github.com/x/y/tar.gz/abc"

        "localdep@file:../local":
          version "1.0.0"
        """,
    )
    result = npm.read_yarn_lock(lock)
    packages = _by_name(result.packages)
    assert set(packages) == {"real", "jest", "chalk", "left-pad", "@Scope/opt"}
    assert packages["real"].direct and packages["left-pad"].direct and packages["jest"].direct
    assert packages["jest"].dev and packages["chalk"].dev
    assert not packages["left-pad"].dev and not packages["@Scope/opt"].dev
    assert {(item.name, item.detail) for item in result.not_from_registry} == {
        ("gitdep", "Git"),
        ("localdep", "local path"),
    }


def test_yarn_berry_reads_resolutions_patches_and_workspaces(tmp_path):
    _write(
        tmp_path / "package.json", {"workspaces": ["packages/*"], "dependencies": {"a": "^1.0.0"}}
    )
    _write(tmp_path / "packages" / "web" / "package.json", {"devDependencies": {"tool": "^2.0.0"}})
    lock = _write(
        tmp_path / "yarn.lock",
        """\
        # This file is generated by running "yarn install" inside your project.

        __metadata:
          version: 8
          cacheKey: 10c0

        "a@npm:^1.0.0":
          version: 1.0.0
          resolution: "a@npm:1.0.0"
          dependencies:
            b: "npm:^1.0.0"
          languageName: node
          linkType: hard

        "b@npm:^1.0.0":
          version: 1.1.0
          resolution: "b@npm:1.1.0"
          languageName: node
          linkType: hard

        "tool@npm:^2.0.0":
          version: 2.0.0
          resolution: "tool@npm:2.0.0::__archiveUrl=https%3A%2F%2Fnpm.example.test%2Ftool-2.0.0.tgz"
          languageName: node
          linkType: hard

        "alias@npm:real@^3.0.0":
          version: 3.0.0
          resolution: "real@npm:3.0.0"
          languageName: node
          linkType: hard

        "typescript@patch:typescript@npm%3A^5.0.0#optional!builtin<compat/typescript>":
          version: 5.3.3
          resolution: "typescript@patch:typescript@npm%3A5.3.3#optional!builtin<compat/typescript>::version=5.3.3&hash=e012d7"
          languageName: node
          linkType: hard

        "gitdep@https://github.com/x/y.git#commit=abc":
          version: 1.0.0
          resolution: "gitdep@https://github.com/x/y.git#commit=abc"
          languageName: node
          linkType: hard

        "linked@link:../linked::locator=root%40workspace%3A.":
          version: 0.0.0-use.local
          resolution: "linked@link:../linked::locator=root%40workspace%3A."
          languageName: node
          linkType: soft

        "root@workspace:.":
          version: 0.0.0-use.local
          resolution: "root@workspace:."
          languageName: unknown
          linkType: soft

        "web@workspace:packages/web":
          version: 0.0.0-use.local
          resolution: "web@workspace:packages/web"
          languageName: unknown
          linkType: soft
        """,
    )
    result = npm.read_yarn_lock(lock)
    packages = _by_name(result.packages)
    assert set(packages) == {"a", "b", "tool", "real", "typescript"}
    assert packages["typescript"].version == "5.3.3"
    assert packages["a"].direct and not packages["b"].direct and not packages["b"].dev
    assert packages["tool"].dev and packages["tool"].direct
    assert {(item.name, item.detail) for item in result.not_from_registry} == {
        ("gitdep", "Git"),
        ("linked", "local path"),
    }


# ── npm discovery ──


def _options(*formats: str, **kwargs) -> inputs.Options:
    return inputs.Options(formats=formats or ("npm", "pypi"), **kwargs)  # type: ignore[arg-type]


def test_npm_lockfile_ambiguity_asks_for_lockfile(tmp_path):
    _write(tmp_path / "package-lock.json", {"lockfileVersion": 3, "packages": {}})
    _write(tmp_path / "yarn.lock", "# yarn lockfile v1\n")
    found = inputs.collect([tmp_path], [], _options("npm"))
    assert "--lockfile PATH" in found["npm"].errors[0]
    assert found["npm"].results == []

    chosen = inputs.collect([tmp_path], [tmp_path / "yarn.lock"], _options("npm"))
    assert chosen["npm"].errors == []
    assert chosen["npm"].results[0].source.endswith("yarn.lock")


def test_shrinkwrap_wins_over_package_lock_and_pnpm_over_yarn(tmp_path):
    lock = {"lockfileVersion": 3, "packages": {"node_modules/a": {"version": "1.0.0"}}}
    _write(tmp_path / "npm-shrinkwrap.json", lock)
    _write(tmp_path / "package-lock.json", {"lockfileVersion": 1})
    found = inputs.collect([tmp_path], [], _options("npm"))
    assert found["npm"].results[0].source.endswith("npm-shrinkwrap.json")

    other = tmp_path / "other"
    _write(other / "pnpm-lock.yaml", "lockfileVersion: '9.0'\npackages: {}\n")
    _write(other / "yarn.lock", "# yarn lockfile v1\n")
    found = inputs.collect([other], [], _options("npm"))
    assert found["npm"].results[0].source.endswith("pnpm-lock.yaml")
    assert "ignored" in found["npm"].results[0].notes[0]


def test_yarn_plug_n_play_without_lockfile_and_unlocked_projects_explain(tmp_path):
    _write(tmp_path / "package.json", {"name": "x"})
    _write(tmp_path / ".pnp.cjs", "")
    found = inputs.collect([tmp_path], [], _options("npm"))
    assert "Plug'n'Play" in found["npm"].errors[0]

    plain = tmp_path / "plain"
    _write(plain / "package.json", {"name": "x"})
    found = inputs.collect([plain], [], _options("npm"))
    assert "no npm lockfile and no node_modules" in found["npm"].errors[0]

    pnp_env = inputs.collect([tmp_path], [], _options("npm", env=True))
    assert "audit its yarn.lock instead" in pnp_env["npm"].errors[0]


def test_env_reads_node_modules_even_with_a_lockfile(tmp_path):
    _write(tmp_path / "package.json", {"dependencies": {"a": "1"}})
    _write(tmp_path / "package-lock.json", {"lockfileVersion": 3, "packages": {}})
    _write(tmp_path / "node_modules" / "a" / "package.json", {"name": "a", "version": "1.0.0"})
    found = inputs.collect([tmp_path], [], _options("npm", env=True))
    assert _coordinates(found["npm"].results[0].packages) == {("a", "1.0.0")}
    empty = tmp_path / "empty"
    _write(empty / "package.json", {"name": "x"})
    assert (
        "no node_modules" in inputs.collect([empty], [], _options("npm", env=True))["npm"].errors[0]
    )


# ── uv.lock ──

_UV_LOCK = """
version = 1
revision = 2
requires-python = ">=3.12"

[[package]]
name = "app"
version = "0.1.0"
source = { editable = "." }
dependencies = [
    { name = "Requests" },
    { name = "numpy", version = "1.26.4", source = { registry = "https://pypi.org/simple" }, marker = "python_full_version < '3.13'" },
    { name = "numpy", version = "2.1.0", source = { registry = "https://pypi.org/simple" }, marker = "python_full_version >= '3.13'" },
    { name = "localdep" },
    { name = "gitdep" },
]

[package.optional-dependencies]
socks = [{ name = "pysocks" }]

[package.dev-dependencies]
dev = [{ name = "pytest" }]

[[package]]
name = "Requests"
version = "2.32.3"
source = { registry = "https://pypi.org/simple" }
dependencies = [{ name = "urllib3", extra = ["brotli"] }]

[[package]]
name = "urllib3"
version = "2.2.3"
source = { registry = "https://pypi.org/simple" }

[package.optional-dependencies]
brotli = [{ name = "brotli" }]

[[package]]
name = "brotli"
version = "1.1.0"
source = { registry = "https://pypi.org/simple" }

[[package]]
name = "numpy"
version = "1.26.4"
source = { registry = "https://pypi.org/simple" }

[[package]]
name = "numpy"
version = "2.1.0"
source = { registry = "https://pypi.org/simple" }

[[package]]
name = "pysocks"
version = "1.7.1"
source = { registry = "https://pypi.org/simple" }

[[package]]
name = "pytest"
version = "8.3.3"
source = { registry = "https://pypi.org/simple" }
dependencies = [{ name = "pluggy" }]

[[package]]
name = "pluggy"
version = "1.5.0"
source = { registry = "https://pypi.org/simple" }

[[package]]
name = "localdep"
version = "0.2.0"
source = { directory = "../localdep" }

[[package]]
name = "gitdep"
version = "0.3.0"
source = { git = "https://example.test/x.git?rev=main#abc" }
"""


def test_uv_lock_reads_every_version_scopes_and_sources(tmp_path):
    result = pypi.read_uv_lock(_write(tmp_path / "uv.lock", _UV_LOCK))
    assert _coordinates(result.packages) == {
        ("Requests", "2.32.3"),
        ("urllib3", "2.2.3"),
        ("brotli", "1.1.0"),
        ("numpy", "1.26.4"),
        ("numpy", "2.1.0"),
        ("pysocks", "1.7.1"),
        ("pytest", "8.3.3"),
        ("pluggy", "1.5.0"),
    }
    flags = {(item.name, item.version): item for item in result.packages}
    assert flags[("numpy", "1.26.4")].direct and flags[("numpy", "2.1.0")].direct
    assert flags[("Requests", "2.32.3")].direct and not flags[("urllib3", "2.2.3")].direct
    assert not flags[("brotli", "1.1.0")].dev
    assert flags[("pytest", "8.3.3")].dev and flags[("pluggy", "1.5.0")].dev
    assert flags[("pysocks", "1.7.1")].optional
    assert {(item.name, item.detail) for item in result.not_from_registry} == {
        ("localdep", "local path"),
        ("gitdep", "Git"),
    }


def test_uv_lock_workspace_members_and_unknown_versions(tmp_path):
    lock = _write(
        tmp_path / "uv.lock",
        """
        version = 1

        [manifest]
        members = ["lib", "web"]

        [[package]]
        name = "web"
        version = "1.0.0"
        source = { editable = "packages/web" }
        dependencies = [{ name = "lib" }, { name = "x" }]

        [[package]]
        name = "lib"
        version = "1.0.0"
        source = { editable = "packages/lib" }

        [[package]]
        name = "other"
        version = "1.0.0"
        source = { editable = "../other" }

        [[package]]
        name = "x"
        version = "1.0.0"
        source = { registry = "https://pypi.org/simple" }
        """,
    )
    result = pypi.read_uv_lock(lock)
    assert [(item.name, item.direct) for item in result.packages] == [("x", True)]
    assert [(item.name, item.detail) for item in result.not_from_registry] == [
        ("other", "editable install")
    ]
    with pytest.raises(ReaderError, match="rvs reads version 1"):
        pypi.read_uv_lock(_write(tmp_path / "v2" / "uv.lock", "version = 2\n"))


# ── poetry.lock and pylock.toml ──


def test_poetry_lock_groups_categories_and_sources(tmp_path):
    _write(
        tmp_path / "pyproject.toml",
        """
        [tool.poetry.dependencies]
        python = "^3.12"
        Django = "^5.1"

        [tool.poetry.group.dev.dependencies]
        pytest = "^8"
        """,
    )
    lock = _write(
        tmp_path / "poetry.lock",
        """
        [[package]]
        name = "Django"
        version = "5.1.2"
        optional = false
        groups = ["main"]

        [[package]]
        name = "pytest"
        version = "8.3.3"
        optional = false
        groups = ["dev"]

        [[package]]
        name = "old-style"
        version = "1.0.0"
        category = "dev"

        [[package]]
        name = "extra-only"
        version = "1.0.0"
        optional = true
        groups = ["main"]

        [[package]]
        name = "internal"
        version = "2.0.0"
        [package.source]
        type = "legacy"
        url = "https://index.example.test/simple"
        reference = "private"

        [[package]]
        name = "gitpkg"
        version = "0.1.0"
        [package.source]
        type = "git"
        url = "https://example.test/gitpkg.git"

        [[package]]
        name = "localpkg"
        version = "0.1.0"
        [package.source]
        type = "directory"
        url = "../localpkg"

        [metadata]
        lock-version = "2.1"
        """,
    )
    result = pypi.read_poetry_lock(lock)
    packages = _by_name(result.packages)
    assert set(packages) == {"Django", "pytest", "old-style", "extra-only", "internal"}
    assert packages["Django"].direct and not packages["Django"].dev
    assert packages["pytest"].dev and packages["pytest"].direct
    assert packages["old-style"].dev and packages["extra-only"].optional
    assert {(item.name, item.detail) for item in result.not_from_registry} == {
        ("gitpkg", "Git"),
        ("localpkg", "local path"),
    }


def test_pylock_reads_index_packages_and_lists_others(tmp_path):
    _write(tmp_path / "pyproject.toml", '[project]\ndependencies = ["attrs>=25"]\n')
    lock = _write(
        tmp_path / "pylock.toml",
        """
        lock-version = "1.0"
        created-by = "test"

        [[packages]]
        name = "attrs"
        version = "25.1.0"
        index = "https://pypi.org/simple"

        [[packages]]
        name = "vcspkg"
        [packages.vcs]
        type = "git"
        url = "https://example.test/x.git"
        commit-id = "abc"

        [[packages]]
        name = "editable"
        [packages.directory]
        path = "."
        editable = true

        [[packages]]
        name = "archived"
        [packages.archive]
        url = "https://example.test/archived.tar.gz"

        [[packages]]
        name = "unversioned"
        index = "https://pypi.org/simple"
        """,
    )
    result = pypi.read_pylock(lock)
    assert [(item.name, item.direct) for item in result.packages] == [("attrs", True)]
    assert [(item.name, item.detail) for item in result.not_from_registry] == [
        ("vcspkg", "Git"),
        ("editable", "editable install"),
        ("archived", "URL"),
        ("unversioned", "no version"),
    ]
    with pytest.raises(ReaderError, match="lock-version"):
        pypi.read_pylock(_write(tmp_path / "v2" / "pylock.toml", 'lock-version = "2.0"\n'))


# ── requirements.txt ──


def test_requirements_follow_includes_ignore_constraints_and_index_lines(tmp_path):
    _write(
        tmp_path / "base.txt",
        "attrs[extra]==25.1.0 ; python_version >= '3.8'\n-r requirements.txt\n",
    )
    _write(tmp_path / "constraints.txt", "never==1.0.0\n")
    requirements = _write(
        tmp_path / "requirements.txt",
        """\
        -i https://user:secret@index.example.test/simple
        --extra-index-url https://other.example.test/simple
        --find-links ./wheels
        -r base.txt
        --requirement=missing-but-skipped.txt
        -c constraints.txt
        Django==5.1.2 \\
            --hash=sha256:abc
        requests>=2  # not pinned
        numpy==1.*
        exact===1.0
        -e git+https://example.test/x.git#egg=editable_pkg
        --editable ./local
        pkg @ https://example.test/pkg-1.0.whl
        https://example.test/direct-2.0.tar.gz
        ./vendor/thing
        git+https://example.test/y.git@v1#egg=ygit
        not a requirement ===
        """,
    )
    (tmp_path / "missing-but-skipped.txt").write_text("", encoding="utf-8")

    result = pypi.read_requirements(requirements)

    assert _coordinates(result.packages) == {
        ("attrs", "25.1.0"),
        ("Django", "5.1.2"),
        ("exact", "1.0"),
    }
    assert {item.name for item in result.not_pinned} >= {"requests", "numpy"}
    assert {(item.name, item.detail) for item in result.not_from_registry} == {
        ("editable_pkg", "editable install"),
        ("local", "editable install"),
        ("pkg", "URL or local path"),
        ("direct-2.0.tar.gz", "URL or local path"),
        ("thing", "URL or local path"),
        ("ygit", "Git"),
    }
    text = repr(result)
    assert "secret" not in text and "index.example.test" not in text and "never" not in text


def test_requirements_remote_include_is_noted_and_missing_file_is_an_error(tmp_path):
    requirements = _write(tmp_path / "requirements.txt", "-r https://example.test/r.txt\na==1\n")
    result = pypi.read_requirements(requirements)
    assert "was not read" in result.notes[0]
    with pytest.raises(ReaderError, match="Cannot read"):
        pypi.read_requirements(tmp_path / "absent.txt")


def test_unpinned_requirements_fall_back_to_the_environment_or_explain(tmp_path, monkeypatch):
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    _write(tmp_path / "requirements.txt", "requests>=2\n")
    found = inputs.collect([tmp_path], [], _options("pypi"))
    assert "pins no versions" in found["pypi"].errors[0]

    _write(
        _site_packages(tmp_path / ".venv") / "requests-2.32.3.dist-info" / "METADATA",
        _meta("requests", "2.32.3"),
    )
    _write(tmp_path / ".venv" / "pyvenv.cfg", "home = /usr/bin\n")
    found = inputs.collect([tmp_path], [], _options("pypi"))
    assert found["pypi"].errors == []
    assert _coordinates(found["pypi"].results[0].packages) == {("requests", "2.32.3")}


def test_partly_pinned_requirements_are_used_with_the_rest_listed(tmp_path):
    _write(tmp_path / "requirements.txt", "a==1.0\nb>=2\n")
    found = inputs.collect([tmp_path], [], _options("pypi"))
    result = found["pypi"].results[0]
    assert _coordinates(result.packages) == {("a", "1.0")}
    assert [item.name for item in result.not_pinned] == ["b"]


def test_lockfile_reader_dispatches_by_name(tmp_path):
    for name, kind in (
        ("package-lock.json", "npm"),
        ("npm-shrinkwrap.json", "npm"),
        (".package-lock.json", "npm"),
        ("pnpm-lock.yaml", "npm"),
        ("yarn.lock", "npm"),
        ("uv.lock", "pypi"),
        ("poetry.lock", "pypi"),
        ("pylock.toml", "pypi"),
        ("pylock.dev.toml", "pypi"),
        ("requirements-dev.txt", "pypi"),
    ):
        assert inputs.lockfile_reader(tmp_path / name)[0] == kind
    pnpm_hidden = tmp_path / ".pnpm" / "lock.yaml"
    assert inputs.lockfile_reader(pnpm_hidden)[0] == "npm"
    assert inputs.lockfile_reader(tmp_path / "constraints.in")[0] == "pypi"
    for unknown in ("package.json", ".npmrc", "Pipfile.lock", ".env"):
        with pytest.raises(ReaderError, match="Cannot tell what"):
            inputs.lockfile_reader(tmp_path / unknown)


def test_unreadable_requirement_lines_are_never_echoed(tmp_path):
    requirements = _write(
        tmp_path / "requirements.txt",
        "a==1.0\n:_authToken=ghp_secret\nb==\\\n  2.0 !!\n",
    )
    result = pypi.read_requirements(requirements)
    names = [item.name for item in result.not_pinned]
    assert names == ["requirements.txt line 2", "requirements.txt line 3"]
    assert "ghp_secret" not in repr(result)


def test_python_flag_ignored_for_a_lockfile_is_noted(tmp_path):
    _write(tmp_path / "requirements.txt", "a==1.0\n")
    found = inputs.collect([tmp_path], [], _options("pypi", python=str(tmp_path / "venv")))
    assert "--python" in found["pypi"].results[0].notes[0]


def test_unpinned_requirements_in_a_subfolder_are_listed(tmp_path, monkeypatch):
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    _write(tmp_path / "docs" / "requirements.txt", "sphinx>=7\n")
    found = inputs.collect([tmp_path], [], _options("pypi", recursive=True))
    [result] = found["pypi"].results
    assert [(item.name, item.detail) for item in result.not_pinned] == [("sphinx", ">=7")]


def test_env_does_not_read_an_active_environment_for_a_folder_that_is_not_python(
    tmp_path, monkeypatch
):
    active = tmp_path / "active"
    _write(active / "pyvenv.cfg", "")
    _write(_site_packages(active) / "c-3.0.dist-info" / "METADATA", _meta("c", "3.0"))
    monkeypatch.setenv("VIRTUAL_ENV", str(active))
    web = tmp_path / "web"
    _write(web / "package.json", {"name": "web"})
    found = inputs.collect([web], [], _options("npm", "pypi", env=True))
    assert not found["pypi"].found


def test_several_python_lockfiles_use_the_first_with_a_note(tmp_path):
    _write(tmp_path / "uv.lock", "version = 1\n")
    _write(tmp_path / "poetry.lock", "")
    found = inputs.collect([tmp_path], [], _options("pypi"))
    assert found["pypi"].results[0].source.endswith("uv.lock")
    assert "poetry.lock" in found["pypi"].results[0].notes[0]


# ── installed environments ──


def _meta(name: str, version: str) -> str:
    return f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n\nLong description.\n"


def _site_packages(root: Path, *, windows: bool = False) -> Path:
    return (
        root / "Lib" / "site-packages" if windows else root / "lib" / "python3.13" / "site-packages"
    )


@pytest.mark.parametrize("windows", [False, True])
def test_environment_reads_dist_info_egg_info_and_direct_urls(tmp_path, windows):
    root = tmp_path / "venv-root"
    _write(root / "pyvenv.cfg", "home = /usr/bin\n")
    site = _site_packages(root, windows=windows)
    # A uv-made environment has no pip.
    _write(site / "requests-2.32.3.dist-info" / "METADATA", _meta("requests", "2.32.3"))
    _write(site / "requests-2.32.3.dist-info" / "REQUESTED", "")
    _write(site / "requests-2.31.0.dist-info" / "METADATA", _meta("requests", "2.31.0"))
    _write(site / "legacy-1.0.egg-info" / "PKG-INFO", _meta("Legacy", "1.0"))
    _write(site / "flat-2.0-py3.13.egg-info", _meta("flat", "2.0"))
    _write(site / "gitpkg-0.1.dist-info" / "METADATA", _meta("gitpkg", "0.1"))
    _write(
        site / "gitpkg-0.1.dist-info" / "direct_url.json",
        {"url": "https://example.test/x.git", "vcs_info": {"vcs": "git", "commit_id": "abc"}},
    )
    _write(site / "mine-0.1.dist-info" / "METADATA", _meta("mine", "0.1"))
    _write(
        site / "mine-0.1.dist-info" / "direct_url.json",
        {"url": "file:///src/mine", "dir_info": {"editable": True}},
    )
    _write(site / "wheel-1.0.dist-info" / "METADATA", _meta("wheelpkg", "1.0"))
    _write(
        site / "wheel-1.0.dist-info" / "direct_url.json",
        {"url": "https://example.test/wheelpkg.whl", "archive_info": {}},
    )
    _write(site / "old.egg-link", "/src/old\n")
    _write(site / "requests" / "__init__.py", "")

    environment = pypi.environment_from_python(str(root))
    result = pypi.read_environment(environment)

    assert _coordinates(result.packages) == {
        ("requests", "2.32.3"),
        ("requests", "2.31.0"),
        ("Legacy", "1.0"),
        ("flat", "2.0"),
    }
    assert {(item.name, item.direct) for item in result.packages if item.name == "requests"} == {
        ("requests", True),
        ("requests", False),
    }
    assert {(item.name, item.detail) for item in result.not_from_registry} == {
        ("gitpkg", "Git"),
        ("mine", "editable install"),
        ("wheelpkg", "URL or local archive"),
        ("old", "editable install"),
    }


@pytest.mark.parametrize(
    ("interpreter", "windows"), [("bin/python", False), ("Scripts/python.exe", True)]
)
def test_python_option_inside_a_venv_reads_metadata_without_running_it(
    tmp_path, monkeypatch, interpreter, windows
):
    root = tmp_path / "env"
    _write(root / "pyvenv.cfg", "home = /usr/bin\n")
    _write(root / interpreter, "#!/bin/false\n")
    _write(
        _site_packages(root, windows=windows) / "a-1.0.dist-info" / "METADATA", _meta("a", "1.0")
    )
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("ran the interpreter"))
    environment = pypi.environment_from_python(str(root / interpreter))
    assert _coordinates(pypi.read_environment(environment).packages) == {("a", "1.0")}


def test_python_option_outside_a_venv_runs_it_once_isolated(tmp_path, monkeypatch):
    site = tmp_path / "system-site"
    _write(site / "b-2.0.dist-info" / "METADATA", _meta("b", "2.0"))
    interpreter = _write(tmp_path / "bin" / "python3", "")
    calls = []

    def fake_run(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps([str(site)]) + "\n")

    monkeypatch.setattr(subprocess, "run", fake_run)
    environment = pypi.environment_from_python(str(interpreter))
    assert calls[0][1:3] == ["-I", "-S"] and len(calls) == 1
    assert _coordinates(pypi.read_environment(environment).packages) == {("b", "2.0")}

    monkeypatch.setattr(
        subprocess, "run", lambda argv, **kwargs: subprocess.CompletedProcess(argv, 1, stdout="")
    )
    with pytest.raises(ReaderError, match="did not report"):
        pypi.environment_from_python(str(interpreter))


def test_python_option_errors(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path / "nowhere"))
    with pytest.raises(ReaderError, match="not found on PATH"):
        pypi.environment_from_python("python-does-not-exist")
    with pytest.raises(ReaderError, match="not a file or folder"):
        pypi.environment_from_python(str(tmp_path / "missing" / "python"))
    (tmp_path / "empty").mkdir()
    with pytest.raises(ReaderError, match="no site-packages"):
        pypi.environment_from_python(str(tmp_path / "empty"))


def test_virtual_env_is_used_for_python_projects_but_never_a_system_python(tmp_path, monkeypatch):
    active = tmp_path / "active"
    _write(active / "pyvenv.cfg", "")
    _write(_site_packages(active) / "c-3.0.dist-info" / "METADATA", _meta("c", "3.0"))
    monkeypatch.setenv("VIRTUAL_ENV", str(active))
    project = tmp_path / "project"
    _write(project / "pyproject.toml", "[project]\nname = 'p'\n")
    found = inputs.collect([project], [], _options("pypi"))
    assert "VIRTUAL_ENV" in found["pypi"].results[0].source

    # A folder that is not a Python project does not pick up the active environment.
    other = tmp_path / "other"
    other.mkdir()
    assert not inputs.collect([other], [], _options("npm", "pypi"))["pypi"].found

    monkeypatch.delenv("VIRTUAL_ENV")
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("ran a system Python"))
    found = inputs.collect([project], [], _options("pypi"))
    assert "no Python lockfile and no installed environment" in found["pypi"].errors[0]
    env_found = inputs.collect([project], [], _options("pypi", env=True))
    assert "--env: no Python environment" in env_found["pypi"].errors[0]


# ── recursion and hints ──


def test_recursive_skips_dependency_and_environment_folders(tmp_path, monkeypatch):
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    lock = {"lockfileVersion": 3, "packages": {"node_modules/a": {"version": "1.0.0"}}}
    _write(tmp_path / "web" / "package-lock.json", lock)
    _write(tmp_path / "node_modules" / "x" / "package-lock.json", lock)
    _write(tmp_path / ".git" / "package-lock.json", lock)
    _write(tmp_path / "venv" / "uv.lock", "version = 1\n")
    _write(tmp_path / "myenv" / "pyvenv.cfg", "")
    _write(tmp_path / "myenv" / "uv.lock", "version = 1\n")
    _write(tmp_path / "api" / "requirements.txt", "a==1.0\n")
    _write(tmp_path / "member" / "package.json", {"name": "member"})

    found = inputs.collect([tmp_path], [], _options(recursive=True))

    assert [Path(item.source).parent.name for item in found["npm"].results] == ["web"]
    assert [Path(item.source).parent.name for item in found["pypi"].results] == ["api"]
    assert found["npm"].errors == [] and found["pypi"].errors == []
    assert {path.parent.name for path in inputs.lockfiles_below(tmp_path)} == {"web", "api"}


def test_a_path_that_is_a_file_is_read_as_a_lockfile(tmp_path):
    requirements = _write(tmp_path / "reqs.txt", "a==1.0\n")
    found = inputs.collect([requirements], [], _options("pypi"))
    assert _coordinates(found["pypi"].results[0].packages) == {("a", "1.0")}
    missing = inputs.collect([tmp_path / "nope"], [], _options("pypi"))
    assert "is not a folder or file" in missing["pypi"].errors[0]


# ── SBOM ──


def test_cyclonedx_reads_npm_and_pypi_and_counts_other_types(tmp_path):
    document = {
        "bomFormat": "CycloneDX",
        "specVersion": "1.6",
        "metadata": {"component": {"bom-ref": "root", "name": "app"}},
        "components": [
            {"bom-ref": "a", "purl": "pkg:npm/%40scope/Mixed@1.0.0"},
            {
                "bom-ref": "b",
                "purl": "pkg:npm/lodash@4.17.20?vcs_url=git%2Bhttps://x",
                "components": [{"purl": "pkg:npm/nested@2.0.0"}],
            },
            {
                "bom-ref": "c",
                "purl": "pkg:pypi/django@5.1.2",
                "properties": [{"name": "cdx:npm:package:development", "value": "true"}],
            },
            {"bom-ref": "d", "purl": "pkg:pypi/requests", "scope": "optional"},
            {"purl": "pkg:maven/org.example/lib@1.0"},
            {"purl": "pkg:maven/org.example/lib2@1.0"},
            {"purl": "pkg:golang/example.test/mod@v1.0.0"},
            {"name": "no purl"},
        ],
        "dependencies": [{"ref": "root", "dependsOn": ["a", "c"]}],
    }
    contents = sbom.read_cyclonedx(_write(tmp_path / "bom.json", document))
    npm_result = contents.results["npm"]
    assert {(item.name, item.version, item.direct) for item in npm_result.packages} == {
        ("@scope/Mixed", "1.0.0", True),
        ("nested", "2.0.0", False),
    }
    assert [item.name for item in npm_result.not_from_registry] == ["lodash"]
    pypi_result = contents.results["pypi"]
    assert [(item.name, item.dev) for item in pypi_result.packages] == [("django", True)]
    assert [item.name for item in pypi_result.not_pinned] == ["requests"]
    assert contents.not_audited == {"maven": 2, "golang": 1, "no package URL": 1}


def test_cyclonedx_rejects_other_documents(tmp_path):
    with pytest.raises(ReaderError, match="not a CycloneDX"):
        sbom.read_cyclonedx(_write(tmp_path / "spdx.json", {"spdxVersion": "SPDX-2.3"}))
    assert sbom.parse_purl("not-a-purl") is None
    assert sbom.parse_purl("pkg:npm") is None
    unencoded = sbom.parse_purl("pkg:npm/@scope/name")
    assert unencoded is not None and (unencoded.namespace, unencoded.name, unencoded.version) == (
        "@scope",
        "name",
        "",
    )


# ── shared helpers ──


def test_merge_sends_duplicates_once_with_direct_ored():
    merged = merge_packages(
        "pypi",
        [
            Package("Django", "5.1.2", direct=False, dev=True),
            Package("django", "5.1.2", direct=True, dev=False),
            Package("Zope.Interface", "6.0", dev=True),
        ],
    )
    assert [(item.name, item.version, item.direct, item.dev) for item in merged] == [
        ("django", "5.1.2", True, False),
        ("zope-interface", "6.0", False, True),
    ]
    npm_merged = merge_packages(
        "npm", [Package("JSONStream", "1.3.5"), Package("jsonstream", "1.3.5")]
    )
    assert [item.name for item in npm_merged] == ["JSONStream", "jsonstream"]


def test_classify_scopes_prefers_prod_over_optional_over_dev():
    edges = {
        "p": ["shared"],
        "o": ["shared", "oo"],
        "d": ["oo", "dd"],
        "shared": [],
        "oo": [],
        "dd": [],
    }
    flags = classify_scopes(edges, edges, prod_roots=["p"], optional_roots=["o"], dev_roots=["d"])
    assert flags["shared"] == (False, False)
    assert flags["oo"] == (False, True)
    assert flags["dd"] == (True, False)


def test_non_registry_reason_never_matches_registry_tarballs():
    assert npm.non_registry_reason("https://registry.example.test/a/-/a-1.0.0.tgz") is None
    assert npm.non_registry_reason("https://example.test/x/repo.git") == "Git"
    assert npm.non_registry_reason("exec:./build.js") == "generated by a script"
    assert npm.non_registry_reason(None) is None
