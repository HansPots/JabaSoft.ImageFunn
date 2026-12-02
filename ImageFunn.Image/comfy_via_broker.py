"""Wan 2.2 A14B via ComfyUI, met de broker als regelaar van de videokaart (zie Jabasoft.Broker ComfyBeheer en het plan
"ComfyUI via de broker"). Voor Film maken: de beeldservice houdt de regie (sleutelbeelden, doorlopend, stoppen,
samenvoegen); alleen het animeren van een scène gaat via de broker naar ComfyUI.

Zolang een film loopt, houdt de werkplaats van de broker ComfyUI geladen: anders zou ComfyUI per scène opnieuw
starten en de modellen laden (±1 minuut per scène). Opende de film de werkplaats zelf, dan sluit hij hem na afloop;
stond hij al open (de gebruiker werkte erin) of vroeg de gebruiker er intussen om, dan blijft hij open. Wordt hij
op dat moment al geopend, dan wacht de film daarop.
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from typing import Callable

BROKER = os.environ.get("IMAGEFUNN_BROKER", "http://localhost:5310")
MODEL = "comfy_a14b"
# Twee fasen per scène: fase 1 (expert hoge ruis) geeft een voorvertoning en de tussenstand, fase 2 (expert lage ruis)
# maakt vanaf die tussenstand precies dezelfde video af. Met eindbeeld de werkstromen van begin- naar eindbeeld.
WERKSTROOM = "wan22_a14b_i2v"
WERKSTROOM_EIND = "wan22_a14b_flf2v"
FPS = 16


def _vraag(pad: str, data: dict | None = None, methode: str | None = None, tijd: float = 30) -> dict:
    inhoud = json.dumps(data).encode("utf-8") if data is not None else None
    verzoek = urllib.request.Request(
        BROKER + pad,
        data=inhoud,
        method=methode or ("POST" if inhoud is not None else "GET"),
        headers={"Content-Type": "application/json"} if inhoud is not None else {},
    )
    try:
        with urllib.request.urlopen(verzoek, timeout=tijd) as antwoord:
            tekst = antwoord.read().decode("utf-8")
            return json.loads(tekst) if tekst else {}
    except urllib.error.HTTPError as fout:
        raise RuntimeError(f"De broker weigerde {pad}: {fout.read().decode('utf-8', 'replace')[:400]}") from fout
    except urllib.error.URLError as fout:
        raise RuntimeError(f"De broker is niet bereikbaar ({BROKER}): {fout.reason}") from fout


def open_werkplaats(meld: Callable[[str], None]) -> bool:
    """Zorgt dat ComfyUI geladen blijft voor de hele film. True als deze film de werkplaats zelf opende."""
    al_open = bool(_vraag("/api/comfy/status").get("werkplaatsOpen"))
    if al_open:
        return False
    meld("ComfyUI starten via de broker… (wacht zo nodig op de videokaart)")
    _vraag("/api/comfy/werkplaats/openen", {}, tijd=600)
    return True


def sluit_werkplaats() -> None:
    """Sluit de werkplaats die de film opende. Vroeg intussen ook de gebruiker erom, dan houdt de broker hem open."""
    try:
        _vraag("/api/comfy/werkplaats/sluiten?alleenEigen=true", {})
    except RuntimeError:
        pass  # de broker is weg: dan is ComfyUI ook al gestopt


def _taak(werkstroom: str, invoer: dict, onderdeel: str, meld: Callable[[str, float], None], gestopt: Callable[[], bool]) -> list[str]:
    """Laat één werkstroom draaien en geeft de uitvoerbestanden terug. Gooit een fout bij mislukken of stoppen."""
    taak = _vraag(
        "/api/comfy/taak",
        {"werkstroom": werkstroom, "invoer": invoer, "applicatie": "ImageFunn", "onderdeel": onderdeel},
    )
    tid = taak["id"]
    gemeld_stop = False
    while taak.get("status") not in ("klaar", "mislukt", "geannuleerd"):
        if gestopt() and not gemeld_stop:
            gemeld_stop = True
            try:
                _vraag(f"/api/comfy/taak/{tid}/annuleren", {})
            except RuntimeError:
                pass
        time.sleep(2)
        taak = _vraag(f"/api/comfy/taak/{tid}")
        meld(taak.get("stand") or "", float(taak.get("voortgang") or 0))

    if taak["status"] != "klaar":
        raise RuntimeError("Gestopt." if taak["status"] == "geannuleerd" else f"ComfyUI: {taak.get('fout') or 'mislukt'}")
    return list(taak.get("bestanden", []))


def _invoer(invoer: dict) -> tuple[str, dict]:
    """De werkstroom (met of zonder eindbeeld) en de invoer zonder lege velden, met maten in veelvouden van 16."""
    schoon = {k: v for k, v in invoer.items() if v is not None}
    schoon["breedte"] = int(schoon["breedte"]) // 16 * 16
    schoon["hoogte"] = int(schoon["hoogte"]) // 16 * 16
    return (WERKSTROOM_EIND if schoon.get("eindbeeld") else WERKSTROOM), schoon


def voorvertoning(invoer: dict, onderdeel: str, meld: Callable[[str, float], None], gestopt: Callable[[], bool]) -> tuple[str, str]:
    """
    Fase 1: (pad van de voorvertoning-MP4, pad van de tussenstand). invoer: bronbeeld, prompt, seconden, breedte,
    hoogte, seed, kwaliteit ("snel"/"goed") en eventueel eindbeeld. Dezelfde invoer gaat later naar maak_af.
    """
    werkstroom, schoon = _invoer(invoer)
    bestanden = _taak(werkstroom + "_fase1", schoon, onderdeel, meld, gestopt)
    mp4 = next((b for b in bestanden if b.lower().endswith(".mp4")), None)
    latent = next((b for b in bestanden if b.lower().endswith(".latent")), None)
    if mp4 is None or latent is None:
        raise RuntimeError("ComfyUI gaf geen voorvertoning of tussenstand terug.")
    return mp4, latent


def maak_af(invoer: dict, tussenstand: str, tussenbeelden: int, onderdeel: str, meld: Callable[[str, float], None],
            gestopt: Callable[[], bool]) -> str:
    """Fase 2: maakt de video af vanaf de tussenstand van fase 1 (met dezelfde invoer) en geeft het pad van de MP4."""
    werkstroom, schoon = _invoer(invoer)
    schoon.update(latent=tussenstand, tussenbeelden=tussenbeelden)
    bestanden = _taak(werkstroom + "_fase2", schoon, onderdeel, meld, gestopt)
    mp4 = next((b for b in bestanden if b.lower().endswith(".mp4")), None)
    if mp4 is None:
        raise RuntimeError("ComfyUI gaf geen video terug.")
    return mp4
