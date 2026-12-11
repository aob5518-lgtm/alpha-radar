import json
import stat
from pathlib import Path
from zipfile import ZipFile

import pytest
from pydantic_settings.sources import DotEnvSettingsSource

from alpha_radar.config import Settings
from alpha_radar.signal_broadcast.handoff import PLACEHOLDER_URL, STREAM_PATH, generate
from alpha_radar.signal_broadcast.transport import authenticate


def test_handoff_pairs_private_credentials_and_receiver_defaults(tmp_path: Path) -> None:
    output = tmp_path / "handoff"
    archive = generate(output)
    parameters = json.loads((output / "receiver/connection-parameters.json").read_text())
    settings = Settings.model_validate(
        DotEnvSettingsSource(Settings, env_file=output / "operator/server.env")()
    )
    assert settings.signal_broadcast_enabled
    assert settings.signal_broadcast_provider_id == parameters["providerId"] == "alpha_radar"
    assert authenticate([parameters["headers"]["Authorization"]], settings) == "receiver_a"
    assert parameters["url"] == PLACEHOLDER_URL and not parameters["addressConfigured"]
    assert PLACEHOLDER_URL == f"ws://REPLACE_WITH_SERVER_IP:18000{STREAM_PATH}"
    operator_values = DotEnvSettingsSource(Settings, env_file=output / "operator/server.env")()
    assert operator_values["api_port"] == "18000"
    assert operator_values["next_public_api_url"] == "http://REPLACE_WITH_SERVER_IP:18000"
    defaults = parameters["clientDefaults"]
    assert defaults["maxMessageBytes"] == 65536
    assert defaults["pingIntervalSeconds"] == 15 and defaults["pongTimeoutSeconds"] == 10
    assert not defaults["compression"] and not defaults["followRedirects"]
    assert defaults["verifyTlsCertificate"]
    for path in [output, output / "receiver", output / "operator"]:
        assert stat.S_IMODE(path.stat().st_mode) == 0o700
    for path in [archive, *output.glob("*/*")]:
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    with ZipFile(archive) as bundle:
        assert set(bundle.namelist()) == {"README.md", "connection-parameters.json"}
        assert json.loads(bundle.read("connection-parameters.json")) == parameters
        assert "提交失败仍可能已推送" in bundle.read("README.md").decode()
    original = archive.read_bytes()
    with pytest.raises(FileExistsError):
        generate(output)
    assert archive.read_bytes() == original


@pytest.mark.parametrize(
    "endpoint",
    ["ws://192.0.2.10:18000", "ws://[2001:db8::10]:18000", "wss://signals.example.com"],
)
def test_handoffs_have_independent_tokens_and_allow_assigned_provider(
    tmp_path: Path, endpoint: str
) -> None:
    first, second = tmp_path / "first", tmp_path / "second"
    url = f"{endpoint}{STREAM_PATH}"
    generate(first, url=url, provider_id="assigned_provider", subscriber_id="client_b")
    generate(second)
    one = json.loads((first / "receiver/connection-parameters.json").read_text())
    two = json.loads((second / "receiver/connection-parameters.json").read_text())
    assert one["providerId"] == "assigned_provider"
    assert one["url"] == url and one["addressConfigured"]
    operator_values = DotEnvSettingsSource(Settings, env_file=first / "operator/server.env")()
    assert operator_values["api_port"] == "18000"
    assert operator_values["next_public_api_url"] == endpoint.replace("ws", "http", 1)
    assert one["headers"] != two["headers"]
    settings = Settings.model_validate(
        DotEnvSettingsSource(Settings, env_file=first / "operator/server.env")()
    )
    assert authenticate([one["headers"]["Authorization"]], settings) == "client_b"


@pytest.mark.parametrize(
    "url",
    [
        f"https://signals.example.com{STREAM_PATH}",
        f"wss://token@signals.example.com{STREAM_PATH}",
        f"wss://signals.example.com{STREAM_PATH}?token=secret",
        f"wss://signals.example.com{STREAM_PATH}?",
        f"wss://signals.example.com{STREAM_PATH}#",
        f"wss://signals.example.com:65536{STREAM_PATH}",
        f"wss://signals.example.com{STREAM_PATH}\n",
        "wss://signals.example.com/wrong-path",
    ],
)
def test_invalid_address_does_not_create_private_package(tmp_path: Path, url: str) -> None:
    output = tmp_path / "handoff"
    with pytest.raises(ValueError):
        generate(output, url=url)
    assert not output.exists()
