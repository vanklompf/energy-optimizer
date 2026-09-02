from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from energy_optimizer.config import Settings
from energy_optimizer.provenance import runtime_provenance, source_digest
from energy_optimizer.web import create_app


def test_runtime_provenance_reads_build_and_deployment_environment(
    monkeypatch, settings: Settings
) -> None:
    values = {
        "EO_BUILD_GIT_COMMIT": "abc123",
        "EO_BUILD_GIT_DIRTY": "true",
        "EO_BUILD_SOURCE_DIGEST": "sha256:source",
        "EO_BUILD_TIMESTAMP": "2026-09-02T10:11:12Z",
        "EO_CONFIG_DIGEST": "sha256:config",
    }
    for key, value in values.items():
        monkeypatch.setenv(key, value)

    assert runtime_provenance() == {
        "git_commit": "abc123",
        "git_dirty": True,
        "source_digest": "sha256:source",
        "build_timestamp": "2026-09-02T10:11:12Z",
        "config_digest": "sha256:config",
    }

    with TestClient(create_app(settings, run_scheduler=False)) as client:
        assert client.get("/healthz").json()["provenance"] == runtime_provenance()
        assert client.get("/api/status").json()["provenance"] == runtime_provenance()


def test_source_digest_is_stable_and_honours_dockerignore(tmp_path: Path) -> None:
    (tmp_path / ".dockerignore").write_text("ignored/\n*.md\n!README.md\n")
    (tmp_path / "app.py").write_text("print('one')\n")
    (tmp_path / "README.md").write_text("included\n")
    (tmp_path / "notes.md").write_text("ignored\n")
    (tmp_path / "ignored").mkdir()
    (tmp_path / "ignored" / "large.bin").write_bytes(b"ignored")

    first = source_digest(tmp_path)
    (tmp_path / "notes.md").write_text("still ignored\n")
    assert source_digest(tmp_path) == first

    (tmp_path / "app.py").write_text("print('two')\n")
    assert source_digest(tmp_path) != first
