"""The project pin: recognizing it, writing it, and moving npm lockfile addresses."""

import json
import tomllib
from typing import TYPE_CHECKING

import pytest
from rvs.config import PackageRegistryEndpoints
from rvs.native import lockfiles
from rvs.native.pin import (
    address_host,
    classify_address,
    npm_pin_source,
    npm_project_root,
    npmrc_scoped_registries,
    parse_npmrc,
    ravenstash_root,
    recognize,
    uv_config_file,
    uv_default_source,
    uv_pin_source,
    uv_workspace_root,
)
from rvs.native.pin_edit import COMMENT_PREFIX, PinEditError, edit_npmrc, edit_uv_config


if TYPE_CHECKING:
    from pathlib import Path


PYPI = PackageRegistryEndpoints(
    "https://pypi.example.test",
    "https://push.pypi.example.test",
    "https://mirror.pypi.example.test",
)
NPM = PackageRegistryEndpoints(
    "https://npm.example.test", "https://push.npm.example.test", "https://mirror.npm.example.test"
)
# Development profiles may serve every family below one origin.
SHARED = PackageRegistryEndpoints(
    "http://localhost:8080/npm",
    "http://localhost:8080/push/npm",
    "http://localhost:8080/mirror/npm",
)
REPO_INDEX = "https://pypi.example.test/in/ar_abcdefgh/simple/"
REPO_REGISTRY = "https://npm.example.test/in/ar_abcdefgh/"
MIRROR_REGISTRY = "https://mirror.npm.example.test/o/npmjs/"
COMMENT = f"{COMMENT_PREFIX}repository acme/frontend: test comment."


# Recognizing a pin ----------------------------------------------------------


@pytest.mark.parametrize(
    ("address", "kind", "endpoints", "expected"),
    [
        (REPO_INDEX, "pypi", PYPI, ("repository", "in/ar_abcdefgh", "in/ar_abcdefgh")),
        # uv records an index without its final slash.
        (REPO_INDEX.rstrip("/"), "pypi", PYPI, ("repository", "in/ar_abcdefgh", "in/ar_abcdefgh")),
        (
            "https://mirror.pypi.example.test/o/pypiorg/simple/",
            "pypi",
            PYPI,
            ("official_mirror", "mirror:pypiorg", "o/pypiorg"),
        ),
        (REPO_REGISTRY, "npm", NPM, ("repository", "in/ar_abcdefgh", "in/ar_abcdefgh")),
        (
            "https://mirror.npm.example.test/o/npmjs",
            "npm",
            NPM,
            ("official_mirror", "mirror:npmjs", "o/npmjs"),
        ),
        (
            "https://mirror.npm.example.test/c/vendor/",
            "npm",
            NPM,
            ("custom_mirror", "custom-mirror:vendor", "c/vendor"),
        ),
        (
            "HTTPS://NPM.EXAMPLE.TEST:443/in/ar_abcdefgh/",
            "npm",
            NPM,
            ("repository", "in/ar_abcdefgh", "in/ar_abcdefgh"),
        ),
        (
            "http://localhost:8080/mirror/npm/o/npmjs/",
            "npm",
            SHARED,
            ("official_mirror", "mirror:npmjs", "o/npmjs"),
        ),
        (
            "http://localhost:8080/npm/in/ar_abcdefgh/",
            "npm",
            SHARED,
            ("repository", "in/ar_abcdefgh", "in/ar_abcdefgh"),
        ),
    ],
)
def test_classify_address_recognizes_the_three_target_shapes(address, kind, endpoints, expected):
    found = classify_address(address, endpoints, kind)
    assert found is not None
    assert (found.target_type, found.selector, found.native_path) == expected


@pytest.mark.parametrize(
    ("address", "kind", "endpoints"),
    [
        # Another environment, a publish address, public registries.
        ("https://pypi.other.test/in/ar_abcdefgh/simple/", "pypi", PYPI),
        ("https://push.pypi.example.test/in/ar_abcdefgh/", "pypi", PYPI),
        ("https://pypi.org/simple/", "pypi", PYPI),
        ("https://registry.npmjs.org/", "npm", NPM),
        # Wrong shapes: no `simple/`, a mirror shape on the repository host,
        # a repository shape on the mirror host, a deeper path, a query.
        ("https://pypi.example.test/in/ar_abcdefgh/", "pypi", PYPI),
        ("https://npm.example.test/o/npmjs/", "npm", NPM),
        ("https://mirror.npm.example.test/in/ar_abcdefgh/", "npm", NPM),
        ("https://npm.example.test/in/ar_abcdefgh/extra/", "npm", NPM),
        ("https://npm.example.test/in/ar_abcdefgh/?x=1", "npm", NPM),
        ("https://npm.example.test/in/not-a-ref/", "npm", NPM),
        ("http://npm.example.test/in/ar_abcdefgh/", "npm", NPM),
        ("${REGISTRY}", "npm", NPM),
    ],
)
def test_classify_address_rejects_anything_else(address, kind, endpoints):
    assert classify_address(address, endpoints, kind) is None


def test_ravenstash_root_finds_the_target_of_a_package_address():
    url = "https://npm.example.test/in/ar_abcdefgh/@acme/ui/-/ui-1.0.0.tgz?x=1"
    assert ravenstash_root(url, NPM) == "https://npm.example.test/in/ar_abcdefgh"
    assert ravenstash_root("https://mirror.npm.example.test/o/npmjs/a/-/a-1.tgz", NPM) == (
        "https://mirror.npm.example.test/o/npmjs"
    )
    assert ravenstash_root("https://registry.npmjs.org/a/-/a-1.tgz", NPM) is None


def test_uv_reads_the_nearest_uv_toml_or_pyproject_with_a_tool_uv_table(tmp_path):
    (tmp_path / "pyproject.toml").write_text('[tool.uv]\nindex-url = "https://a.test/simple"\n')
    member = tmp_path / "packages" / "lib"
    member.mkdir(parents=True)
    # A pyproject.toml without [tool.uv] does not stop the search.
    (member / "pyproject.toml").write_text('[project]\nname = "lib"\n')
    assert uv_config_file(member) == tmp_path / "pyproject.toml"
    source = uv_pin_source(member)
    assert source is not None
    assert source.address == "https://a.test/simple"
    # A uv.toml wins over the pyproject.toml beside it.
    (tmp_path / "uv.toml").write_text(
        '[[index]]\nname = "main"\nurl = "https://b.test/simple"\ndefault = true\n'
    )
    assert uv_config_file(member) == tmp_path / "uv.toml"
    source = uv_pin_source(member)
    assert source is not None
    assert source.address == "https://b.test/simple"


def test_a_workspace_member_reads_the_workspace_root_settings(tmp_path):
    (tmp_path / "pyproject.toml").write_text(
        '[tool.uv.workspace]\nmembers = ["packages/*"]\n\n'
        '[[tool.uv.index]]\nname = "ravenstash"\nurl = "https://a.test/simple"\ndefault = true\n'
    )
    member = tmp_path / "packages" / "lib"
    member.mkdir(parents=True)
    # uv ignores a member's own settings, its [tool.uv] table included.
    (member / "pyproject.toml").write_text(
        '[project]\nname = "lib"\n\n[tool.uv.sources]\nshared = { workspace = true }\n'
    )
    assert uv_workspace_root(member / "src") == tmp_path
    assert uv_config_file(member) == tmp_path / "pyproject.toml"
    # A project the workspace excludes, or does not list, keeps its own settings.
    (tmp_path / "pyproject.toml").write_text(
        '[tool.uv.workspace]\nmembers = ["packages/*"]\nexclude = ["packages/lib"]\n'
    )
    assert uv_workspace_root(member) is None
    assert uv_config_file(member) == member / "pyproject.toml"


def test_uv_default_source_ignores_non_default_indexes(tmp_path):
    path = tmp_path / "pyproject.toml"
    path.write_text(
        '[[tool.uv.index]]\nname = "torch"\nurl = "https://torch.test/simple"\nexplicit = true\n'
    )
    assert uv_default_source(path) is None


def test_npm_reads_the_workspace_root_npmrc(tmp_path):
    (tmp_path / "package.json").write_text(json.dumps({"workspaces": ["packages/*"]}))
    (tmp_path / ".npmrc").write_text(
        f"; comment\nregistry = {REPO_REGISTRY}\n@acme:registry=https://npm.example.test/in/ar_bcdefghi/\n"
    )
    member = tmp_path / "packages" / "app"
    member.mkdir(parents=True)
    (member / "package.json").write_text("{}")
    assert npm_project_root(member) == tmp_path
    source = npm_pin_source(member)
    assert source is not None
    assert source.address == REPO_REGISTRY
    pin = recognize(source, NPM, "npm")
    assert pin is not None
    assert pin.target.selector == "in/ar_abcdefgh"
    assert npmrc_scoped_registries(tmp_path / ".npmrc") == {
        "@acme": "https://npm.example.test/in/ar_bcdefghi/"
    }


def test_a_project_without_a_registry_has_no_pin(tmp_path):
    (tmp_path / "package.json").write_text("{}")
    assert npm_pin_source(tmp_path) is None


# Writing a pin --------------------------------------------------------------


PYPROJECT = """\
# The project's own comment.
[project]
name = "demo"  # trailing comment
version = "1.0"

[tool.uv]
dev-dependencies = []
"""


def test_uv_pin_is_appended_and_nothing_else_changes(tmp_path):
    path = tmp_path / "pyproject.toml"
    edit = edit_uv_config(
        path,
        PYPROJECT,
        ours=None,
        url=REPO_INDEX,
        publish_url="https://push.pypi.example.test/in/ar_abcdefgh/",
        comment=COMMENT,
        replace_foreign=False,
    )
    assert edit.text.startswith(PYPROJECT)
    assert edit.text.endswith(
        f'\n\n{COMMENT}\n[[tool.uv.index]]\nname = "ravenstash"\nurl = "{REPO_INDEX}"\n'
        'default = true\nauthenticate = "always"\n'
        'publish-url = "https://push.pypi.example.test/in/ar_abcdefgh/"\n'
    )
    assert edit.changes == [f"add the default index {REPO_INDEX}"]


def test_uv_toml_gets_a_top_level_index(tmp_path):
    path = tmp_path / "uv.toml"
    edit = edit_uv_config(
        path,
        "",
        ours=None,
        url=REPO_INDEX,
        publish_url=None,
        comment=COMMENT,
        replace_foreign=False,
    )
    data = tomllib.loads(edit.text)
    assert data["index"] == [
        {"name": "ravenstash", "url": REPO_INDEX, "default": True, "authenticate": "always"}
    ]


def test_moving_an_existing_pin_keeps_its_name_and_other_keys(tmp_path):
    path = tmp_path / "pyproject.toml"
    text = (
        PYPROJECT
        + '\n[[tool.uv.index]]\nname = "torch"\nurl = "https://torch.test/simple"\nexplicit = true\n'
        + f'\n{COMMENT}\n[[tool.uv.index]]\nname = "company"\nurl = "{REPO_INDEX}"\ndefault = true\n'
        + 'cache-control = { api = "max-age=60" }\npublish-url = "https://push.pypi.example.test/in/ar_abcdefgh/"\n'
        + '\n# Trailing comment.\n[tool.uv.sources]\ndemo = { index = "company" }\n'
    )
    mirror = "https://mirror.pypi.example.test/o/pypiorg/simple/"
    edit = edit_uv_config(
        path,
        text,
        ours=1,
        url=mirror,
        publish_url=None,
        comment=f"{COMMENT_PREFIX}mirror of pypiorg: test.",
        replace_foreign=False,
    )
    data = tomllib.loads(edit.text)
    assert data["tool"]["uv"]["index"][1] == {
        "name": "company",
        "url": mirror,
        "default": True,
        "cache-control": {"api": "max-age=60"},
    }
    assert data["tool"]["uv"]["index"][0]["name"] == "torch"
    assert COMMENT not in edit.text
    assert f"{COMMENT_PREFIX}mirror of pypiorg: test." in edit.text
    assert "# Trailing comment.\n[tool.uv.sources]" in edit.text


def test_another_default_index_needs_replace(tmp_path):
    path = tmp_path / "pyproject.toml"
    text = (
        PYPROJECT
        + '\n[[tool.uv.index]]\nname = "corp"\nurl = "https://corp.test/simple"\ndefault = true\n'
    )
    with pytest.raises(PinEditError, match="--replace"):
        edit_uv_config(
            path,
            text,
            ours=None,
            url=REPO_INDEX,
            publish_url=None,
            comment=COMMENT,
            replace_foreign=False,
        )
    edit = edit_uv_config(
        path,
        text,
        ours=None,
        url=REPO_INDEX,
        publish_url=None,
        comment=COMMENT,
        replace_foreign=True,
    )
    indexes = tomllib.loads(edit.text)["tool"]["uv"]["index"]
    assert [index["url"] for index in indexes] == [REPO_INDEX]
    # Another registry's path may hold a token: only its host is shown.
    assert edit.changes[0] == "remove the default index on corp.test"


def test_a_default_index_that_sources_use_is_not_removed(tmp_path):
    path = tmp_path / "pyproject.toml"
    text = (
        PYPROJECT
        + '\n[[tool.uv.index]]\nname = "corp"\nurl = "https://corp.test/simple"\ndefault = true\n'
        + '\n[tool.uv.sources]\nlib = { index = "corp" }\n'
    )
    with pytest.raises(PinEditError, match="sources"):
        edit_uv_config(
            path,
            text,
            ours=None,
            url=REPO_INDEX,
            publish_url=None,
            comment=COMMENT,
            replace_foreign=True,
        )


def test_the_legacy_index_url_is_replaced_only_with_replace(tmp_path):
    path = tmp_path / "pyproject.toml"
    text = PYPROJECT.replace(
        "dev-dependencies", 'index-url = "https://corp.test/simple"\ndev-dependencies'
    )
    with pytest.raises(PinEditError):
        edit_uv_config(
            path,
            text,
            ours=None,
            url=REPO_INDEX,
            publish_url=None,
            comment=COMMENT,
            replace_foreign=False,
        )
    edit = edit_uv_config(
        path,
        text,
        ours=None,
        url=REPO_INDEX,
        publish_url=None,
        comment=COMMENT,
        replace_foreign=True,
    )
    settings = tomllib.loads(edit.text)["tool"]["uv"]
    assert "index-url" not in settings
    assert settings["dev-dependencies"] == []


def test_inline_index_arrays_are_left_to_the_person(tmp_path):
    path = tmp_path / "pyproject.toml"
    text = PYPROJECT.replace(
        "dev-dependencies = []", 'index = [{ name = "a", url = "https://a.test/simple" }]'
    )
    with pytest.raises(PinEditError, match="inline"):
        edit_uv_config(
            path,
            text,
            ours=None,
            url=REPO_INDEX,
            publish_url=None,
            comment=COMMENT,
            replace_foreign=False,
        )


def test_an_unrelated_index_named_ravenstash_is_not_overwritten(tmp_path):
    path = tmp_path / "pyproject.toml"
    text = PYPROJECT + '\n[[tool.uv.index]]\nname = "ravenstash"\nurl = "https://old.test/simple"\n'
    with pytest.raises(PinEditError, match="already has an index named"):
        edit_uv_config(
            path,
            text,
            ours=None,
            url=REPO_INDEX,
            publish_url=None,
            comment=COMMENT,
            replace_foreign=False,
        )


def test_replace_removes_a_default_index_that_carries_the_pin_name(tmp_path):
    # A pin from another environment, or a pasted `native config` snippet.
    path = tmp_path / "pyproject.toml"
    text = (
        PYPROJECT
        + '\n[[tool.uv.index]]\nname = "ravenstash"\nurl = "https://pypi.other.test/in/ar_x/simple/"'
        + "\ndefault = true\n"
    )
    edit = edit_uv_config(
        path,
        text,
        ours=None,
        url=REPO_INDEX,
        publish_url=None,
        comment=COMMENT,
        replace_foreign=True,
    )
    indexes = tomllib.loads(edit.text)["tool"]["uv"]["index"]
    assert [(index["name"], index["url"]) for index in indexes] == [("ravenstash", REPO_INDEX)]


def test_messages_name_another_registry_by_its_host_only(tmp_path):
    secret = "https://user:s3cret@corp.test/token-abc/simple?key=k"
    path = tmp_path / "pyproject.toml"
    text = PYPROJECT + f'\n[[tool.uv.index]]\nname = "corp"\nurl = "{secret}"\ndefault = true\n'
    with pytest.raises(PinEditError) as raised:
        edit_uv_config(
            path,
            text,
            ours=None,
            url=REPO_INDEX,
            publish_url=None,
            comment=COMMENT,
            replace_foreign=False,
        )
    assert "corp.test" in str(raised.value)
    assert "s3cret" not in str(raised.value) and "token-abc" not in str(raised.value)
    edit = edit_uv_config(
        path,
        text,
        ours=None,
        url=REPO_INDEX,
        publish_url=None,
        comment=COMMENT,
        replace_foreign=True,
    )
    assert edit.changes[0] == "remove the default index on corp.test"
    with pytest.raises(PinEditError) as raised:
        edit_npmrc(
            tmp_path / ".npmrc",
            f"registry={secret}\n",
            url=REPO_REGISTRY,
            comment=COMMENT,
            ours=False,
            replace_foreign=False,
        )
    assert "s3cret" not in str(raised.value) and "corp.test" in str(raised.value)
    assert address_host("${NPM_REGISTRY}") == "${NPM_REGISTRY}"
    assert address_host("http://localhost:8788/native/npm/") == "localhost:8788"


def test_npmrc_sections_are_not_npm_settings(tmp_path):
    path = tmp_path / ".npmrc"
    text = "fund=false\n\n[tool]\nregistry=https://other.test/\n"
    assert parse_npmrc(text) == [("fund", "false")]
    edit = edit_npmrc(
        path, text, url=REPO_REGISTRY, comment=COMMENT, ours=False, replace_foreign=False
    )
    assert edit.text == (
        f"fund=false\n\n{COMMENT}\nregistry={REPO_REGISTRY}\n\n[tool]\nregistry=https://other.test/\n"
    )


def test_npmrc_pin_is_added_with_its_comment(tmp_path):
    path = tmp_path / ".npmrc"
    text = "save-exact=true\n@acme:registry=https://npm.example.test/in/ar_bcdefghi/"
    edit = edit_npmrc(
        path, text, url=REPO_REGISTRY, comment=COMMENT, ours=False, replace_foreign=False
    )
    assert edit.text == (
        "save-exact=true\n@acme:registry=https://npm.example.test/in/ar_bcdefghi/\n\n"
        f"{COMMENT}\nregistry={REPO_REGISTRY}\n"
    )


def test_npmrc_foreign_registry_needs_replace_and_keeps_crlf(tmp_path):
    path = tmp_path / ".npmrc"
    text = "registry=https://corp.test/npm/\r\nsave-exact=true\r\n"
    with pytest.raises(PinEditError, match="--replace"):
        edit_npmrc(
            path, text, url=REPO_REGISTRY, comment=COMMENT, ours=False, replace_foreign=False
        )
    edit = edit_npmrc(
        path, text, url=REPO_REGISTRY, comment=COMMENT, ours=False, replace_foreign=True
    )
    assert edit.text == f"{COMMENT}\r\nregistry={REPO_REGISTRY}\r\nsave-exact=true\r\n"


def test_npmrc_pin_rewritten_in_place_and_unchanged_when_equal(tmp_path):
    path = tmp_path / ".npmrc"
    text = f"{COMMENT}\nregistry={REPO_REGISTRY}\nfund=false\n"
    same = edit_npmrc(
        path, text, url=REPO_REGISTRY, comment=COMMENT, ours=True, replace_foreign=False
    )
    assert not same.changed
    assert same.text == text
    mirror = "https://mirror.npm.example.test/o/npmjs/"
    moved = edit_npmrc(
        path, text, url=mirror, comment="# Ravenstash mirror.", ours=True, replace_foreign=False
    )
    assert moved.text == f"# Ravenstash mirror.\nregistry={mirror}\nfund=false\n"


# npm lockfiles ----------------------------------------------------------------


def _lock(
    tmp_path: Path,
    packages: dict,
    *,
    version: int = 3,
    indent: str = "  ",
    newline: str = "\n",
) -> lockfiles.NpmLock:
    path = tmp_path / "package-lock.json"
    data = {"name": "demo", "lockfileVersion": version, "requires": True, "packages": packages}
    path.write_text(json.dumps(data, indent=indent) + "\n", encoding="utf-8", newline=newline)
    return lockfiles.read_npm_lock(path)


def test_npm_rewrite_moves_registry_addresses_and_leaves_the_rest(tmp_path):
    packages = {
        "": {"name": "demo"},
        "node_modules/a": {
            "version": "1.0.0",
            "resolved": "https://registry.npmjs.org/a/-/a-1.0.0.tgz",
            "integrity": "sha512-a",
        },
        "node_modules/@acme/ui": {
            "version": "2.0.0",
            "resolved": "https://mirror.npm.example.test/o/npmjs/@acme/ui/-/ui-2.0.0.tgz",
        },
        # An alias keeps its real name, which the address carries.
        "node_modules/b-alias": {
            "name": "b",
            "version": "1.0.0",
            "resolved": "https://npm.example.test/in/ar_bcdefghi/b/-/b-1.0.0.tgz?package_name=b",
        },
        "node_modules/c": {"version": "1.0.0", "resolved": f"{REPO_REGISTRY}c/-/c-1.0.0.tgz"},
        "node_modules/g": {
            "version": "1.0.0",
            "resolved": "git+ssh://git@github.com/acme/g.git#abc",
        },
        "node_modules/h": {"version": "1.0.0", "resolved": "https://other.test/h/-/h-1.0.0.tgz"},
        "node_modules/l": {"resolved": "../local", "link": True},
    }
    lock = _lock(tmp_path, packages)
    plan = lockfiles.plan_npm_rewrite(lock, REPO_REGISTRY, NPM, apply=False)
    assert (plan.moved, plan.already) == (3, 1)
    assert plan.others == {"github.com": 1, "other.test": 1}
    assert lock.data["packages"]["node_modules/a"]["resolved"].startswith(
        "https://registry.npmjs.org"
    )
    lockfiles.plan_npm_rewrite(lock, REPO_REGISTRY, NPM, apply=True)
    moved = lock.data["packages"]
    assert moved["node_modules/a"]["resolved"] == f"{REPO_REGISTRY}a/-/a-1.0.0.tgz"
    assert moved["node_modules/a"]["integrity"] == "sha512-a"
    assert moved["node_modules/@acme/ui"]["resolved"] == f"{REPO_REGISTRY}@acme/ui/-/ui-2.0.0.tgz"
    assert (
        moved["node_modules/b-alias"]["resolved"]
        == f"{REPO_REGISTRY}b/-/b-1.0.0.tgz?package_name=b"
    )
    assert moved["node_modules/g"]["resolved"].startswith("git+ssh")
    assert moved["node_modules/h"]["resolved"].startswith("https://other.test")


def test_npm_lockfile_version_2_moves_both_trees_and_counts_each_package_once(tmp_path):
    lock = _lock(
        tmp_path,
        {
            "node_modules/a": {"resolved": "https://registry.npmjs.org/a/-/a-1.0.0.tgz"},
            "node_modules/a/node_modules/b": {
                "resolved": "https://registry.npmjs.org/b/-/b-1.0.0.tgz"
            },
        },
        version=2,
    )
    lock.data["dependencies"] = {
        "a": {
            "resolved": "https://registry.npmjs.org/a/-/a-1.0.0.tgz",
            "dependencies": {"b": {"resolved": "https://registry.npmjs.org/b/-/b-1.0.0.tgz"}},
        }
    }
    plan = lockfiles.plan_npm_rewrite(lock, REPO_REGISTRY, NPM, apply=True)
    assert plan.moved == 2
    assert lock.data["dependencies"]["a"]["dependencies"]["b"]["resolved"] == (
        f"{REPO_REGISTRY}b/-/b-1.0.0.tgz"
    )
    assert lockfiles.npm_repository_hints(lock, NPM) == {REPO_REGISTRY.rstrip("/"): 2}


def test_npm_packages_of_a_scope_with_its_own_registry_keep_their_addresses(tmp_path):
    acme = "https://npm.example.test/in/ar_acmeacme/"
    lock = _lock(
        tmp_path,
        {
            "node_modules/@acme/ui": {"resolved": f"{acme}@acme/ui/-/ui-1.0.0.tgz"},
            "node_modules/alias": {
                "name": "@acme/core",
                "resolved": f"{acme}@acme/core/-/core-1.0.0.tgz",
            },
            "node_modules/@other/x": {"resolved": f"{acme}@other/x/-/x-1.0.0.tgz"},
        },
    )
    plan = lockfiles.plan_npm_rewrite(
        lock, MIRROR_REGISTRY, NPM, apply=True, scopes=frozenset({"@acme"})
    )
    assert (plan.moved, plan.scoped) == (1, 2)
    packages = lock.data["packages"]
    assert packages["node_modules/@acme/ui"]["resolved"].startswith(acme)
    assert packages["node_modules/alias"]["resolved"].startswith(acme)
    assert packages["node_modules/@other/x"]["resolved"].startswith(MIRROR_REGISTRY)


def test_npm_lockfile_version_1_is_refused(tmp_path):
    path = tmp_path / "package-lock.json"
    path.write_text(json.dumps({"lockfileVersion": 1, "dependencies": {}}))
    with pytest.raises(lockfiles.LockfileError, match="package-lock-only"):
        lockfiles.read_npm_lock(path)


def test_npm_lockfile_keeps_indentation_and_line_endings(tmp_path):
    lock = _lock(
        tmp_path,
        {"node_modules/é": {"resolved": "https://registry.npmjs.org/x/-/x-1.tgz"}},
        indent="\t",
        newline="\r\n",
    )
    text = lockfiles.dump_npm_lock(lock)
    assert text.startswith('{\r\n\t"name"')
    assert text.endswith("}\r\n")
    assert "node_modules/é" in text


def test_npm_repository_hints_count_ravenstash_repositories(tmp_path):
    lock = _lock(
        tmp_path,
        {
            "node_modules/a": {"resolved": f"{REPO_REGISTRY}a/-/a-1.tgz"},
            "node_modules/b": {"resolved": f"{REPO_REGISTRY}b/-/b-1.tgz"},
            "node_modules/c": {"resolved": "https://mirror.npm.example.test/o/npmjs/c/-/c-1.tgz"},
        },
    )
    assert lockfiles.npm_repository_hints(lock, NPM) == {REPO_REGISTRY.rstrip("/"): 2}


def test_uv_version_changes_are_described(tmp_path):
    before = {"a": ("1.0",), "b": ("2.0",)}
    after = {"a": ("1.1",), "c": ("3.0",)}
    assert lockfiles.version_changes(before, after) == [
        "a: 1.0 -> 1.1",
        "b: 2.0 -> none",
        "c: none -> 3.0",
    ]
    path = tmp_path / "uv.lock"
    path.write_text(
        'version = 1\n[[package]]\nname = "a"\nversion = "1.0"\n'
        f'source = {{ registry = "{REPO_INDEX.rstrip("/")}" }}\n'
    )
    packages = lockfiles.read_uv_lock(path)
    assert lockfiles.uv_versions(packages) == {"a": ("1.0",)}
    assert lockfiles.uv_registry_sources(packages) == {REPO_INDEX.rstrip("/"): 1}
