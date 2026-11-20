from pathlib import Path
from typing import Any

import pytest

from mc_manager.errors import ValidationError
from mc_manager.services.artifacts import (
    ArtifactManager,
    latest_stable_paper_build,
    supported_paper_versions,
)


class FakeResponse:
    def __init__(self, payload: Any) -> None:
        self.payload = payload
        self.is_redirect = False

    def raise_for_status(self) -> None:
        return None

    def json(self) -> Any:
        return self.payload


def test_selects_latest_stable_paper_build(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = [
        {"id": 496, "channel": "STABLE", "downloads": {"server:default": {}}},
        {"id": 499, "channel": "EXPERIMENTAL", "downloads": {"server:default": {}}},
        {"id": 497, "channel": "STABLE", "downloads": {"server:default": {}}},
    ]
    monkeypatch.setattr("httpx.get", lambda *args, **kwargs: FakeResponse(payload))
    assert (
        latest_stable_paper_build("1.20.4", user_agent="test/1.0 (test@example.com)")
        == "497"
    )


def test_lists_supported_release_versions(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {
        "versions": {
            "26.1": ["26.1.2", "26.1-rc1"],
            "1.21": ["1.21.11", "1.21.11-pre1"],
            "1.6": ["1.6.4"],
        }
    }
    monkeypatch.setattr("httpx.get", lambda *args, **kwargs: FakeResponse(payload))

    assert supported_paper_versions("test/1.0 (test@example.com)") == [
        ("26.1.2", 25),
        ("1.21.11", 21),
    ]


def test_rejects_invalid_paper_version_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("httpx.get", lambda *args, **kwargs: FakeResponse({"versions": []}))

    with pytest.raises(ValidationError, match="返回格式无效"):
        supported_paper_versions("test/1.0 (test@example.com)")


def test_resolves_exact_stable_paper_build(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    payload = [
        {
            "id": 497,
            "channel": "STABLE",
            "downloads": {
                "server:default": {
                    "url": "https://fill-data.papermc.io/paper.jar",
                    "checksums": {"sha256": "a" * 64},
                }
            },
        }
    ]
    monkeypatch.setattr("httpx.get", lambda *args, **kwargs: FakeResponse(payload))
    manager = ArtifactManager(tmp_path, user_agent="test/1.0 (test@example.com)")
    artifact = manager.resolve_paper("1.20.4", "497")
    assert artifact.sha256 == "a" * 64
    assert artifact.url.startswith("https://fill-data.papermc.io/")


def test_rejects_unstable_paper_by_default(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    payload = [{"id": 1, "channel": "ALPHA", "downloads": {}}]
    monkeypatch.setattr("httpx.get", lambda *args, **kwargs: FakeResponse(payload))
    manager = ArtifactManager(tmp_path, user_agent="test/1.0 (test@example.com)")
    with pytest.raises(ValidationError, match="稳定版本"):
        manager.resolve_paper("1.21", "1")


def test_falls_back_to_compatible_patch_version_when_base_version_not_in_papermc(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    class StatusFakeResponse(FakeResponse):
        def __init__(self, payload: Any, status_code: int = 200) -> None:
            super().__init__(payload)
            self.status_code = status_code

    def fake_get(url: str, **_kwargs: Any) -> StatusFakeResponse:
        if url.endswith("/versions/26.1/builds"):
            return StatusFakeResponse({"error": "version_not_found"}, status_code=404)
        if url.endswith("/v3/projects/paper"):
            return StatusFakeResponse(
                {"versions": {"26.1": ["26.1.2", "26.1.1"]}}
            )
        if url.endswith("/versions/26.1.2/builds"):
            return StatusFakeResponse(
                [
                    {
                        "id": 74,
                        "channel": "STABLE",
                        "downloads": {
                            "server:default": {
                                "url": "https://fill-data.papermc.io/paper-26.1.2-74.jar",
                                "checksums": {"sha256": "b" * 64},
                            }
                        },
                    }
                ]
            )
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr("httpx.get", fake_get)
    user_agent = "test/1.0 (test@example.com)"
    assert latest_stable_paper_build("26.1", user_agent=user_agent) == "74"
    manager = ArtifactManager(tmp_path, user_agent=user_agent)
    artifact = manager.resolve_paper("26.1", "74")
    assert artifact.sha256 == "b" * 64
    assert artifact.url.endswith("/paper-26.1.2-74.jar")


def test_allow_unstable_matches_exact_version_before_patch_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    responses: dict[str, Any] = {
        "/versions/1.21.5/builds": [
            {"id": 114, "channel": "ALPHA", "downloads": {"server:default": {}}},
        ],
        "/v3/projects/paper": {"versions": {"1.21": ["1.21.11", "1.21.5"]}},
        "/versions/1.21.11/builds": [
            {"id": 132, "channel": "STABLE", "downloads": {"server:default": {}}},
        ],
        "/versions/1.20.4/builds": [
            {"id": 496, "channel": "STABLE", "downloads": {"server:default": {}}},
            {"id": 499, "channel": "EXPERIMENTAL", "downloads": {"server:default": {}}},
        ],
    }
    monkeypatch.setattr(
        "httpx.get",
        lambda url, **_kwargs: FakeResponse(
            next(v for k, v in responses.items() if url.endswith(k))
        ),
    )
    ua = "test/1.0 (test@example.com)"
    assert latest_stable_paper_build("1.21.5", user_agent=ua) == "132"
    assert latest_stable_paper_build("1.21.5", user_agent=ua, allow_unstable=True) == "114"
    assert latest_stable_paper_build("1.20.4", user_agent=ua, allow_unstable=True) == "496"


