"""
Haalt CyberRealistic XL (Cyberdelia, v10.0, fp16, 6,46 GB) binnen van Civitai. Civitai vraagt om een API-sleutel:
maak er een in je Civitai-account (Instellingen > API-sleutels) en zet hem in de omgevingsvariabele CIVITAI_TOKEN.
De sleutel gaat alleen in de Authorization-header naar civitai.com, nooit in een URL of een bestand.

Gebruik: .venv\\Scripts\\python.exe download_cyberrealistic.py
Hervat een afgebroken download (.part) en controleert aan het eind de SHA256 van Civitai. Het bestand komt in
D:\\AI\\civitai\\; de service gebruikt het pas nadat het model in service.py is toegevoegd.
"""

from __future__ import annotations

import hashlib
import os
import sys
from pathlib import Path

import requests

BESTAND = "CyberRealisticXLPlay_V10.0_FP16.safetensors"
URL = "https://civitai.com/api/download/models/2840768?fileId=2727591"
GROOTTE = int(6.46 * 1024**3)  # alleen voor de voortgang; de echte controle is de SHA256
SHA256_BEGIN = "FD5E870B5BBCE4BD"  # het begin van de SHA256 die Civitai voor dit bestand opgeeft
DOEL = Path(os.environ.get("IMAGEFUNN_CIVITAI_MAP", r"D:\AI\civitai"))


def sha256(pad: Path) -> str:
    h = hashlib.sha256()
    with pad.open("rb") as f:
        while blok := f.read(8 * 1024 * 1024):
            h.update(blok)
    return h.hexdigest().upper()


def main() -> int:
    token = os.environ.get("CIVITAI_TOKEN", "").strip()
    if not token:
        print("CIVITAI_TOKEN is niet gezet. Maak een API-sleutel op civitai.com (Instellingen > API-sleutels) en zet hem in "
              "de omgevingsvariabele CIVITAI_TOKEN (en start dit venster opnieuw).")
        return 2

    DOEL.mkdir(parents=True, exist_ok=True)
    klaar, deel = DOEL / BESTAND, DOEL / (BESTAND + ".part")
    if klaar.is_file():
        print("Staat al op schijf:", klaar)
        return 0

    start = deel.stat().st_size if deel.is_file() else 0
    headers = {"Authorization": f"Bearer {token}"}
    if start:
        headers["Range"] = f"bytes={start}-"
        print(f"Hervatten vanaf {start / 1024**3:.2f} GB")

    # requests stuurt de Authorization-header niet mee naar een andere host (de opslag waar Civitai naartoe doorverwijst).
    with requests.get(URL, headers=headers, stream=True, timeout=60, allow_redirects=True) as r:
        if r.status_code in (401, 403):
            print(f"Civitai weigert de sleutel (HTTP {r.status_code}). Controleer CIVITAI_TOKEN.")
            return 1
        if r.status_code == 416:  # bereik voorbij het eind: het .part-bestand is al compleet
            print("Het deelbestand is al compleet, controleren…")
        else:
            r.raise_for_status()
            if start and r.status_code != 206:  # de server hervat niet: opnieuw beginnen
                start = 0
                deel.unlink(missing_ok=True)
            gedaan = start
            with deel.open("ab" if start else "wb") as f:
                for blok in r.iter_content(8 * 1024 * 1024):
                    f.write(blok)
                    gedaan += len(blok)
                    print(f"\r{gedaan / 1024**3:.2f} / ±{GROOTTE / 1024**3:.2f} GB", end="", flush=True)
            print()

    print("SHA256 controleren…")
    hash_ = sha256(deel)
    if not hash_.startswith(SHA256_BEGIN):
        print(f"SHA256 klopt niet (kreeg {hash_[:16]}, verwacht {SHA256_BEGIN}). Het deelbestand blijft staan als {deel.name}.")
        return 1
    deel.rename(klaar)
    print("KLAAR", klaar)
    return 0


if __name__ == "__main__":
    sys.exit(main())
