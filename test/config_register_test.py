"""Tests for the app.yml that ``pulsar-config`` writes for pulsar-relay."""

import pytest
import yaml

from pulsar.scripts import config

RELAY_URL = "https://relay.test"
REGISTER_ARGS = [
    "--register-with-galaxy", "https://galaxy.test",
    "--galaxy-token", "token",
    "--relay-url", RELAY_URL,
]


@pytest.fixture(autouse=True)
def registration(monkeypatch):
    monkeypatch.setattr(
        config,
        "register_with_galaxy",
        lambda **kwargs: {"relay_url": RELAY_URL, "manager_name": "cr-0123abcd"},
    )


def _assert_relay_config(directory):
    app = yaml.safe_load((directory / "app.yml").read_text())
    assert app["message_queue_url"] == RELAY_URL
    assert app["message_queue_credentials_file"] == str(directory / "relay_credentials.json")
    assert app["staging_directory"] == str(directory / "staging")
    assert app["persistence_directory"] == str(directory / "persisted_data")
    assert (directory / "staging").is_dir()
    assert (directory / "persisted_data").is_dir()
    return app


# The last two are only valid YAML if the paths are escaped.
@pytest.mark.parametrize("name", ["plain", 'with"quote', "with\\uback"])
def test_register_puts_staging_and_persistence_beside_credentials(tmp_path, name):
    directory = tmp_path / name
    assert config.main(["--directory", str(directory), *REGISTER_ARGS]) == 0

    app = _assert_relay_config(directory)
    assert app["managers"] == {"cr-0123abcd": {}}


def test_register_keeps_existing_app_yml(tmp_path, capsys):
    app_yml = tmp_path / "app.yml"
    app_yml.write_text("managers: {}\n")
    assert config.main(["--directory", str(tmp_path), *REGISTER_ARGS]) == 0

    assert app_yml.read_text() == "managers: {}\n"
    assert not (tmp_path / "staging").exists()
    assert not (tmp_path / "persisted_data").exists()
    out = capsys.readouterr().out
    assert str(tmp_path / "staging") in out
    assert str(tmp_path / "persisted_data") in out


def test_relay_scaffold_puts_staging_and_persistence_beside_credentials(tmp_path):
    config.main(["--directory", str(tmp_path), "--mq", "--relay-url", RELAY_URL])
    _assert_relay_config(tmp_path)
