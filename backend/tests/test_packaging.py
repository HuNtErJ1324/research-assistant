"""How the app is packaged: the Dockerfile bakes the model the app uses before its code (so an update doesn't
download it again) and references no image but its two bases (no extra registry lookups on each
`docker compose up`, which builds), and the first native model download stays quiet and inside the models dir."""

from __future__ import annotations

import os
import re
from pathlib import Path

import pytest

from research_assist import embeddings

DOCKERFILE = Path(__file__).resolve().parents[2] / "Dockerfile"


@pytest.fixture
def dockerfile() -> str:
    if not DOCKERFILE.is_file():
        pytest.skip("no Dockerfile next to backend/ (not a full checkout)")
    return DOCKERFILE.read_text(encoding="utf-8")


def test_baked_model_is_the_one_the_app_uses(dockerfile):
    assert re.search(r"^ARG EMBED_MODEL=(\S+)$", dockerfile, re.M).group(1) == embeddings.MODEL_NAME


def test_model_is_downloaded_before_the_code_is_copied(dockerfile):
    download = dockerfile.index("TextEmbedding(sys.argv[1], cache_dir=sys.argv[2])")
    code = dockerfile.index("COPY backend/ ./")
    assert dockerfile.index("--no-install-project") < download < code
    # Only the lockfile is copied before the download, and nothing after the code copy rewrites the model's
    # files (a chown there would copy the whole model into a new layer on every code change).
    assert re.findall(r"^COPY (?!--from)(.+)$", dockerfile[:download], re.M) == [
        "frontend/package.json frontend/package-lock.json ./", "frontend/ ./", "backend/pyproject.toml backend/uv.lock ./",
    ]
    assert "chown -R" not in dockerfile[code:]


def test_only_the_base_images_are_referenced(dockerfile):
    assert not re.search(r"^#\s*syntax=", dockerfile, re.M | re.I)
    stages = set(re.findall(r"^FROM \S+ AS (\S+)$", dockerfile, re.M | re.I))
    assert set(re.findall(r"^(?:COPY|RUN) .*--from=(\S+)", dockerfile, re.M | re.I)) <= stages
    assert re.findall(r"^FROM (\S+)", dockerfile, re.M) == ["node:22-slim", "python:3.13-slim"]


def test_model_download_is_quiet_and_stays_in_the_models_dir(monkeypatch, tmp_path):
    for name in ("HF_HUB_DISABLE_PROGRESS_BARS", "HF_HUB_VERBOSITY", "HF_HUB_DISABLE_SYMLINKS_WARNING", "HF_HOME"):
        monkeypatch.setenv(name, "x")       # recorded, so what the test sets is undone afterwards
        monkeypatch.delenv(name)
    embeddings._quiet_model_hub(tmp_path / "models")
    assert os.environ["HF_HUB_DISABLE_PROGRESS_BARS"] == "1" and os.environ["HF_HUB_VERBOSITY"] == "error"
    assert os.environ["HF_HOME"] == str(tmp_path / "models" / "huggingface")   # hf_xet's logs, not ~/.cache

    monkeypatch.setenv("HF_HOME", str(tmp_path / "mine"))                     # the user's own choice wins
    embeddings._quiet_model_hub(tmp_path / "models")
    assert os.environ["HF_HOME"] == str(tmp_path / "mine")
