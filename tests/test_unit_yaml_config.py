"""Unit tests for selective loading of ``configuration.yaml`` in the unit test environment."""

from pathlib import Path
from typing import Any

import pytest

from ha_integration_test_harness.exceptions import HomeAssistantClientError
from ha_integration_test_harness.unit.yaml_config import _resolve_secret, load_core_settings, load_rest_command, load_yaml_file, uses_fake_secrets


def write_yaml(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def make_symlink(link: Path, target: Path) -> None:
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        link.symlink_to(target)
    except OSError as e:
        pytest.skip(f"Symlinks unavailable in this environment: {e}")


class TestLoadCoreSettings:
    def test_returns_empty_when_configuration_yaml_is_absent(self, tmp_path: Path) -> None:
        assert load_core_settings(tmp_path) == {}

    @pytest.mark.parametrize(
        "content",
        ["", "# only a comment\n", "default_config:\n", "homeassistant:\n", "homeassistant: ~\n"],
        ids=["empty", "comment", "no-homeassistant", "empty-homeassistant", "null-homeassistant"],
    )
    def test_returns_empty_when_no_core_settings_are_defined(self, tmp_path: Path, content: str) -> None:
        write_yaml(tmp_path / "configuration.yaml", content)

        assert load_core_settings(tmp_path) == {}

    def test_reads_all_five_core_settings_and_preserves_zero_values(self, tmp_path: Path) -> None:
        write_yaml(
            tmp_path / "configuration.yaml",
            "homeassistant:\n  time_zone: Europe/London\n  latitude: 0.0\n  longitude: -0.1\n  elevation: 0\n  unit_system: metric\n  country: GB\n  name: null\n",
        )

        assert load_core_settings(tmp_path) == {
            "time_zone": "Europe/London",
            "latitude": 0.0,
            "longitude": -0.1,
            "elevation": 0,
            "unit_system": "metric",
        }

    def test_omits_core_settings_explicitly_set_to_null(self, tmp_path: Path) -> None:
        write_yaml(tmp_path / "configuration.yaml", "homeassistant:\n  time_zone: Europe/London\n  latitude: null\n")

        assert load_core_settings(tmp_path) == {"time_zone": "Europe/London"}

    def test_ignores_utf8_bom_and_non_string_mapping_keys(self, tmp_path: Path) -> None:
        (tmp_path / "configuration.yaml").write_bytes("\ufeff123: ignored\nhomeassistant:\n  on: ignored\n  time_zone: Europe/London\n".encode())

        assert load_core_settings(tmp_path) == {"time_zone": "Europe/London"}

    def test_ignores_missing_includes_and_secrets_outside_core_settings(self, tmp_path: Path) -> None:
        write_yaml(
            tmp_path / "configuration.yaml",
            "\n".join(
                [
                    "homeassistant:",
                    "  time_zone: Europe/London",
                    "  unit_system: us_customary",
                    "  packages: !include_dir_named packages",
                    "  customize: !include customize.yaml",
                    "  country: !secret missing_country",
                    "automation: !include automations.yaml",
                    "script: !include scripts.yaml",
                    "mqtt:",
                    "  broker: !secret missing_broker",
                    "shell_command:",
                    "  run: !env_var MISSING_SHELL_VAR",
                ]
            )
            + "\n",
        )

        assert load_core_settings(tmp_path) == {"time_zone": "Europe/London", "unit_system": "us_customary"}

    def test_uses_fakesecrets_when_secrets_yaml_is_absent(self, tmp_path: Path) -> None:
        write_yaml(
            tmp_path / "configuration.yaml",
            "homeassistant:\n  time_zone: !secret tz\n  latitude: !secret lat\n  longitude: !secret lon\n  elevation: !secret elev\n  unit_system: !secret units\n",
        )
        write_yaml(tmp_path / "fakesecrets.yaml", "tz: Europe/London\nlat: 51.5\nlon: -0.1\nelev: 11\nunits: metric\n")

        assert load_core_settings(tmp_path) == {
            "time_zone": "Europe/London",
            "latitude": 51.5,
            "longitude": -0.1,
            "elevation": 11,
            "unit_system": "metric",
        }

    def test_real_secrets_win_over_fakesecrets(self, tmp_path: Path) -> None:
        write_yaml(tmp_path / "configuration.yaml", "homeassistant:\n  time_zone: !secret tz\n")
        write_yaml(tmp_path / "secrets.yaml", "tz: Europe/London\n")
        write_yaml(tmp_path / "fakesecrets.yaml", "tz: UTC\n")

        assert load_core_settings(tmp_path) == {"time_zone": "Europe/London"}

    def test_does_not_fall_through_to_fakesecrets_when_real_secrets_exist(self, tmp_path: Path) -> None:
        write_yaml(tmp_path / "configuration.yaml", "homeassistant:\n  time_zone: !secret tz\n")
        write_yaml(tmp_path / "secrets.yaml", "other: value\n")
        write_yaml(tmp_path / "fakesecrets.yaml", "tz: Europe/London\n")

        with pytest.raises(HomeAssistantClientError, match=r"Secret 'tz' not found in .*secrets\.yaml"):
            load_core_settings(tmp_path)

    def test_ignores_fakesecrets_in_a_subdirectory(self, tmp_path: Path) -> None:
        write_yaml(tmp_path / "configuration.yaml", "homeassistant: !include sub/core.yaml\n")
        write_yaml(tmp_path / "sub" / "core.yaml", "time_zone: !secret tz\n")
        write_yaml(tmp_path / "sub" / "fakesecrets.yaml", "tz: Europe/London\n")

        with pytest.raises(HomeAssistantClientError, match=r"no secrets\.yaml or fakesecrets\.yaml"):
            load_core_settings(tmp_path)

    def test_checks_subdirectory_secrets_before_root_fakesecrets(self, tmp_path: Path) -> None:
        write_yaml(tmp_path / "configuration.yaml", "homeassistant: !include sub/core.yaml\n")
        write_yaml(tmp_path / "sub" / "core.yaml", "time_zone: !secret tz\nlatitude: !secret lat\n")
        write_yaml(tmp_path / "sub" / "secrets.yaml", "tz: Europe/Paris\n")
        write_yaml(tmp_path / "fakesecrets.yaml", "tz: UTC\nlat: 48.8\n")

        assert load_core_settings(tmp_path) == {"time_zone": "Europe/Paris", "latitude": 48.8}

    def test_resolves_included_homeassistant_file_lazily(self, tmp_path: Path) -> None:
        write_yaml(tmp_path / "configuration.yaml", "homeassistant: !include sub/core.yaml\nautomation: !include missing.yaml\n")
        write_yaml(tmp_path / "sub" / "core.yaml", "time_zone: Europe/London\nlatitude: !secret lat\npackages: !include_dir_named missing_packages\n")
        write_yaml(tmp_path / "fakesecrets.yaml", "lat: 51.5\n")

        assert load_core_settings(tmp_path) == {"time_zone": "Europe/London", "latitude": 51.5}

    def test_resolves_empty_included_homeassistant_file(self, tmp_path: Path) -> None:
        write_yaml(tmp_path / "configuration.yaml", "homeassistant: !include core.yaml\n")
        write_yaml(tmp_path / "core.yaml", "")

        assert load_core_settings(tmp_path) == {}

    def test_resolves_include_dir_merge_named_homeassistant_lazily(self, tmp_path: Path) -> None:
        write_yaml(tmp_path / "configuration.yaml", "homeassistant: !include_dir_merge_named core\n")
        write_yaml(tmp_path / "core" / "01_location.yaml", "time_zone: Europe/London\nlatitude: !secret lat\n")
        write_yaml(tmp_path / "core" / "02_empty.yaml", "")
        write_yaml(tmp_path / "core" / "03_packages.yaml", "packages: !include missing.yaml\n")
        write_yaml(tmp_path / "core" / ".hidden.yaml", "time_zone: Invalid/Zone\n")
        write_yaml(tmp_path / "core" / "secrets.yaml", "lat: 51.5\n")

        assert load_core_settings(tmp_path) == {"time_zone": "Europe/London", "latitude": 51.5}

    def test_supports_yaml_merge_keys_and_precedence(self, tmp_path: Path) -> None:
        write_yaml(
            tmp_path / "configuration.yaml",
            "\n".join(
                [
                    "_first: &first",
                    "  time_zone: Europe/London",
                    "  elevation: 10",
                    "  packages: !include missing.yaml",
                    "_second: &second",
                    "  time_zone: UTC",
                    "  latitude: 51.5",
                    "homeassistant:",
                    "  <<: [*first, *second]",
                    "  elevation: 25",
                ]
            )
            + "\n",
        )

        assert load_core_settings(tmp_path) == {"time_zone": "Europe/London", "latitude": 51.5, "elevation": 25}

    def test_supports_single_merge_key_from_include(self, tmp_path: Path) -> None:
        write_yaml(tmp_path / "configuration.yaml", "homeassistant:\n  <<: !include base.yaml\n  unit_system: metric\n")
        write_yaml(tmp_path / "base.yaml", "time_zone: Europe/London\n")

        assert load_core_settings(tmp_path) == {"time_zone": "Europe/London", "unit_system": "metric"}

    def test_allows_non_circular_repeated_include(self, tmp_path: Path) -> None:
        write_yaml(tmp_path / "configuration.yaml", "homeassistant:\n  latitude: !include num.yaml\n  longitude: !include num.yaml\n")
        write_yaml(tmp_path / "num.yaml", "12.5\n")

        assert load_core_settings(tmp_path) == {"latitude": 12.5, "longitude": 12.5}

    def test_resolves_env_var_and_default(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("TEST_HA_TZ", "Europe/London")
        monkeypatch.delenv("TEST_HA_UNITS", raising=False)
        write_yaml(tmp_path / "configuration.yaml", "homeassistant:\n  time_zone: !env_var TEST_HA_TZ\n  unit_system: !env_var TEST_HA_UNITS metric\n")

        assert load_core_settings(tmp_path) == {"time_zone": "Europe/London", "unit_system": "metric"}

    @pytest.mark.parametrize(
        ("config", "extra_files", "pattern"),
        [
            ("homeassistant:\n  time_zone: !secret tz\n", {"fakesecrets.yaml": "other: 1\n"}, r"Secret 'tz' not found in .*fakesecrets\.yaml"),
            ("homeassistant:\n  time_zone: !secret tz\n", {"fakesecrets.yaml": "tz: [unclosed\n"}, r"Could not parse YAML in .*fakesecrets\.yaml"),
            ("homeassistant:\n  time_zone: !secret tz\n", {"fakesecrets.yaml": "- a\n- b\n"}, r"fakesecrets\.yaml must contain a YAML mapping"),
            ("homeassistant:\n  time_zone: !include missing_tz.yaml\n", {}, r"Could not read .*missing_tz\.yaml"),
            ("homeassistant: !include missing_core.yaml\n", {}, r"Could not read .*missing_core\.yaml"),
            ("homeassistant: !include_dir_merge_named missing_dir\n", {}, r"Include directory not found: .*missing_dir"),
            ("homeassistant: [not, a, mapping]\n", {}, r"Expected a mapping for 'homeassistant'"),
            ("homeassistant:\n  time_zone: [unclosed\n", {}, r"Could not parse YAML in .*configuration\.yaml"),
            ("- not\n- a\n- mapping\n", {}, r"Expected a mapping in .*configuration\.yaml"),
            ("homeassistant:\n  time_zone: !env_var MISSING_HA_TZ\n", {}, r"Environment variable 'MISSING_HA_TZ' is not set"),
            ("homeassistant:\n  time_zone: !unknown_tag x\n", {}, r"Could not parse YAML in .*configuration\.yaml"),
            ("homeassistant:\n  time_zone: !secret [a]\n", {}, r"!secret .* expects a scalar value"),
            ("homeassistant: !include a.yaml\n", {"a.yaml": "!include b.yaml\n", "b.yaml": "!include a.yaml\n"}, r"Circular !include detected"),
            ("homeassistant: !include a.yaml\n", {"a.yaml": "!include a.yaml\n"}, r"Circular !include detected"),
            ("homeassistant: &ha\n  <<: *ha\n", {}, r"Circular YAML merge key detected"),
            ("homeassistant:\n  time_zone: !!python/object/apply:os.system ['echo boom']\n", {}, r"Could not parse YAML in .*configuration\.yaml"),
            (
                "homeassistant: !include sub/core.yaml\n",
                {"sub/core.yaml": "time_zone: !secret tz\n", "sub/secrets.yaml": "tz: [unclosed\n", "fakesecrets.yaml": "tz: UTC\n"},
                r"Could not parse YAML in .*sub[\\/]secrets\.yaml",
            ),
            (
                "homeassistant: !include sub/core.yaml\n",
                {"sub/core.yaml": "time_zone: !secret tz\n", "sub/secrets.yaml": "- a\n", "fakesecrets.yaml": "tz: UTC\n"},
                r"sub[\\/]secrets\.yaml must contain a YAML mapping",
            ),
        ],
        ids=[
            "missing-secret-in-fakesecrets",
            "invalid-fakesecrets-yaml",
            "non-mapping-fakesecrets",
            "missing-setting-include",
            "missing-homeassistant-include",
            "missing-include-dir",
            "non-mapping-homeassistant",
            "invalid-configuration-yaml",
            "non-mapping-configuration",
            "missing-env-var",
            "unknown-tag",
            "non-scalar-secret-arg",
            "circular-include",
            "self-include",
            "circular-merge-key",
            "unsafe-python-tag-in-core-setting",
            "invalid-subdir-secrets-yaml",
            "non-mapping-subdir-secrets",
        ],
    )
    def test_raises_with_reason_when_core_settings_cannot_be_read(self, tmp_path: Path, config: str, extra_files: dict[str, str], pattern: str) -> None:
        write_yaml(tmp_path / "configuration.yaml", config)
        for rel_path, content in extra_files.items():
            write_yaml(tmp_path / rel_path, content)

        with pytest.raises(HomeAssistantClientError, match=pattern):
            load_core_settings(tmp_path)

    def test_empty_fakesecrets_reports_missing_secret(self, tmp_path: Path) -> None:
        write_yaml(tmp_path / "configuration.yaml", "homeassistant:\n  time_zone: !secret tz\n")
        write_yaml(tmp_path / "fakesecrets.yaml", "")

        with pytest.raises(HomeAssistantClientError, match=r"Secret 'tz' not found in .*fakesecrets\.yaml"):
            load_core_settings(tmp_path)

    def test_unreadable_secrets_file_raises_with_reason(self, tmp_path: Path) -> None:
        write_yaml(tmp_path / "configuration.yaml", "homeassistant:\n  time_zone: !secret tz\n")
        (tmp_path / "fakesecrets.yaml").write_bytes(b"\xff\xfe")

        with pytest.raises(HomeAssistantClientError, match=r"Could not read .*fakesecrets\.yaml"):
            load_core_settings(tmp_path)

    def test_ignores_unsafe_python_tag_outside_core_settings(self, tmp_path: Path) -> None:
        write_yaml(tmp_path / "configuration.yaml", "automation: !!python/object/apply:os.system ['echo boom']\nhomeassistant:\n  time_zone: Europe/London\n")

        assert load_core_settings(tmp_path) == {"time_zone": "Europe/London"}

    def test_diamond_merge_keys_do_not_trigger_cycle_error(self, tmp_path: Path) -> None:
        write_yaml(
            tmp_path / "configuration.yaml",
            "_shared: &shared\n  time_zone: Europe/London\n_a: &a\n  <<: *shared\n_b: &b\n  <<: *shared\n  elevation: 5\nhomeassistant:\n  <<: [*a, *b]\n",
        )

        assert load_core_settings(tmp_path) == {"time_zone": "Europe/London", "elevation": 5}

    def test_directory_secrets_yaml_does_not_fall_through_to_fakesecrets(self, tmp_path: Path) -> None:
        write_yaml(tmp_path / "configuration.yaml", "homeassistant:\n  time_zone: !secret tz\n")
        (tmp_path / "secrets.yaml").mkdir()
        write_yaml(tmp_path / "fakesecrets.yaml", "tz: Europe/London\n")

        with pytest.raises(HomeAssistantClientError, match=r"Could not read .*secrets\.yaml"):
            load_core_settings(tmp_path)

    def test_broken_symlink_secrets_yaml_does_not_fall_through_to_fakesecrets(self, tmp_path: Path) -> None:
        write_yaml(tmp_path / "configuration.yaml", "homeassistant:\n  time_zone: !secret tz\n")
        make_symlink(tmp_path / "secrets.yaml", tmp_path / "does_not_exist.yaml")
        write_yaml(tmp_path / "fakesecrets.yaml", "tz: Europe/London\n")

        with pytest.raises(HomeAssistantClientError, match=r"Could not read .*secrets\.yaml"):
            load_core_settings(tmp_path)

    def test_rejects_outside_config_root_includes_and_secrets(self, tmp_path: Path) -> None:
        root = tmp_path / "config"
        outside = tmp_path / "outside"
        write_yaml(outside / "secrets.yaml", "tz: UTC\n")
        write_yaml(outside / "core.yaml", "time_zone: !secret tz\n")

        write_yaml(root / "configuration.yaml", "homeassistant: !include ../outside/core.yaml\n")
        with pytest.raises(HomeAssistantClientError, match="escapes configuration root"):
            load_core_settings(root)

        write_yaml(root / "configuration.yaml", f"homeassistant: !include {(outside / 'core.yaml').as_posix()}\n")
        with pytest.raises(HomeAssistantClientError, match="escapes configuration root"):
            load_core_settings(root)

        write_yaml(root / "configuration.yaml", "homeassistant: !include_dir_merge_named ../outside\n")
        with pytest.raises(HomeAssistantClientError, match="escapes configuration root"):
            load_core_settings(root)

        with pytest.raises(HomeAssistantClientError, match="escapes configuration root"):
            _resolve_secret("tz", outside / "core.yaml", root, {})

    @pytest.mark.parametrize("secret_name", ["secrets.yaml", "fakesecrets.yaml"])
    def test_rejects_symlinked_secrets_escaping_config_root(self, tmp_path: Path, secret_name: str) -> None:
        root = tmp_path / "config"
        outside_secret = tmp_path / "outside" / "real.yaml"
        write_yaml(outside_secret, "tz: UTC\n")
        write_yaml(root / "configuration.yaml", "homeassistant:\n  time_zone: !secret tz\n")
        make_symlink(root / secret_name, outside_secret)

        with pytest.raises(HomeAssistantClientError, match="escapes configuration root"):
            load_core_settings(root)

    def test_rejects_symlinked_include_and_dir_entry_escaping_config_root(self, tmp_path: Path) -> None:
        root = tmp_path / "config"
        outside_file = tmp_path / "outside" / "core.yaml"
        write_yaml(outside_file, "time_zone: UTC\n")

        write_yaml(root / "configuration.yaml", "homeassistant: !include linked.yaml\n")
        make_symlink(root / "linked.yaml", outside_file)
        with pytest.raises(HomeAssistantClientError, match="escapes configuration root"):
            load_core_settings(root)

        write_yaml(root / "configuration.yaml", "homeassistant: !include_dir_merge_named core\n")
        make_symlink(root / "core" / "linked.yaml", outside_file)
        with pytest.raises(HomeAssistantClientError, match="escapes configuration root"):
            load_core_settings(root)

    def test_skips_fakesecrets_in_include_dir_merge_named(self, tmp_path: Path) -> None:
        write_yaml(tmp_path / "configuration.yaml", "homeassistant: !include_dir_merge_named core\n")
        write_yaml(tmp_path / "core" / "location.yaml", "time_zone: Europe/London\n")
        write_yaml(tmp_path / "core" / "fakesecrets.yaml", "time_zone: UTC\n")

        assert load_core_settings(tmp_path) == {"time_zone": "Europe/London"}


class TestLoadRestCommand:
    def test_raises_not_defined_when_configuration_is_missing_or_empty(self, tmp_path: Path) -> None:
        with pytest.raises(HomeAssistantClientError, match=r"rest_command\.ping is not defined"):
            load_rest_command(tmp_path, "ping")

        write_yaml(tmp_path / "configuration.yaml", "")
        with pytest.raises(HomeAssistantClientError, match=r"rest_command\.ping is not defined"):
            load_rest_command(tmp_path, "ping")

    def test_loads_command_with_fakesecrets_and_ignores_unrelated_failures(self, tmp_path: Path) -> None:
        write_yaml(
            tmp_path / "configuration.yaml",
            "\n".join(
                [
                    "automation: !include missing.yaml",
                    "rest_command:",
                    "  get_price:",
                    "    url: !secret price_url",
                    "    headers: !include headers.yaml",
                    "  other:",
                    "    url: !secret missing_other",
                    "rest_command empty:",
                    "rest_command extra:",
                    "  second:",
                    "    url: http://second.invalid",
                ]
            )
            + "\n",
        )
        write_yaml(tmp_path / "headers.yaml", "Authorization: !secret token\n")
        write_yaml(tmp_path / "fakesecrets.yaml", "price_url: http://fake.invalid\ntoken: Bearer fake\n")

        assert load_rest_command(tmp_path, "get_price") == {"url": "http://fake.invalid", "headers": {"Authorization": "Bearer fake"}}
        assert load_rest_command(tmp_path, "second") == {"url": "http://second.invalid"}
        with pytest.raises(HomeAssistantClientError, match=r"rest_command\.missing is not defined"):
            load_rest_command(tmp_path, "missing")
        with pytest.raises(HomeAssistantClientError, match=r"Secret 'missing_other' not found"):
            load_rest_command(tmp_path, "other")

    def test_include_dir_named_defers_unrelated_files(self, tmp_path: Path) -> None:
        write_yaml(tmp_path / "configuration.yaml", "rest_command: !include_dir_named commands\n")
        write_yaml(tmp_path / "commands" / "good.yaml", "url: http://good.invalid\n")
        write_yaml(tmp_path / "commands" / "broken.yaml", "url: [unclosed\n")
        write_yaml(tmp_path / "commands" / "empty.yaml", "")
        write_yaml(tmp_path / "commands" / "fakesecrets.yaml", "url: http://secret.invalid\n")

        assert load_rest_command(tmp_path, "good") == {"url": "http://good.invalid"}
        with pytest.raises(HomeAssistantClientError, match=r"Could not parse YAML in .*broken\.yaml"):
            load_rest_command(tmp_path, "broken")
        with pytest.raises(HomeAssistantClientError, match=r"rest_command\.empty is not defined"):
            load_rest_command(tmp_path, "empty")
        with pytest.raises(HomeAssistantClientError, match=r"rest_command\.fakesecrets is not defined"):
            load_rest_command(tmp_path, "fakesecrets")

    def test_explicit_empty_rest_command_returns_none(self, tmp_path: Path) -> None:
        write_yaml(tmp_path / "configuration.yaml", "rest_command:\n  empty:\n")

        assert load_rest_command(tmp_path, "empty") is None

    def test_rejects_symlinked_rest_command_in_include_dir_named(self, tmp_path: Path) -> None:
        root = tmp_path / "config"
        outside_file = tmp_path / "outside" / "cmd.yaml"
        write_yaml(outside_file, "url: http://outside.invalid\n")
        write_yaml(root / "configuration.yaml", "rest_command: !include_dir_named commands\n")
        write_yaml(root / "commands" / "good.yaml", "url: http://good.invalid\n")
        make_symlink(root / "commands" / "linked.yaml", outside_file)

        with pytest.raises(HomeAssistantClientError, match="escapes configuration root"):
            load_rest_command(root, "good")

    def test_include_dir_helpers_inside_command_definition(self, tmp_path: Path) -> None:
        write_yaml(
            tmp_path / "configuration.yaml",
            "\n".join(
                [
                    "rest_command:",
                    "  full:",
                    "    url: http://full.invalid",
                    "    named: !include_dir_named named",
                    "    merged_named: !include_dir_merge_named merged_named",
                    "    items: !include_dir_list items",
                    "    merged_items: !include_dir_merge_list merged_items",
                ]
            )
            + "\n",
        )
        write_yaml(tmp_path / "named" / "a.yaml", "x: 1\n")
        write_yaml(tmp_path / "named" / "empty.yaml", "")
        write_yaml(tmp_path / "merged_named" / "a.yaml", "k1: v1\n")
        write_yaml(tmp_path / "merged_named" / "empty.yaml", "")
        write_yaml(tmp_path / "items" / "a.yaml", "one\n")
        write_yaml(tmp_path / "items" / "empty.yaml", "")
        write_yaml(tmp_path / "merged_items" / "a.yaml", "- 1\n- 2\n")
        write_yaml(tmp_path / "merged_items" / "empty.yaml", "")

        loaded: dict[str, Any] = load_rest_command(tmp_path, "full")
        assert loaded == {
            "url": "http://full.invalid",
            "named": {"a": {"x": 1}},
            "merged_named": {"k1": "v1"},
            "items": ["one"],
            "merged_items": [1, 2],
        }

    def test_empty_included_value_returns_none(self, tmp_path: Path) -> None:
        write_yaml(tmp_path / "configuration.yaml", "rest_command:\n  cmd:\n    url: !include empty.yaml\n")
        write_yaml(tmp_path / "empty.yaml", "")

        assert load_rest_command(tmp_path, "cmd") == {"url": None}

    @pytest.mark.parametrize(
        ("config", "extra_files", "pattern"),
        [
            ("rest_command: !include missing.yaml\n", {}, r"Could not read .*missing\.yaml"),
            ("rest_command:\n  cmd:\n    headers: !include_dir_merge_named d\n", {"d/bad.yaml": "- a\n"}, r"must contain a YAML mapping for !include_dir_merge_named"),
            ("rest_command:\n  cmd:\n    items: !include_dir_merge_list d\n", {"d/bad.yaml": "a: 1\n"}, r"must contain a YAML list for !include_dir_merge_list"),
        ],
        ids=["missing-rest-command-include", "invalid-merge-named", "invalid-merge-list"],
    )
    def test_raises_with_reason_on_invalid_rest_command_config(self, tmp_path: Path, config: str, extra_files: dict[str, str], pattern: str) -> None:
        write_yaml(tmp_path / "configuration.yaml", config)
        for rel_path, content in extra_files.items():
            write_yaml(tmp_path / rel_path, content)

        with pytest.raises(HomeAssistantClientError, match=pattern):
            load_rest_command(tmp_path, "cmd")


class TestFakeSecretsHelpers:
    def test_uses_fake_secrets_only_when_real_secrets_are_absent(self, tmp_path: Path) -> None:
        assert not uses_fake_secrets(tmp_path)

        write_yaml(tmp_path / "fakesecrets.yaml", "token: fake\n")
        assert uses_fake_secrets(tmp_path)

        write_yaml(tmp_path / "secrets.yaml", "token: real\n")
        assert not uses_fake_secrets(tmp_path)

    def test_uses_fake_secrets_treats_directory_secrets_yaml_as_present(self, tmp_path: Path) -> None:
        write_yaml(tmp_path / "fakesecrets.yaml", "token: fake\n")
        (tmp_path / "secrets.yaml").mkdir()

        assert not uses_fake_secrets(tmp_path)

    def test_uses_fake_secrets_treats_broken_symlink_secrets_yaml_as_present(self, tmp_path: Path) -> None:
        write_yaml(tmp_path / "fakesecrets.yaml", "token: fake\n")
        make_symlink(tmp_path / "secrets.yaml", tmp_path / "missing.yaml")

        assert not uses_fake_secrets(tmp_path)

    def test_load_yaml_file_resolves_fakesecrets_and_checks_containment(self, tmp_path: Path) -> None:
        root = tmp_path / "config"
        outside = tmp_path / "outside"
        write_yaml(root / "fakesecrets.yaml", "label: fake-value\n")
        write_yaml(root / "templates" / "sensor.yaml", "sensor:\n  - name: Greeting\n    state: !secret label\n")
        write_yaml(outside / "secret.yaml", "sensor:\n  - name: Escape\n    state: bad\n")

        assert load_yaml_file(root / "templates" / "sensor.yaml", root) == {"sensor": [{"name": "Greeting", "state": "fake-value"}]}
        with pytest.raises(HomeAssistantClientError, match="escapes configuration root"):
            load_yaml_file(outside / "secret.yaml", root)
