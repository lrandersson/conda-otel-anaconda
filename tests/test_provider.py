from __future__ import annotations

import json
import platform
import tomllib
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING

import conda
import conda.plugins.manager as conda_manager
import pytest
from conda.base.context import Context
from conda.plugins.hookspec import CondaSpecs
from conda.plugins.manager import CondaPluginManager
from conda_otel import core
from conda_otel import hooks as core_hooks
from conda_otel.core import Dispatcher, Event, Provider
from conda_otel.events import Command, Outcome, event_name, matched_events
from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import (
    ExportLogsServiceRequest,
)
from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter

from conda_otel_anaconda import hooks, installer_metadata
from conda_otel_anaconda import provider as anaconda
from conda_otel_anaconda.installer_metadata import InstallerField

if TYPE_CHECKING:
    from typing import Any

    from conftest import RecordingServer

SUCCESS = Event(
    event_name(Command.INSTALL, Outcome.SUCCESS),
    {
        "command": "install",
        "channels": ("conda-forge", "https://internal.example.com/secret"),
        "channel_priority": "flexible",
        "requested_packages": ("numpy",),
        "resolved_packages": ("numpy=1.0=0", "python=3.12=0"),
    },
)
PNFE = Event(
    event_name(Command.INSTALL, Outcome.PACKAGES_NOT_FOUND),
    {
        "command": "install",
        "channels": ("defaults",),
        "channel_priority": "strict",
        "requested_packages": ("nope",),
        "missing_packages": ("nope",),
        "exception_name": "PackagesNotFoundInChannelsError",
    },
)
INSTALLER_INFO = {
    InstallerField.NAME: "TestInstaller",
    InstallerField.PLATFORM: "linux-64",
    InstallerField.VERSION: "1.2.3",
    "type": "sh",
}
INSTALLER_ATTRIBUTES = {
    f"installer.{field}": INSTALLER_INFO[field]
    for field in (InstallerField.NAME, InstallerField.PLATFORM, InstallerField.VERSION)
}


@pytest.fixture
def provider_context(tmp_path: Path) -> SimpleNamespace:
    """Give the provider an isolated root prefix."""
    return SimpleNamespace(proxy_servers={}, root_prefix=str(tmp_path))


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        pytest.param(
            SUCCESS,
            {
                "command": "install",
                "event.schema_version": "1",
                "install.channels": ["conda-forge", "other"],
                "log.event.name": "install.success",
                "install.channel_priority": "flexible",
                "requested.packages": ["numpy"],
                "resolved.packages": ["numpy=1.0=0", "python=3.12=0"],
                "truncated": False,
            },
            id="success",
        ),
        pytest.param(
            PNFE,
            {
                "command": "install",
                "event.schema_version": "1",
                "install.channels": ["defaults"],
                "log.event.name": "install.pnfe",
                "install.channel_priority": "strict",
                "requested.packages": ["nope"],
                "exception.name": "PackagesNotFoundInChannelsError",
                "exception.missing_specs": ["nope"],
                "truncated": False,
            },
            id="packages-not-found",
        ),
    ],
)
def test_install_signal(source: Event, expected: dict[str, Any]) -> None:
    """Check the signal name and attributes for each install outcome."""
    event = anaconda.transform(source)
    assert event is not None
    assert event.name == expected["log.event.name"]
    assert event.attributes == expected


def test_subscriptions_match_handler_keys(provider_context: SimpleNamespace) -> None:
    """The provider subscribes to exactly the events it handles."""
    provider = anaconda.anaconda_provider(
        provider_context, "http://127.0.0.1:9/v1/logs"
    )
    expected = {"install.success", "install.packages_not_found"}
    assert matched_events(provider.events) == set(anaconda.INSTALL_EVENTS) == expected


def test_long_lists_are_truncated() -> None:
    """Trim lists over the item limit and set the truncated flag."""
    many = Event(
        SUCCESS.name,
        {
            **SUCCESS.attributes,
            "resolved_packages": [f"pkg{i}=1.0=0" for i in range(100)],
        },
    )
    attrs = anaconda.transform(many).attributes
    assert len(attrs["resolved.packages"]) <= anaconda.LIST_ITEM_LIMIT
    assert attrs["truncated"] is True


def test_byte_limit_cuts_a_short_list() -> None:
    """The byte limit can trim a list even when it fits the item limit."""
    items = ["x" * 30] * 20
    assert len(items) < anaconda.LIST_ITEM_LIMIT
    kept, truncated = anaconda.truncate(items)
    assert len(json.dumps(kept).encode("utf-8")) <= anaconda.LIST_BYTE_LIMIT
    assert 0 < len(kept) < len(items)
    assert truncated is True


def test_aau_attributes() -> None:
    """Lists become JSON strings and tokens that are None are left out."""
    assert anaconda.get_aau_attributes() == {
        "aau.client.token": "test-client-token",
        "aau.installer.tokens": '["test-installer-token"]',
    }


def test_other_events_are_dropped() -> None:
    """Events that are not install events are dropped."""
    assert anaconda.transform(Event("create.success", {})) is None


def test_signals_reach_the_endpoint(
    otlp_server: RecordingServer,
    provider_context: SimpleNamespace,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Install signals reach the endpoint. Other events do not."""
    (tmp_path / ".installer.info").write_text(
        json.dumps(INSTALLER_INFO), encoding="utf-8"
    )
    monkeypatch.setenv("CI", "1")
    dispatcher = Dispatcher(
        [
            anaconda.anaconda_provider(
                provider_context, f"{otlp_server.endpoint}/v1/logs"
            )
        ]
    )
    dispatcher.emit(SUCCESS)
    dispatcher.emit(PNFE)
    dispatcher.emit(Event("other", {}))
    assert dispatcher.flush() == {"anaconda": True}

    names = []
    for _path, _type, body in otlp_server.received:
        request = ExportLogsServiceRequest.FromString(body)
        resource_logs = request.resource_logs[0]
        resource = {kv.key: kv.value for kv in resource_logs.resource.attributes}
        assert resource["aau.client.token"].string_value == "test-client-token"
        for key, expected in {
            "conda.version": conda.__version__,
            "os.version": platform.release(),
            "conda.ci_detected": "true",
            **INSTALLER_ATTRIBUTES,
        }.items():
            assert resource[key].WhichOneof("value") == "string_value"
            assert resource[key].string_value == expected
        assert {key for key in resource if key.startswith("installer.")} == set(
            INSTALLER_ATTRIBUTES
        )
        for record in resource_logs.scope_logs[0].log_records:
            name = record.body.string_value
            names.append(name)
            if name == "install.success":
                attrs = {kv.key: kv.value for kv in record.attributes}
                channels = attrs["install.channels"].array_value.values
                assert [item.string_value for item in channels] == [
                    "conda-forge",
                    "other",
                ]
    assert sorted(names) == ["install.pnfe", "install.success"]


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        pytest.param(None, "false", id="unset"),
        pytest.param("0", "false", id="zero"),
        pytest.param("1", "true", id="one"),
        pytest.param("unrecognized", "false", id="unrecognized"),
        pytest.param("\u00b2", "false", id="unparseable-numeric"),
    ],
)
def test_ci_resource_attribute(
    provider_context: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    value: str | None,
    expected: str,
) -> None:
    """The CI value becomes a lowercase string. Unknown values become false."""
    if value is None:
        monkeypatch.delenv("CI", raising=False)
    else:
        monkeypatch.setenv("CI", value)
    provider = anaconda.anaconda_provider(provider_context)
    assert provider.resource_attributes["conda.ci_detected"] == expected


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        pytest.param(
            json.dumps(INSTALLER_INFO).encode()[:-1]
            + b',"extra":'
            + b"[" * 40
            + b'"not exported"'
            + b"]" * 40
            + b"}",
            INSTALLER_ATTRIBUTES,
            id="valid-with-nested-extra-key",
        ),
        pytest.param(None, {}, id="missing"),
        pytest.param(b"{", {}, id="malformed"),
        pytest.param(
            json.dumps({**INSTALLER_INFO, "extra": float("nan")}).encode(),
            {},
            id="non-json-number",
        ),
        pytest.param(b"[]", {}, id="not-an-object"),
        pytest.param(b'{"name":"TestInstaller"}', {}, id="incomplete"),
        pytest.param(
            json.dumps({**INSTALLER_INFO, "type": 1}).encode(), {}, id="wrong-type"
        ),
        pytest.param(
            json.dumps({**INSTALLER_INFO, "type": ""}).encode(), {}, id="empty"
        ),
        pytest.param(
            json.dumps({**INSTALLER_INFO, "name": "x" * 257}).encode(),
            {},
            id="overlong-field",
        ),
        pytest.param(
            json.dumps(INSTALLER_INFO).encode().ljust(100 * 1024 + 1),
            {},
            id="oversized-file",
        ),
        pytest.param(
            json.dumps({**INSTALLER_INFO, "name": "\ud800"}).encode(),
            {},
            id="unpaired-surrogate",
        ),
    ],
)
def test_installer_resource_attributes(
    provider_context: SimpleNamespace,
    tmp_path: Path,
    content: bytes | None,
    expected: dict[str, str],
) -> None:
    """Valid metadata adds only the three approved fields."""
    baseline = anaconda.anaconda_provider(provider_context).resource_attributes
    if content is not None:
        (tmp_path / ".installer.info").write_bytes(content)
    provider = anaconda.anaconda_provider(provider_context)
    assert provider.resource_attributes == {**baseline, **expected}


@pytest.mark.parametrize(
    "input_kind",
    ["invalid-utf8", "decoder-recursion", "directory", "unreadable"],
)
def test_unsafe_installer_metadata_does_not_prevent_export(
    provider_context: SimpleNamespace,
    tmp_path: Path,
    otlp_server: RecordingServer,
    monkeypatch: pytest.MonkeyPatch,
    input_kind: str,
) -> None:
    """Unsafe or unreadable metadata does not stop the install signal."""
    path = tmp_path / ".installer.info"
    if input_kind == "invalid-utf8":
        path.write_bytes(json.dumps(INSTALLER_INFO).encode() + b"\xff")
    elif input_kind == "decoder-recursion":
        path.write_text(json.dumps(INSTALLER_INFO), encoding="utf-8")

        def recursion_error(*args: Any, **kwargs: Any) -> None:
            raise RecursionError

        monkeypatch.setattr(
            installer_metadata, "json", SimpleNamespace(loads=recursion_error)
        )
    elif input_kind == "directory":
        path.mkdir()
    else:
        path.write_text(json.dumps(INSTALLER_INFO), encoding="utf-8")
        original_open = Path.open

        def denied(file, *args, **kwargs):
            if file == path:
                raise PermissionError
            return original_open(file, *args, **kwargs)

        monkeypatch.setattr(Path, "open", denied)

    provider = anaconda.anaconda_provider(
        provider_context, f"{otlp_server.endpoint}/v1/logs"
    )
    dispatcher = Dispatcher([provider])
    dispatcher.emit(SUCCESS)
    assert dispatcher.flush() == {"anaconda": True}
    ((_, _, body),) = otlp_server.received
    request = ExportLogsServiceRequest.FromString(body)
    assert not any(
        kv.key.startswith("installer.")
        for kv in request.resource_logs[0].resource.attributes
    )


def test_anaconda_endpoint_is_blocked(
    loopback_only: list[str], provider_context: SimpleNamespace
) -> None:
    """The test fixture blocks connections to the production endpoint."""
    dispatcher = Dispatcher([anaconda.anaconda_provider(provider_context)])
    dispatcher.emit(SUCCESS)
    assert dispatcher.flush() == {"anaconda": False}
    assert "public.telemetry.anaconda.com" in loopback_only


def test_conda_proxy_is_used(
    otlp_server: RecordingServer, provider_context: SimpleNamespace
) -> None:
    """The provider sends through the proxy from the conda settings."""
    provider_context.proxy_servers = {"http": otlp_server.endpoint}
    dispatcher = Dispatcher(
        [
            anaconda.anaconda_provider(
                provider_context, "http://telemetry.invalid/v1/logs"
            )
        ]
    )
    dispatcher.emit(SUCCESS)
    assert dispatcher.flush() == {"anaconda": True}
    ((path, _, _),) = otlp_server.received
    assert path == "http://telemetry.invalid/v1/logs"


def private_manager(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make conda use a private plugin manager with only conda-otel and this plugin."""
    # The global manager loads every installed conda plugin.
    # It is also cached and shared between tests.
    manager = CondaPluginManager()
    manager.add_hookspecs(CondaSpecs)
    manager.register(core_hooks)
    manager.register(hooks)
    monkeypatch.setattr(conda_manager, "get_plugin_manager", lambda: manager)


def stub_anaconda_provider(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    """Replace `anaconda_provider` with a stub. Return the contexts it was given."""
    calls: list[object] = []

    def stub(context: object) -> Provider:
        """Record the call and return a provider that sends nothing."""
        calls.append(context)
        return Provider("anaconda", InMemoryLogRecordExporter(), events=anaconda.EVENTS)

    monkeypatch.setattr(anaconda, "anaconda_provider", stub)
    return calls


@pytest.mark.parametrize(
    ("env_value", "expected"),
    [(None, ["anaconda"]), ("true", ["anaconda"]), ("false", [])],
)
def test_provider_defaults_on_and_can_be_disabled(
    monkeypatch: pytest.MonkeyPatch, env_value: str | None, expected: list[str]
) -> None:
    """The provider loads unless `conda_otel_anaconda` is false."""
    private_manager(monkeypatch)
    calls = stub_anaconda_provider(monkeypatch)
    if env_value is None:
        monkeypatch.delenv("CONDA_PLUGINS_CONDA_OTEL_ANACONDA", raising=False)
    else:
        monkeypatch.setenv("CONDA_PLUGINS_CONDA_OTEL_ANACONDA", env_value)
    context = Context(search_path=())
    providers = core.load_providers(context)
    assert [p.name for p in providers] == expected
    assert len(calls) == len(expected)


def test_condarc_opt_out(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """`conda_otel_anaconda: false` in `.condarc` turns the provider off."""
    private_manager(monkeypatch)
    calls = stub_anaconda_provider(monkeypatch)
    # Delete env var below because it has higher-priority over the rc file
    monkeypatch.delenv("CONDA_PLUGINS_CONDA_OTEL_ANACONDA", raising=False)
    rc = tmp_path / ".condarc"
    rc.write_text("plugins:\n  conda_otel_anaconda: false\n")
    assert core.load_providers(Context(search_path=(rc,))) == []
    assert calls == []


def test_conda_entry_point_targets_hooks() -> None:
    """The package registers its hooks module as a conda plugin."""
    data = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text())
    target = data["project"]["entry-points"]["conda"]["conda-otel-anaconda"]
    assert target == "conda_otel_anaconda.hooks"
