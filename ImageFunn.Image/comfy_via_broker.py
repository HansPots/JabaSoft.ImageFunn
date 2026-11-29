"""Wan 2.2 A14B via ComfyUI, met de broker als regelaar van de videokaart (zie Jabasoft.Broker ComfyBeheer en het plan
"ComfyUI via de broker"). Voor Film maken: de beeldservice houdt de regie (sleutelbeelden, doorlopend, stoppen,
samenvoegen); alleen het animeren van een scène gaat via de broker naar ComfyUI.

Zolang een film loopt, houdt de werkplaats van de broker ComfyUI geladen: anders zou ComfyUI per scène opnieuw
starten en de modellen laden (±1 minuut per scène). Opende de film de werkplaats zelf, dan sluit hij hem na afloop;
stond hij al open (de gebruiker werkte erin), dan blijft hij open.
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
WERKSTROOM = "wan22_a14b_i2v"
WERKSTROOM_EIND = "wan22_a14b_flf2v"  # van beginbeeld naar eindbeeld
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
    try:
        _vraag("/api/comfy/werkplaats/sluiten", {})
    except RuntimeError:
        pass  # de broker is weg: dan is ComfyUI ook al gestopt


def animeer(
    bronbeeld: str,
    prompt: str,
    seconden: float,
    breedte: int,
    hoogte: int,
    seed: int,
    onderdeel: str,
    meld: Callable[[str, float], None],
    gestopt: Callable[[], bool],
    tussenbeelden: int = 2,
    eindbeeld: str | None = None,
) -> str:
    """Laat één scène maken en geeft het pad van de MP4 (in de uitvoermap van ComfyUI). Gooit een fout bij mislukken.
    Met een eindbeeld eindigt de video op dat beeld (werkstroom begin- en eindbeeld)."""
    invoer = {
        "bronbeeld": bronbeeld,
        "prompt": prompt,
        "seconden": seconden,
        "breedte": breedte // 16 * 16,
        "hoogte": hoogte // 16 * 16,
        "seed": seed,
        "tussenbeelden": tussenbeelden,
    }
    if eindbeeld:
        invoer["eindbeeld"] = eindbeeld
    taak = _vraag(
        "/api/comfy/taak",
        {
            "werkstroom": WERKSTROOM_EIND if eindbeeld else WERKSTROOM,
            "invoer": invoer,
            "applicatie": "ImageFunn",
            "onderdeel": onderdeel,
        },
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
    mp4 = next((b for b in taak.get("bestanden", []) if b.lower().endswith(".mp4")), None)
    if mp4 is None:
        raise RuntimeError("ComfyUI gaf geen video terug.")
    return mp4
