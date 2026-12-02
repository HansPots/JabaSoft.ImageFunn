"""De versie (commit) van een Hugging Face-model die al op schijf staat, om dat model vast te zetten."""

from __future__ import annotations

from pathlib import Path

_revisies: dict[str, str | None] = {}


_OFFLINE_TEKENS = (
    "offline mode", "hf_hub_offline", "local_files_only", "disk cache", "local cache",
    "cannot find the requested files", "outgoing traffic has been disabled",
)


def foutmelding(fout: BaseException) -> str:
    """
    De tekst van een fout voor de client. Is het model niet op schijf en staat downloaden uit (zie service.py), dan een
    duidelijke Nederlandse melding in plaats van de technische foutregel van Hugging Face.
    """
    tekst = str(fout)
    if any(teken in tekst.lower() for teken in _OFFLINE_TEKENS):
        return (
            "Dit model staat niet op schijf en downloaden is geblokkeerd. Haal het eerst binnen met het bijbehorende "
            "download_*.py-script (of zet IMAGEFUNN_DOWNLOADEN=1 voor de service). "
            f"Technisch: {tekst[:300]}"
        )
    return tekst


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
