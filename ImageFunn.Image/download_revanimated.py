"""
Haalt ReV Animated V2 Rebirth (Zovya, SD 1.5, ~2 GB fp16) binnen van Civitai. Vraagt om een API-sleutel:
maak er een in je Civitai-account (Instellingen > API-sleutels) en zet hem in de omgevingsvariabele CIVITAI_TOKEN.

Gebruik: .venv\Scripts\python.exe download_revanimated.py
Hervat een afgebroken download (.part). Het bestand komt in C:\Ai\civitai\.
"""

from __future__ import annotations

import os
from pathlib import Path

import requests

BESTAND = "revAnimated_V2_Rebirth_fp16.safetensors"
URL = "https://civitai.com/api/download/models/425083?fileId=349793"
# ReV Animated V2 Rebirth fp16 is ongeveer 2 GB (SD 1.5 checkpoint)
GROOTTE_GB = 2.0
DOEL = Path(os.environ.get("IMAGEFUNN_CIVITAI_MAP", r"C:\Ai\civitai"))


def main() -> int:
    token = os.environ.get("CIVITAI_TOKEN", "").strip()
    if not token:
        print("CIVITAI_TOKEN is niet gezet. Maak een API-sleutel op civitai.com "
              "(Instellingen > API-sleutels) en zet hem in de omgevingsvariabele CIVITAI_TOKEN.")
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

    with requests.get(URL, headers=headers, stream=True, timeout=60, allow_redirects=True) as r:
        if r.status_code in (401, 403):
            print(f"Civitai weigert de sleutel (HTTP {r.status_code}). Controleer CIVITAI_TOKEN.")
            return 1

        if r.status_code == 416:
            print("Het deelbestand is al compleet, controleren…")
        else:
            r.raise_for_status()
            if start and r.status_code != 206:
                start = 0
                deel.unlink(missing_ok=True)
            gedaan = start
            with deel.open("ab" if start else "wb") as f:
                for blok in r.iter_content(8 * 1024 * 1024):
                    f.write(blok)
                    gedaan += len(blok)
                    print(f"\r{gedaan / 1024**3:.2f} / ±{GROOTTE_GB:.2f} GB", end="", flush=True)
            print()

    deel.rename(klaar)
    print("KLAAR", klaar)
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(main())
