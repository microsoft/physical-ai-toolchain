"""Tests for training/il/scripts/lerobot/_env.py."""

from __future__ import annotations

import sys
from importlib.metadata import PackageNotFoundError

import pytest
from conftest import load_training_module
from packaging.version import InvalidVersion
from pytest_mock import MockerFixture

_ENV = load_training_module(
    "training_il_scripts_lerobot_env",
    "training/il/scripts/lerobot/_env.py",
)


class TestDefaultTrackingFlag:
    @pytest.mark.parametrize(
        ("lerobot_version", "expected_flag"),
        [
            ("0.6.1", "--wandb.enable=false"),
            ("0.6.10", "--wandb.enable=false"),
            ("0.7.0rc1", "--wandb.enable=false"),
            ("0.7.0", "--trackio.enable=false"),
            ("0.7.0.post1", "--trackio.enable=false"),
            ("0.7.1", "--trackio.enable=false"),
            ("0.10.0", "--trackio.enable=false"),
            ("1.0.0", "--trackio.enable=false"),
        ],
    )
    def test_given_lerobot_version_when_selecting_default_then_returns_supported_flag(
        self, mocker: MockerFixture, lerobot_version: str, expected_flag: str
    ) -> None:
        package_version = mocker.patch.object(_ENV, "version", return_value=lerobot_version)

        assert _ENV.default_tracking_flag() == expected_flag
        package_version.assert_called_once_with("lerobot")

    def test_given_missing_metadata_when_selecting_default_then_raises(self, mocker: MockerFixture) -> None:
        mocker.patch.object(_ENV, "version", side_effect=PackageNotFoundError("lerobot"))

        with pytest.raises(PackageNotFoundError, match="lerobot"):
            _ENV.default_tracking_flag()

    def test_given_invalid_metadata_when_selecting_default_then_raises(self, mocker: MockerFixture) -> None:
        mocker.patch.object(_ENV, "version", return_value="not-a-version")

        with pytest.raises(InvalidVersion, match="not-a-version"):
            _ENV.default_tracking_flag()

    def test_given_packaging_unavailable_when_importing_env_then_dataset_helpers_remain_usable(
        self, mocker: MockerFixture
    ) -> None:
        mocker.patch.dict(sys.modules, {"packaging": None, "packaging.version": None})

        env = load_training_module("lerobot_env_without_packaging", "training/il/scripts/lerobot/_env.py")

        assert env.parse_url_list_env("[]") == []


class TestAppendDefaultTrackingFlag:
    @pytest.mark.parametrize(
        ("initial_args", "lerobot_version", "expected_flag"),
        [
            ([], "0.6.1", "--wandb.enable=false"),
            (["--job_name=test--wandb--trackio"], "0.6.1", "--wandb.enable=false"),
            (["--policy.push_to_hub=false"], "0.7.0", "--trackio.enable=false"),
            (["--job_name=test--wandb--trackio"], "0.7.0", "--trackio.enable=false"),
        ],
    )
    def test_given_no_tracking_override_when_appending_default_then_appends_version_flag(
        self,
        mocker: MockerFixture,
        initial_args: list[str],
        lerobot_version: str,
        expected_flag: str,
    ) -> None:
        package_version = mocker.patch.object(_ENV, "version", return_value=lerobot_version)
        arguments = list(initial_args)

        _ENV.append_default_tracking_flag(arguments)

        assert arguments == [*initial_args, expected_flag]
        package_version.assert_called_once_with("lerobot")

    @pytest.mark.parametrize(
        "tracking_args",
        [
            ["--wandb.enable=true"],
            ["--wandb.enable", "false"],
            ["--wandb.project=explicit-project"],
            ["--trackio.enable=true"],
            ["--trackio.enable=false"],
            ["--trackio.enable", "true"],
            ["--trackio.project=explicit-project"],
        ],
    )
    def test_given_tracking_override_when_appending_default_then_leaves_arguments_unchanged(
        self, mocker: MockerFixture, tracking_args: list[str]
    ) -> None:
        default_flag = mocker.patch.object(_ENV, "default_tracking_flag", side_effect=PackageNotFoundError("lerobot"))
        arguments = ["--policy.push_to_hub=false", *tracking_args]

        _ENV.append_default_tracking_flag(arguments)

        assert arguments == ["--policy.push_to_hub=false", *tracking_args]
        default_flag.assert_not_called()


class TestParseUrlListEnv:
    @pytest.mark.parametrize(
        "raw",
        [
            None,
            "",
            "[]",
            "[ ]",
            "[\n]",
            "[\n  \n]",
            '[""]',
            '[" "]',
            '["\t"]',
            "[null]",
            "[null, null]",
            "null",
            '{"a": 1}',
            "not-json",
            "[",
            '"single-string"',
            "42",
            "true",
        ],
    )
    def test_returns_empty_for_non_url_payloads(self, raw):
        assert _ENV.parse_url_list_env(raw) == []

    def test_parses_single_url(self):
        raw = '["https://acct.blob.core.windows.net/c/p"]'
        assert _ENV.parse_url_list_env(raw) == ["https://acct.blob.core.windows.net/c/p"]

    def test_parses_multiple_urls_in_order(self):
        raw = '["https://a.blob.core.windows.net/c1/p1", "https://b.blob.core.windows.net/c2/p2"]'
        assert _ENV.parse_url_list_env(raw) == [
            "https://a.blob.core.windows.net/c1/p1",
            "https://b.blob.core.windows.net/c2/p2",
        ]

    def test_tolerates_outer_whitespace(self):
        raw = '  ["https://a.blob.core.windows.net/c/p"]  '
        assert _ENV.parse_url_list_env(raw) == ["https://a.blob.core.windows.net/c/p"]

    def test_tolerates_pretty_printed_json(self):
        raw = '[\n  "https://a.blob.core.windows.net/c/p",\n  "https://b.blob.core.windows.net/c/p"\n]'
        assert _ENV.parse_url_list_env(raw) == [
            "https://a.blob.core.windows.net/c/p",
            "https://b.blob.core.windows.net/c/p",
        ]

    def test_strips_whitespace_from_each_entry(self):
        raw = '["  https://a.blob.core.windows.net/c/p  "]'
        assert _ENV.parse_url_list_env(raw) == ["https://a.blob.core.windows.net/c/p"]

    def test_filters_empty_and_whitespace_entries_keeping_valid(self):
        raw = '["", "https://a.blob.core.windows.net/c/p", "  "]'
        assert _ENV.parse_url_list_env(raw) == ["https://a.blob.core.windows.net/c/p"]

    def test_filters_non_string_entries(self):
        raw = '[1, "https://a.blob.core.windows.net/c/p", null, true, {}]'
        assert _ENV.parse_url_list_env(raw) == ["https://a.blob.core.windows.net/c/p"]


class TestHasBlobUrls:
    def test_explicit_argument_takes_precedence_over_env(self, monkeypatch):
        monkeypatch.setenv("BLOB_URLS", '["https://a.blob.core.windows.net/c/p"]')
        assert _ENV.has_blob_urls("[]") is False
        assert _ENV.has_blob_urls("") is False

    def test_reads_blob_urls_env_when_no_argument(self, monkeypatch):
        monkeypatch.setenv("BLOB_URLS", '["https://a.blob.core.windows.net/c/p"]')
        assert _ENV.has_blob_urls() is True

    def test_returns_false_when_env_unset(self, monkeypatch):
        monkeypatch.delenv("BLOB_URLS", raising=False)
        assert _ENV.has_blob_urls() is False

    def test_returns_false_for_env_with_only_empty_entries(self, monkeypatch):
        monkeypatch.setenv("BLOB_URLS", '[""]')
        assert _ENV.has_blob_urls() is False

    def test_returns_false_for_pretty_printed_empty_env(self, monkeypatch):
        monkeypatch.setenv("BLOB_URLS", "[\n]")
        assert _ENV.has_blob_urls() is False

    def test_returns_true_for_mixed_valid_and_empty(self, monkeypatch):
        monkeypatch.setenv("BLOB_URLS", '["", "https://a.blob.core.windows.net/c/p"]')
        assert _ENV.has_blob_urls() is True


class TestDatasetSource:
    @pytest.fixture(autouse=True)
    def _clear(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for name in ("DATASET_DIR", "BLOB_URLS", "DATASET_REPO_ID"):
            monkeypatch.delenv(name, raising=False)

    def test_local_dataset_dir_wins(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("DATASET_DIR", "/mnt/datasets/so101/pick")
        monkeypatch.setenv("BLOB_URLS", '["https://a.blob.core.windows.net/c/p"]')
        assert _ENV.dataset_source() == "local"

    def test_blob_urls_select_blob(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("BLOB_URLS", '["https://a.blob.core.windows.net/c/p"]')
        assert _ENV.dataset_source() == "blob"

    def test_blank_dataset_dir_falls_through(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("DATASET_DIR", "  ")
        monkeypatch.setenv("BLOB_URLS", "[]")
        assert _ENV.dataset_source() == "hf"

    def test_defaults_to_hugging_face(self) -> None:
        assert _ENV.dataset_source() == "hf"
