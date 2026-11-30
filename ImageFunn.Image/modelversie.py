"""De versie (commit) van een Hugging Face-model die al op schijf staat, om dat model vast te zetten."""

from __future__ import annotations

from pathlib import Path

_revisies: dict[str, str | None] = {}


def revisie(repo: str) -> str | None:
    """
    De versie (commit) van een Hugging Face-model die al op schijf staat, om dat model vast te zetten: zonder
    vaste versie vraagt het laden steeds om de nieuwste, en verschijnt er online een nieuwe, dan wordt het hele model
    opnieuw gedownload (gebeurd met FLUX: ±22 GB, terwijl de vorige versie compleet op schijf stond; op deze pc kan
    Hugging Face zonder symbolische koppelingen niets hergebruiken). Staan er meerdere versies, dan de grootste (de
    meest complete). None = nog niets op schijf: dan de nieuwste, en die wordt gedownload.
    """
    if repo not in _revisies:
        from huggingface_hub import constants

        map_ = Path(constants.HF_HUB_CACHE) / f"models--{repo.replace('/', '--')}" / "snapshots"
        versies = [(sum(f.stat().st_size for f in v.rglob("*") if f.is_file()), v.name) for v in map_.glob("*") if v.is_dir()]
        _revisies[repo] = max(versies)[1] if versies else None
    return _revisies[repo]
