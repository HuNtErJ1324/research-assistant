"""embeddings.cpu_temperature / wait_until_cool: bulk embedding must not overheat the server (all-core
inference can drive a small machine into its thermal limit)."""

from __future__ import annotations

import pytest

from research_assist import embeddings


@pytest.fixture
def hwmon(tmp_path, monkeypatch):
    def make(name: str, milli: str, idx: int = 0):
        d = tmp_path / f"hwmon{idx}"
        d.mkdir()
        (d / "name").write_text(name + "\n")
        (d / "temp1_input").write_text(milli + "\n")
        return d

    monkeypatch.setattr(embeddings, "_HWMON", tmp_path)
    monkeypatch.setattr(embeddings, "_sensor", False)
    return make


def test_cpu_temperature_finds_the_cpu_sensor(hwmon):
    hwmon("nvme", "34850", 0)                       # a disk sensor first: ignored
    cpu = hwmon("k10temp", "51375", 1)
    assert embeddings.cpu_temperature() == pytest.approx(51.375)
    (cpu / "temp1_input").write_text("80000")
    assert embeddings.cpu_temperature() == 80.0     # re-read every time


def test_cpu_temperature_without_sensor(hwmon):
    hwmon("nvme", "34850")
    assert embeddings.cpu_temperature() is None
    embeddings.wait_until_cool()                    # no sensor: never waits


def test_wait_until_cool(monkeypatch):
    readings = iter([80.0, 74.0, 66.0, 61.0])
    sleeps: list[float] = []
    monkeypatch.setattr(embeddings, "cpu_temperature", lambda: next(readings))
    monkeypatch.setattr(embeddings, "_sleep", sleeps.append)
    embeddings.wait_until_cool()
    assert sleeps == [5.0, 5.0, 5.0]               # paused at 80 °C until under the resume point

    monkeypatch.setattr(embeddings, "cpu_temperature", lambda: 74.9)
    sleeps.clear()
    embeddings.wait_until_cool()
    assert sleeps == []                             # under the pause point: go on


def test_wait_until_cool_gives_up(monkeypatch):
    monkeypatch.setattr(embeddings, "cpu_temperature", lambda: 90.0)
    monkeypatch.setattr(embeddings, "_sleep", lambda s: None)
    with pytest.raises(embeddings.EmbeddingsUnavailable, match="stayed at 90 °C"):
        embeddings.wait_until_cool()
