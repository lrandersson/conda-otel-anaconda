from __future__ import annotations

import json
import platform
import tomllib
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING

import conda.plugins.manager as conda_manager
import pytest
from conda.base.context import Context
from conda.plugins.hookspec import CondaSpecs
from conda.plugins.manager import CondaPluginManager
from conda_otel import core
from conda_otel import hooks as core_hooks
from conda_otel.core import Dispatcher, Event, Provider
from conda_otel.events import Command, Outcome, event_name, matched_events
from conftest import decode_request
from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter

from conda_otel_anaconda import __version__, hooks
from conda_otel_anaconda import provider as anaconda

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


def test_subscriptions_match_handler_keys() -> None:
    """The provider subscribes to exactly the events it handles."""
    provider = anaconda.anaconda_provider(
        SimpleNamespace(proxy_servers={}), "http://127.0.0.1:9/v1/logs"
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


def test_signals_reach_the_endpoint(otlp_server: RecordingServer) -> None:
    """Install signals reach the endpoint. Other events do not."""
    dispatcher = Dispatcher(
        [
            anaconda.anaconda_provider(
                SimpleNamespace(proxy_servers={}), f"{otlp_server.endpoint}/v1/logs"
            )
        ]
    )
    dispatcher.emit(SUCCESS)
    dispatcher.emit(PNFE)
    dispatcher.emit(Event("other", {}))
    assert dispatcher.flush() == {"anaconda": True}

    records: list[dict[str, Any]] = []
    resource: dict[str, Any] = {}
    for _path, _type, body in otlp_server.received:
        batch, resource = decode_request(body)
        records.extend(batch)
    assert len(records) == 2
    by_name = {record["body"]: record for record in records}
    assert by_name == {
        "install.success": {
            "body": "install.success",
            "command": "install",
            "event.schema_version": "1",
            "install.channels": ["conda-forge", "other"],
            "log.event.name": "install.success",
            "install.channel_priority": "flexible",
            "requested.packages": ["numpy"],
            "resolved.packages": ["numpy=1.0=0", "python=3.12=0"],
            "truncated": False,
        },
        "install.pnfe": {
            "body": "install.pnfe",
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
    }
    # Skip keys that change per process or per SDK version.
    stable = {
        key: value
        for key, value in resource.items()
        if not key.startswith("telemetry.sdk.")
        and key not in {"service.version", "service.instance.id"}
    }
    assert stable == {
        "service.name": "conda-otel-anaconda",
        "platform": "conda",
        "os.type": platform.system(),
        "python.version": platform.python_version(),
        "client.sdk.version": __version__,
        "schema.version": anaconda.RESOURCE_SCHEMA_VERSION,
        "parameters": "{}",
        "aau.client.token": "test-client-token",
        "aau.installer.tokens": '["test-installer-token"]',
    }


def test_anaconda_endpoint_is_blocked(loopback_only: list[str]) -> None:
    """The test fixture blocks connections to the production endpoint."""
    dispatcher = Dispatcher(
        [anaconda.anaconda_provider(SimpleNamespace(proxy_servers={}))]
    )
    dispatcher.emit(SUCCESS)
    assert dispatcher.flush() == {"anaconda": False}
    assert "public.telemetry.anaconda.com" in loopback_only


def test_conda_proxy_is_used(
    monkeypatch: pytest.MonkeyPatch, otlp_server: RecordingServer
) -> None:
    """The provider sends through the proxy from the conda settings."""
    monkeypatch.delenv("HTTP_PROXY", raising=False)
    monkeypatch.delenv("http_proxy", raising=False)
    context = SimpleNamespace(proxy_servers={"http": otlp_server.endpoint})
    dispatcher = Dispatcher(
        [anaconda.anaconda_provider(context, "http://telemetry.invalid/v1/logs")]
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
