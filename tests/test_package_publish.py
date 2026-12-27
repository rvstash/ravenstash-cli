"""`rvs art package publish`: the part that every format shares."""

import hashlib
import json
import zipfile
from typing import TYPE_CHECKING, Any

import httpx2
import pytest
from rvs import output
from rvs.artifacts.package_publish import command, upload
from rvs.artifacts.package_publish.composer import ComposerPublisher
from rvs.artifacts.package_publish.go import GoPublisher
from rvs.artifacts.package_publish.model import PackageError, PackagePublisher, PreparedPackage
from rvs.cli import app
from test_format_selection import (
    PERSONAL,
    FakeApi,
    Response,
    isolate,
    repository,
    runner,
    serve,
    text,
)


if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path


TOKEN = "rvs_slt" + "A" * 43
DOMAIN = "rvsta.sh"


class _Publisher(PackagePublisher):
    """Packs a directory the simplest way, with the hooks of the formats."""

    kind = "go"
    manifest = "go.mod"

    def __init__(self) -> None:
        self.temp_dirs: list[Path] = []

    def recognizes_archive(self, names) -> bool:
        return GoPublisher().recognizes_archive(names)

    def prepare(self, source: Path, version: str | None, temp_dir: Path) -> PreparedPackage:
        if version is None:
            raise PackageError("Pass --version.")
        self.temp_dirs.append(temp_dir)
        archive = temp_dir / "module.zip"
        archive.write_bytes(b"archive" * 1000)
        return PreparedPackage(
            name="corp.example/Lib",
            version=version,
            archive=archive,
            upload_path=f"corp.example/!lib/@v/{version}.zip",
            file_count=3,
            notes=("The directory has uncommitted changes.",),
            published_lines=(f"corp.example/Lib {version} h1:abc=",),
        )


class _Api(FakeApi):
    def post(self, path: str, json: dict[str, Any] | None = None) -> Response:
        if path != "/v0/artifacts/repositories/ar_abcdefgh/mint-token":
            return super().post(path, json)
        self.calls.append(("POST", path, json))
        return Response(
            {
                "access_token": TOKEN,
                "native_path": "/in/ar_abcdefgh",
                "target": {"repository_ref": "ar_abcdefgh"},
            }
        )


class _Registry:
    def __init__(self, *answers: httpx2.Response | Exception) -> None:
        self.answers = list(answers)
        self.requests: list[tuple[httpx2.Request, bytes]] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append((request, request.read()))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def _answer(status: int, body: str = "", **headers: str) -> httpx2.Response:
    return httpx2.Response(
        status, text=body, headers={"Content-Type": "text/plain; charset=utf-8", **headers}
    )


@pytest.fixture
def publisher(monkeypatch) -> _Publisher:
    found = _Publisher()
    monkeypatch.setattr(command, "PUBLISHERS", (found, ComposerPublisher()))
    return found


@pytest.fixture
def publish(monkeypatch, tmp_path, publisher) -> Iterator[Callable[..., tuple[Any, _Registry]]]:
    isolate(monkeypatch, tmp_path)
    api = serve(monkeypatch, _Api([PERSONAL], repo=repository(PERSONAL, "go")))
    monkeypatch.setattr(upload, "_sleep", lambda seconds: waits.append(seconds))
    waits: list[float] = []
    module = tmp_path / "module"
    module.mkdir()
    (module / "go.mod").write_text("module corp.example/Lib\n", encoding="utf-8")

    def run(*answers: httpx2.Response | Exception, argv: tuple[str, ...] = (), **kwargs: Any):
        registry = _Registry(*answers)
        monkeypatch.setattr(
            upload,
            "_client",
            lambda: httpx2.Client(transport=httpx2.MockTransport(registry)),
        )
        registry.waits = waits
        registry.api = api
        result = runner.invoke(
            app,
            [
                *(["--json"] if kwargs.pop("as_json", False) else []),
                *("art", "package", "publish", str(module), "--version", "v1.0.0"),
                *("--target", "engineering/packages", *argv),
            ],
            **kwargs,
        )
        return result, registry

    yield run
    output.set_json(False)


def test_publish_asks_and_sends_one_checked_file(publish, publisher) -> None:
    result, registry = publish(_answer(201, "published"), input="y\n")

    assert result.exit_code == 0, result.output
    shown = text(result)
    assert "Publish to repo:engineering/packages" in shown
    assert "Go corp.example/Lib v1.0.0" in shown
    assert "7.0 kB, 3 files in the archive" in shown
    assert "uncommitted changes" in shown
    assert "Published corp.example/Lib@v1.0.0 to 'repo:engineering/packages'." in shown
    assert "corp.example/Lib v1.0.0 h1:abc=" in result.stdout
    [(request, body)] = registry.requests
    assert request.method == "PUT"
    assert str(request.url) == (
        f"https://push.go.{DOMAIN}/in/ar_abcdefgh/corp.example/!lib/@v/v1.0.0.zip"
    )
    assert request.headers["Authorization"] == f"Bearer {TOKEN}"
    assert request.headers["Content-Length"] == str(len(body)) == "7000"
    assert "Transfer-Encoding" not in request.headers
    assert request.headers["X-Checksum-Sha256"] == hashlib.sha256(body).hexdigest()
    [mint] = [body for method, _path, body in registry.api.calls if method == "POST"]
    assert (mint["formats"], mint["operations"]) == (["go"], ["publish"])
    # The packed archive goes with the command.
    assert not publisher.temp_dirs[0].exists()


def test_publish_sends_nothing_without_a_yes(publish) -> None:
    result, registry = publish(input="n\n")
    assert result.exit_code == 1
    assert registry.requests == []


def test_publish_json_says_what_happened(publish) -> None:
    result, _registry = publish(_answer(200, "already published"), argv=("--yes",), as_json=True)
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["result"] == "already_published"
    assert payload["target"] == "repo:engineering/packages"
    assert (payload["format"], payload["package"], payload["version"]) == (
        "go",
        "corp.example/Lib",
        "v1.0.0",
    )
    assert payload["size"] == 7000
    assert payload["file_count"] == 3


def test_publish_tries_again_while_the_registry_is_busy(publish) -> None:
    result, registry = publish(
        _answer(503, "busy", **{"Retry-After": "3"}),
        _answer(429, "slow down"),
        _answer(201),
        argv=("--yes",),
    )
    assert result.exit_code == 0, result.output
    assert registry.waits == [3.0, upload.DEFAULT_RETRY_WAIT_SECONDS]
    # Each attempt sends the whole file again.
    assert {len(body) for _request, body in registry.requests} == {7000}


def test_publish_reports_a_long_wait_instead_of_waiting(publish) -> None:
    result, registry = publish(_answer(503, "busy", **{"Retry-After": "600"}), argv=("--yes",))
    assert result.exit_code == 1
    assert registry.waits == []
    assert "Try again in 600 seconds." in text(result)


def test_publish_shows_the_registry_s_reason_as_data(publish) -> None:
    result, _registry = publish(
        _answer(409, "v1.0.0 already exists\npublish a new version \x1b[2J[bold]\n"),
        argv=("--yes",),
    )
    assert result.exit_code == 1
    assert "refused the package (HTTP 409)" in text(result)
    assert "v1.0.0 already exists\npublish a new version ?[2J[bold]" in result.output


@pytest.mark.parametrize(
    ("answer", "shown"),
    [
        (
            httpx2.Response(403, json={"detail": {"code": "X", "message": "Over the limit"}}),
            "Over the limit",
        ),
        (httpx2.Response(502, html="<html>secret page</html>"), "(HTTP 502)."),
        (httpx2.Response(307, headers={"Location": "https://elsewhere.test"}), "(HTTP 307)."),
    ],
)
def test_publish_failures_never_print_a_page_or_follow_a_redirect(
    monkeypatch, publish, answer, shown: str
) -> None:
    hints: list[str] = []
    monkeypatch.setattr(
        "rvs.artifacts.usage.print_limit_hint",
        lambda profile, account, *, publishing: hints.append(account),
    )
    result, registry = publish(answer, argv=("--yes",))
    assert result.exit_code == 1
    assert shown in text(result)
    assert "secret page" not in result.output
    assert len(registry.requests) == 1
    assert hints == (["ac_personal"] if answer.status_code == 403 else [])


def test_an_interrupted_upload_says_that_repeating_is_safe(publish) -> None:
    result, _registry = publish(httpx2.WriteError("https://push.example.test/x"), argv=("--yes",))
    assert result.exit_code == 1
    assert "Run the command again" in text(result)
    assert TOKEN not in result.output


def test_a_package_that_breaks_a_rule_stops_before_the_server(
    monkeypatch, tmp_path, publisher
) -> None:
    isolate(monkeypatch, tmp_path)
    fake = serve(monkeypatch, FakeApi([PERSONAL]))
    (tmp_path / "go.mod").touch()
    result = runner.invoke(app, ["art", "package", "publish", str(tmp_path)])
    assert result.exit_code == 1
    assert "Pass --version." in text(result)
    assert fake.calls == []


# ── which format ──────────────────────────────────────────────────────────────


def _zip(path: Path, *names: str) -> Path:
    with zipfile.ZipFile(path, "w") as archive:
        for name in names:
            archive.writestr(name, "{}")
    return path


@pytest.mark.parametrize(
    ("names", "kind"),
    [
        (("corp.example/lib@v1.0.0/go.mod", "corp.example/lib@v1.0.0/a.go"), "go"),
        (("corp.example/old@v1.0.0/a.go",), "go"),
        (("composer.json", "src/A.php"), "composer"),
        (("acme-lib-1f2e/composer.json", "acme-lib-1f2e/src/A.php"), "composer"),
    ],
)
def test_a_zip_file_shows_its_format(tmp_path, names, kind: str) -> None:
    assert command.choose_publisher(_zip(tmp_path / "a.zip", *names), None).kind == kind


def test_a_directory_shows_its_format_unless_it_fits_both(tmp_path) -> None:
    (tmp_path / "composer.json").touch()
    assert command.choose_publisher(tmp_path, None).kind == "composer"
    (tmp_path / "go.mod").touch()
    with pytest.raises(PackageError, match="go and composer"):
        command.choose_publisher(tmp_path, None)
    assert command.choose_publisher(tmp_path, "go").kind == "go"


@pytest.mark.parametrize(
    ("kind", "message"),
    [("npm", "`rvs npm publish`"), ("oci", "must be go or composer"), (None, "cannot tell")],
)
def test_other_packages_are_refused_with_the_way_to_publish_them(
    tmp_path, kind: str | None, message: str
) -> None:
    with pytest.raises(PackageError, match=message):
        command.choose_publisher(tmp_path, kind)


def test_a_file_that_is_no_zip_is_refused(tmp_path) -> None:
    (tmp_path / "a.zip").write_text("no archive", encoding="utf-8")
    with pytest.raises(PackageError, match="not a readable ZIP file"):
        command.choose_publisher(tmp_path / "a.zip", None)


@pytest.mark.parametrize("found", command.PUBLISHERS, ids=lambda item: item.kind)
def test_formats_that_cannot_pack_yet_say_so(found, tmp_path) -> None:
    with pytest.raises(PackageError, match="does not work yet"):
        found.prepare(tmp_path, "v1.0.0", tmp_path)
