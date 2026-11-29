"""
Lokale beeldservice voor ImageFunn - dezelfde rol als TabStudio.Audio voor
TabStudio: één achtergrondproces dat ImageFunn.App via HTTP aanroept, in
plaats van dat de WPF-app zelf met Python/CUDA moet omgaan.

Genereert een beeld uit tekst met FLUX.1-schnell (Apache 2.0, 4 stappen) in
4-bit, zodat het op een kaart van 12 GB past. Een taak kan een halve minuut
duren (de eerste keer langer: het model wordt dan gedownload en geladen),
dus de client start een taak en peilt de status - net als bij de
audio-service.

Bestanden blijven op schijf staan in uitvoer/<job_id>/ (beeld.png +
meta.json); de paden komen terug in de JSON, want client en service draaien
op dezelfde machine. Bij het opstarten worden de meta.json's teruggelezen,
zodat de galerij een herstart van de service overleeft.

Standaard RealVisXL; IMAGEFUNN_MODEL kiest een andere standaard ("juggernaut", "flux", "zimage" of "fluxdev"). Een opdracht kan
zelf een beeldmodel vragen (Opdracht.beeldmodel), ook FLUX.1-schnell: dan wisselt de service van model.

Starten (handmatig - ImageFunn.App doet dit zelf bij het opstarten):
    .venv\\Scripts\\python.exe -m uvicorn service:app --port 5330
"""

from __future__ import annotations

import json
import os
import random
import shutil
import sys
import threading
import time
import traceback
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field, field_validator

import comfy_via_broker
import service_modellen
import vergroten
import videomodellen

# Moet vóór de eerste torch-import staan: voorkomt dat het GPU-geheugen versnippert (FLUX liep daar op 12 GB tegenaan).
os.environ.setdefault("PYTORCH_CUDA_ALLOC_CONF", "expandable_segments:True")

sys.stdout.reconfigure(encoding="utf-8")
sys.stderr.reconfigure(encoding="utf-8")

app = FastAPI(title="ImageFunn Image Service")

# Waar beelden, video's en films komen. De Brug geeft zijn gegevensmap mee (IMAGEFUNN_UITVOER, standaard
# D:\JabasoftDeBrug\ImageFunn\uitvoer); zonder die variabele de map naast deze code, zoals voorheen.
UITVOER = Path(os.environ.get("IMAGEFUNN_UITVOER") or (Path(__file__).parent / "uitvoer"))
UITVOER.mkdir(parents=True, exist_ok=True)

# "realvis" (standaard): RealVisXL V5.0, een fotorealistische SDXL-variant. "juggernaut": JuggernautXL Ragnarok, ook fotorealistisch.
# "flux": FLUX.1-schnell (vraagt een Hugging Face-login). "zimage": Z-Image Turbo en "fluxdev": FLUX.1-dev, allebei als
# GGUF (zie service_modellen.py).
BEELDMODELLEN = ("realvis", "juggernaut", "flux", "zimage", "fluxdev")


def _beeldmodel(naam: str) -> str:
    """Een bekend beeldmodel; iets anders (zoals het vervallen "sdxl" uit oude instellingen) wordt RealVisXL."""
    naam = (naam or "").lower()
    return naam if naam in BEELDMODELLEN else "realvis"


MODEL_KEUZE = _beeldmodel(os.environ.get("IMAGEFUNN_MODEL", "realvis"))

# Juggernaut en RealVisXL zijn SDXL-modellen: dezelfde pijplijn, IP-Adapters en afmetingen, alleen met een ander
# beeldnetwerk (UNet). FLUX is een eigen pijplijn: snel (4 stappen), maar zonder IP-Adapter en zonder bijsturen.
# Welk model er draait kan per opdracht wisselen (Opdracht.beeldmodel); MODEL_KEUZE is alleen de standaard.
SDXL_MODELLEN = ("juggernaut", "realvis")


def _guidance(model: str) -> float:
    """Guidance: Juggernaut en RealVisXL werken het best rond 5."""
    return 5.0


def _model_args(model: str) -> tuple[int, int, dict[str, Any]]:
    """(standaard aantal stappen, rekenblok in pixels, extra argumenten) voor een model dat geen SDXL is."""
    if model == "flux":
        return 4, 16, dict(guidance_scale=0.0, max_sequence_length=256)
    inst = service_modellen.INSTELLINGEN[model]
    return inst["stappen"], inst["blok"], dict(guidance_scale=inst["guidance"])

# Na zoveel seconden zonder opdracht laat de service zijn modellen los en STOPT hij zichzelf. Alleen het videokaartgeheugen
# laat zich in het proces vrijgeven; het werkgeheugen (RAM, 11 tot 17 GB) houden PyTorch en de CUDA-stuurprogramma's vast
# tot het proces eindigt (gemeten: geen enkel Python-object leeft nog, het RAM blijft toch staan). ImageFunn start de
# service bij de volgende opdracht vanzelf weer. Standaard na 1 minuut (was 5). 0 = nooit stoppen.
ONTLAAD_NA = int(os.environ.get("IMAGEFUNN_ONTLAAD_NA", "60"))

# Het omgezette Juggernaut-netwerk, zodat de omzetting (±1 minuut) maar één keer nodig is.
JUGGERNAUT_CACHE = Path(__file__).parent / "modellen" / "juggernaut_unet_fp16.safetensors"

# De versie van deze code: het tijdstip waarop service.py voor het laatst gewijzigd is. ImageFunn.App vergelijkt dit
# met het bestand op schijf en start de service opnieuw als er een nieuwere versie ligt dan die draait.
VERSIE = int(max(Path(m).stat().st_mtime for m in (__file__, videomodellen.__file__, service_modellen.__file__, vergroten.__file__,
                                                   comfy_via_broker.__file__)))

Status = Literal["wachtend", "bezig", "klaar", "mislukt"]


class CastItem(BaseModel):
    """Een speler of een plek met een eigen referentiebeeld, dat de sleutelbeelden op elkaar laat lijken."""

    naam: str = ""
    soort: Literal["speler", "plek", "voorwerp"] = "speler"
    beeld: str = ""  # Engelse omschrijving om het referentiebeeld van te maken
    referentie: str | None = None  # het gemaakte referentiebeeld (png)
    opnieuw: bool = False


class Scene(BaseModel):
    """Eén scène van een film: een stuk van enkele seconden met een eigen sleutelbeeld en beweging."""

    titel: str = ""
    gebeurt: str = ""
    beeld: str = ""  # Engelse omschrijving van het eerste beeld (voor het sleutelbeeld)
    beweging: str = ""  # Engelse omschrijving van wat er beweegt en hoe de camera staat
    seconden: int = Field(4, ge=2, le=6)
    bestand: str | None = None  # al gemaakte scène (mp4): wordt hergebruikt, niet opnieuw gemaakt
    status: str = "wachtend"  # wachtend | bezig | klaar | mislukt
    seed: int | None = None
    voortgang: float = 0.0  # 0..1, alleen tijdens het animeren van deze scène
    opnieuw: bool = False  # bij soort "sleutelbeelden": dit sleutelbeeld opnieuw maken
    # Referentiebeelden uit de cast (de app zet hier de paden in):
    speler_refs: list[str] = Field(default_factory=list)
    plek_ref: str | None = None
    voorwerp_ref: str | None = None
    sleutel: str | None = None  # het sleutelbeeld (png) waarmee deze scène begint


class Opdracht(BaseModel):
    prompt: str = ""
    negatief: str = ""
    breedte: int = Field(1024, ge=256, le=2048)
    hoogte: int = Field(1024, ge=256, le=2048)
    stappen: int | None = None
    seed: int | None = None
    # "video": het beeld in bron_beeld laten bewegen (beeld naar video); zonder bron_beeld wordt het tekst naar video.
    soort: Literal["beeld", "video", "film", "sleutelbeelden", "cast"] = "beeld"
    bron_beeld: str | None = None
    frames: int = Field(97, ge=9, le=161)
    # Welk videomodel (sleutel uit videomodellen.MODELLEN). Geldt voor soort "video" en "film".
    videomodel: str = videomodellen.STANDAARD
    # Alleen bij comfy_a14b: tussenbeelden (RIFE) maal dit aantal; 1 = geen, 2 = 32 beelden per seconde.
    tussenbeelden: int = Field(2, ge=1, le=4)
    # Alleen bij comfy_a14b in de modus "sleutelbeelden": elke scène loopt van zijn eigen sleutelbeeld naar dat van de
    # volgende scène (begin- en eindbeeld), zodat de scènes op elkaar aansluiten. De laatste scène heeft geen eindbeeld.
    naar_volgend: bool = True
    # Welk beeldmodel: "juggernaut", "realvis", "flux", "zimage" of "fluxdev"; leeg = de standaard van de service.
    # Bijsturen kan niet met FLUX.1-schnell (valt terug op RealVisXL); de cast-gelijkenis (IP-Adapter) werkt alleen met SDXL.
    beeldmodel: str = ""
    # Alleen bij soort "film":
    scenes: list[Scene] = Field(default_factory=list)
    modus: Literal["doorlopend", "sleutelbeelden"] = "sleutelbeelden"
    overgang: Literal["hard", "zacht"] = "zacht"
    stijl: str = ""
    # Voor dezelfde personages in alle sleutelbeelden (IP-Adapter):
    referentie: str | None = None  # eigen voorbeeldbeeld
    eerste_als_referentie: bool = False  # of anders: het sleutelbeeld van scène 1
    referentie_sterkte: float = Field(0.45, ge=0.0, le=1.0)
    cast: list[CastItem] = Field(default_factory=list)
    speler_sterkte: float = Field(0.5, ge=0.0, le=1.0)
    plek_sterkte: float = Field(0.4, ge=0.0, le=1.0)
    voorwerp_sterkte: float = Field(0.35, ge=0.0, le=1.0)
    # Bijsturen van een bestaand beeld (soort "beeld" met bron_beeld): masker = wit is het gebied dat mag veranderen;
    # zonder masker verandert het hele beeld, zoveel als sterkte toelaat.
    masker: str | None = None
    sterkte: float = Field(0.5, ge=0.05, le=1.0)
    # Soort "beeld" met bron_beeld en vergroot: het beeld 2× vergroten (Real-ESRGAN, zie vergroten.py) i.p.v. bijsturen.
    vergroot: bool = False

    # Oude verhalen en instellingen kunnen een vervallen model noemen (SDXL-basis, SANA, Kandinsky): dan de standaard.
    @field_validator("beeldmodel")
    @classmethod
    def _bekend_beeldmodel(cls, waarde: str) -> str:
        return _beeldmodel(waarde) if waarde else ""

    @field_validator("videomodel")
    @classmethod
    def _bekend_videomodel(cls, waarde: str) -> str:
        # comfy_a14b: Wan 2.2 A14B via ComfyUI en de broker (alleen bij Film maken; zie comfy_via_broker).
        return waarde if waarde in videomodellen.MODELLEN or waarde == comfy_via_broker.MODEL else videomodellen.STANDAARD


class Taak:
    def __init__(self, job_id: str, opdracht: Opdracht):
        self.job_id = job_id
        self.prompt = opdracht.prompt
        self.opdracht = opdracht
        self.gemaakt_op = datetime.now(timezone.utc).isoformat()
        self.status: Status = "wachtend"
        self.stap = "In de wachtrij"
        self.voortgang = 0.0
        self.bestand: str | None = None
        self.seed: int | None = None
        self.foutmelding: str | None = None
        self.stop = False
        # Bij een film: sleutelbeelden | model | scenes | samenvoegen | klaar
        self.fase = ""
        # Voorproefje tijdens het maken van een video: het middelste beeld zoals het er op dit moment uitziet.
        self.voorproef: str | None = None
        self.voorproef_nr = 0

    def als_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "prompt": self.prompt,
            "gemaakt_op": self.gemaakt_op,
            "status": self.status,
            "stap": self.stap,
            "voortgang": self.voortgang,
            "bestand": self.bestand,
            "breedte": self.opdracht.breedte,
            "hoogte": self.opdracht.hoogte,
            "stappen": self.opdracht.stappen,
            "soort": self.opdracht.soort,
            "bron_beeld": self.opdracht.bron_beeld,
            "frames": self.opdracht.frames,
            "videomodel": self.opdracht.videomodel,
            "beeldmodel": self.opdracht.beeldmodel,
            "seed": self.seed,
            "scenes": [sc.model_dump() for sc in self.opdracht.scenes],
            "modus": self.opdracht.modus,
            "overgang": self.opdracht.overgang,
            "stijl": self.opdracht.stijl,
            "cast": [c.model_dump() for c in self.opdracht.cast],
            "fase": self.fase,
            "voorproef": self.voorproef,
            "voorproef_nr": self.voorproef_nr,
            "foutmelding": self.foutmelding,
        }


TAKEN: dict[str, Taak] = {}
_wachtrij_slot = threading.Lock()  # één beeld tegelijk: de GPU is maar één keer aanwezig
_pipe = None
_pipe_model = ""  # welk beeldmodel er in _pipe staat
_vraag_model = ""  # welk beeldmodel de lopende opdracht wil (de service draait één opdracht tegelijk)
_video_pipe = None  # tekst naar video (de pijplijn van het gekozen videomodel, zie videomodellen.py)
_video_i2v = None  # beeld naar video, deelt de onderdelen van _video_pipe
_video_model = ""  # welk videomodel er in _video_pipe staat (sleutel uit videomodellen.MODELLEN)
REALVIS_ID = "SG161222/RealVisXL_V5.0"
_ip_beschikbaar = False  # is de IP-Adapter (voorbeeldbeeld voor dezelfde personages) bij SDXL geladen?
_pipe_slot = threading.Lock()


def _lmstudio_modelmap() -> Path:
    """De modelmap van LM Studio: 'downloadsFolder' uit ~/.lmstudio/settings.json (die kun je in LM Studio
    verzetten, bijv. naar D:\\Jabasoft\\modellen\\lmstudio), anders de standaardplek ~/.lmstudio/models."""
    standaard = Path.home() / ".lmstudio" / "models"
    try:
        instellingen = json.loads((Path.home() / ".lmstudio" / "settings.json").read_text(encoding="utf-8"))
        map_ = instellingen.get("downloadsFolder")
        if map_ and Path(map_).is_dir():
            return Path(map_)
    except (OSError, ValueError):
        pass
    return standaard


def _zoek_juggernaut_gguf() -> Path | None:
    """Het GGUF-bestand van Juggernaut: via IMAGEFUNN_JUGGERNAUT_GGUF, anders in de modelmap van LM Studio."""
    eigen = os.environ.get("IMAGEFUNN_JUGGERNAUT_GGUF")
    if eigen and Path(eigen).is_file():
        return Path(eigen)
    for map_ in dict.fromkeys((_lmstudio_modelmap(), Path.home() / ".lmstudio" / "models")):
        for pad in map_.glob("**/juggernautXL*.gguf"):
            return pad
    return None


def _laad_juggernaut_unet(meld):
    """
    Geeft het Juggernaut-netwerk (UNet) als fp16, of None als het bestand er niet is.

    Het GGUF-bestand (uit LM Studio's modelmap) bevat alleen dit netwerk, gekwantiseerd. Diffusers kan dat niet
    rechtstreeks lezen: we ontkwantiseren het zelf, zetten de namen om naar het formaat van diffusers en bewaren
    het resultaat als gewoon bestand (±5 GB), zodat de volgende keer laden in seconden gaat.
    """
    import torch
    from diffusers import UNet2DConditionModel

    # Juggernaut heeft dezelfde opbouw als elk SDXL-netwerk; de beschrijving daarvan komt uit RealVisXL (al aanwezig).
    config = UNet2DConditionModel.load_config(REALVIS_ID, subfolder="unet", revision=videomodellen.revisie(REALVIS_ID))

    def lege_unet():
        # In fp16 opbouwen: het standaardtype fp32 zou eerst 10 GB RAM vragen.
        oud = torch.get_default_dtype()
        torch.set_default_dtype(torch.float16)
        try:
            return UNet2DConditionModel.from_config(config)
        finally:
            torch.set_default_dtype(oud)

    if JUGGERNAUT_CACHE.is_file():
        from safetensors.torch import load_file

        unet = lege_unet()
        unet.load_state_dict(load_file(str(JUGGERNAUT_CACHE)), strict=True)
        return unet

    gguf_pad = _zoek_juggernaut_gguf()
    if gguf_pad is None:
        return None

    meld("Juggernaut XL voor het eerst omzetten (±1 minuut, eenmalig)…")
    import gguf
    import numpy as np
    from diffusers.loaders.single_file_utils import convert_ldm_unet_checkpoint
    from gguf.quants import dequantize
    from safetensors.torch import save_file

    plat = (gguf.GGMLQuantizationType.F16, gguf.GGMLQuantizationType.F32)
    ldm: dict[str, Any] = {}
    for tensor in gguf.GGUFReader(str(gguf_pad)).tensors:
        waarden = tensor.data if tensor.tensor_type in plat else dequantize(tensor.data, tensor.tensor_type)
        ldm["model.diffusion_model." + tensor.name] = (
            torch.from_numpy(np.array(waarden, dtype=np.float32)).reshape(tuple(reversed(tensor.shape.tolist()))).to(torch.float16)
        )

    omgezet = convert_ldm_unet_checkpoint(ldm, config)
    unet = lege_unet()
    doel = unet.state_dict()
    for naam in list(omgezet):
        # Gekwantiseerde gewichten zijn plat opgeslagen; terug naar hun echte vorm.
        if naam in doel and omgezet[naam].shape != doel[naam].shape and omgezet[naam].numel() == doel[naam].numel():
            omgezet[naam] = omgezet[naam].reshape(doel[naam].shape)
    unet.load_state_dict(omgezet, strict=True)

    JUGGERNAUT_CACHE.parent.mkdir(parents=True, exist_ok=True)
    save_file({naam: waarde.contiguous() for naam, waarde in unet.state_dict().items()}, str(JUGGERNAUT_CACHE))
    return unet


def _laad_pijplijn(meld):
    """Laadt het model één keer; daarna blijft het in het geheugen."""
    global _pipe, _pipe_model, _ip_beschikbaar
    with _pipe_slot:
        gevraagd = _vraag_model or MODEL_KEUZE
        if _pipe is not None:
            if _pipe_model == gevraagd:
                return _pipe
            meld("Ander beeldmodel: het huidige wordt losgelaten…")
            _geef_beeld_vrij()
        _geef_video_vrij()

        import torch

        if not torch.cuda.is_available():
            raise RuntimeError("Geen CUDA-GPU gevonden - installeer PyTorch met CUDA (zie requirements.txt).")

        if gevraagd in SDXL_MODELLEN:
            from diffusers import StableDiffusionXLPipeline

            # Juggernaut is alleen een eigen beeldnetwerk (UNet); tekstencoders en VAE komen van RealVisXL.
            sdxl = REALVIS_ID
            extra: dict[str, Any] = {}
            if gevraagd == "juggernaut":
                meld("Beeldmodel laden (Juggernaut XL)…")
                try:
                    unet = _laad_juggernaut_unet(meld)
                except Exception:  # noqa: BLE001 - lukt het niet, dan werkt RealVisXL nog steeds
                    traceback.print_exc()
                    unet = None
                if unet is not None:
                    extra["unet"] = unet
                else:
                    meld("Juggernaut niet beschikbaar - RealVisXL wordt gebruikt…")
            else:
                meld("Beeldmodel laden (RealVisXL)…")
            try:
                # Met IP-Adapter: een voorbeeldbeeld waar nieuwe beelden op lijken (dezelfde robot in elke scène).
                from transformers import CLIPVisionModelWithProjection

                encoder = CLIPVisionModelWithProjection.from_pretrained(
                    "h94/IP-Adapter", subfolder="models/image_encoder", torch_dtype=torch.float16,
                    revision=videomodellen.revisie("h94/IP-Adapter"),
                )
                pipe = StableDiffusionXLPipeline.from_pretrained(
                    sdxl, torch_dtype=torch.float16, variant="fp16", image_encoder=encoder,
                    revision=videomodellen.revisie(sdxl), **extra
                )
                gewicht = "ip-adapter-plus_sdxl_vit-h.safetensors"
                # Drie keer dezelfde adapter: de eerste volgt een speler, de tweede een plek, de derde een voorwerp (eigen sterkte per adapter).
                pipe.load_ip_adapter("h94/IP-Adapter", subfolder="sdxl_models", weight_name=[gewicht, gewicht, gewicht],
                                     revision=videomodellen.revisie("h94/IP-Adapter"))
                _ip_beschikbaar = True
            except Exception:  # noqa: BLE001 - zonder adapter werkt SDXL gewoon, alleen zonder voorbeeldbeeld
                traceback.print_exc()
                _ip_beschikbaar = False
                pipe = StableDiffusionXLPipeline.from_pretrained(
                    sdxl, torch_dtype=torch.float16, variant="fp16", revision=videomodellen.revisie(sdxl), **extra
                )
            # De sampler die bij Juggernaut en RealVisXL hoort (DPM++ 2M SDE met Karras-sigma's).
            from diffusers import DPMSolverMultistepScheduler

            pipe.scheduler = DPMSolverMultistepScheduler.from_config(
                pipe.scheduler.config, use_karras_sigmas=True, algorithm_type="sde-dpmsolver++"
            )
            pipe.enable_model_cpu_offload()
        elif gevraagd in service_modellen.LADERS:
            pipe = service_modellen.LADERS[gevraagd](meld, videomodellen.revisie)
        else:
            from diffusers import BitsAndBytesConfig as DiffusersBnb
            from diffusers import FluxPipeline, FluxTransformer2DModel
            from transformers import BitsAndBytesConfig as TransformersBnb
            from transformers import T5EncoderModel

            repo = "black-forest-labs/FLUX.1-schnell"
            vast = videomodellen.revisie(repo)  # de versie op schijf, zie videomodellen.revisie
            meld("Beeldmodel laden (FLUX.1-schnell)…")
            transformer = FluxTransformer2DModel.from_pretrained(
                repo,
                subfolder="transformer",
                quantization_config=DiffusersBnb(
                    load_in_4bit=True, bnb_4bit_quant_type="nf4", bnb_4bit_compute_dtype=torch.bfloat16
                ),
                torch_dtype=torch.bfloat16,
                revision=vast,
            )
            # T5 in 4-bit (niet 8-bit): een 8-bit model kan niet terug naar de CPU, bleef dan naast het
            # beeldnetwerk op de GPU staan en samen pasten die niet op 12 GB. 4-bit wisselt wel netjes.
            t5 = T5EncoderModel.from_pretrained(
                repo,
                subfolder="text_encoder_2",
                quantization_config=TransformersBnb(
                    load_in_4bit=True, bnb_4bit_quant_type="nf4", bnb_4bit_compute_dtype=torch.bfloat16
                ),
                torch_dtype=torch.bfloat16,
                revision=vast,
            )
            pipe = FluxPipeline.from_pretrained(
                repo, transformer=transformer, text_encoder_2=t5, torch_dtype=torch.bfloat16, revision=vast
            )
            pipe.enable_model_cpu_offload()

        pipe.set_progress_bar_config(disable=True)
        _pipe = pipe
        _pipe_model = gevraagd
        return pipe


def _draai_beeld(taak: Taak) -> None:
    with _wachtrij_slot:
        taak.status = "bezig"
        try:
            import torch

            def meld(tekst: str) -> None:
                taak.stap = tekst

            pipe = _laad_pijplijn(meld)
            o = taak.opdracht
            flux = _pipe_model not in SDXL_MODELLEN
            # FLUX en Z-Image rekenen in blokken van 16 pixels, SDXL van 8.
            standaard, blok, extra = _model_args(_pipe_model) if flux else (30, 8, {})
            stappen = o.stappen or standaard
            breedte, hoogte = o.breedte // blok * blok, o.hoogte // blok * blok
            seed = o.seed if o.seed is not None else random.randint(0, 2**31 - 1)
            taak.seed = seed

            def stap_klaar(pipe_, i, _t, kwargs):
                if taak.stop:
                    pipe_._interrupt = True
                taak.voortgang = (i + 1) / stappen
                taak.stap = f"Genereren: stap {i + 1} van {stappen}"
                return kwargs

            args: dict[str, Any] = dict(
                prompt=o.prompt,
                width=breedte,
                height=hoogte,
                num_inference_steps=stappen,
                generator=torch.Generator("cpu").manual_seed(seed),
                callback_on_step_end=stap_klaar,
            )
            if flux:
                args.update(extra)
            else:
                args.update(guidance_scale=_guidance(_pipe_model), negative_prompt=o.negatief or None)
                args.update(_ip_args(pipe))

            taak.stap = "Genereren…"
            beeld = pipe(**args).images[0]
            if taak.stop:
                raise _Gestopt()

            map_ = UITVOER / taak.job_id
            map_.mkdir(parents=True, exist_ok=True)
            pad = map_ / "beeld.png"
            beeld.save(pad)
            taak.bestand = str(pad)
            taak.voortgang = 1.0
            taak.stap = "Klaar"
            taak.status = "klaar"
            (map_ / "meta.json").write_text(json.dumps(taak.als_dict(), ensure_ascii=False), encoding="utf-8")
        except _Gestopt:
            _zet_gestopt(taak)
        except Exception as fout:  # noqa: BLE001 - alles hoort als melding bij de client te komen
            traceback.print_exc()
            taak.status = "mislukt"
            taak.foutmelding = str(fout)
            taak.stap = "Mislukt"


def _geef_video_vrij() -> None:
    """Eén model tegelijk in het geheugen: de GPU en het RAM zijn niet groot genoeg voor beide."""
    global _video_pipe, _video_i2v, _video_model
    if _video_pipe is not None:
        import gc

        import torch

        _video_pipe = None
        _video_i2v = None
        _video_model = ""
        gc.collect()
        torch.cuda.empty_cache()


_bewerk_pijplijnen: dict[str, Any] = {}  # beeld naar beeld en inpainting, delen de onderdelen van _pipe


def _geef_beeld_vrij() -> None:
    global _pipe, _pipe_model
    _pipe_model = ""
    _bewerk_pijplijnen.clear()
    if _pipe is not None:
        import gc

        import torch

        _pipe = None
        gc.collect()
        torch.cuda.empty_cache()


def _laad_videopijplijn(meld, vanaf_beeld: bool, model: str = videomodellen.STANDAARD):
    """
    Het gekozen videomodel (zie videomodellen.py). Eén keer laden, daarna blijft het in het geheugen; tekst naar video en
    beeld naar video delen dezelfde onderdelen (from_pipe), dus het model staat maar één keer in het geheugen.
    Wordt een ander videomodel gevraagd, dan wordt het huidige eerst losgelaten: twee samen passen niet.
    """
    global _video_pipe, _video_i2v, _video_model
    with _pipe_slot:
        if _video_pipe is not None and _video_model != model:
            _geef_video_vrij()
        if _video_pipe is None:
            import torch

            vm = videomodellen.kies(model)
            if not torch.cuda.is_available():
                raise RuntimeError("Geen CUDA-GPU gevonden - installeer PyTorch met CUDA (zie requirements.txt).")

            _geef_beeld_vrij()
            _video_pipe = vm.laad(meld)
            _video_model = model
        return _laad_i2v() if vanaf_beeld else _video_pipe


def _laad_i2v():
    global _video_i2v
    if _video_i2v is None:
        _video_i2v = videomodellen.kies(_video_model).i2v(_video_pipe)
        _video_i2v.set_progress_bar_config(disable=True)
    return _video_i2v


def _draai_bewerk(taak: Taak) -> None:
    """
    Een bestaand beeld bijsturen. Zonder masker is dat beeld naar beeld: het beeld wordt deels opnieuw opgebouwd, zoveel
    als "sterkte" toelaat (laag = de indeling blijft, hoog = meer vrijheid). Met een masker is het inpainting: alleen het
    witte gebied wordt opnieuw gemaakt, de rest blijft zoals het was.
    """
    global _vraag_model
    with _wachtrij_slot:
        taak.status = "bezig"
        try:
            import torch
            from diffusers import StableDiffusionXLImg2ImgPipeline, StableDiffusionXLInpaintPipeline
            from PIL import Image

            o = taak.opdracht
            # Bijsturen kan met SDXL, Z-Image en FLUX.1-dev; is FLUX.1-schnell gevraagd (of de standaard), dan RealVisXL.
            if (_vraag_model or MODEL_KEUZE) == "flux":
                _vraag_model = "realvis"
            if not _bestaat_pad(o.bron_beeld):
                raise RuntimeError("Het beeld om bij te sturen is niet gevonden.")

            basis = _laad_pijplijn(lambda t: setattr(taak, "stap", t))

            sdxl = _pipe_model in SDXL_MODELLEN
            standaard, blok, extra = (30, 8, {}) if sdxl else _model_args(_pipe_model)

            # Het formaat blijft zoals het was (veelvoud van het rekenblok), met een bovengrens van ongeveer 1,3 megapixel.
            bron = Image.open(o.bron_beeld).convert("RGB")
            k = min(1.0, (1_300_000 / (bron.width * bron.height)) ** 0.5)
            breedte, hoogte = max(64, round(bron.width * k / blok) * blok), max(64, round(bron.height * k / blok) * blok)
            bron = bron.resize((breedte, hoogte), Image.LANCZOS)

            masker = None
            if _bestaat_pad(o.masker):
                masker = Image.open(o.masker).convert("L").resize((breedte, hoogte), Image.LANCZOS)
                masker = masker.point(lambda v: 255 if v > 127 else 0)

            soort = "inpaint" if masker is not None else "i2i"
            if soort not in _bewerk_pijplijnen:
                if sdxl:
                    klasse = StableDiffusionXLInpaintPipeline if masker is not None else StableDiffusionXLImg2ImgPipeline
                    _bewerk_pijplijnen[soort] = klasse.from_pipe(basis, dtype=torch.float16)
                else:
                    _bewerk_pijplijnen[soort] = service_modellen.bewerk_pijplijn(_pipe_model, basis, masker is not None)
                _bewerk_pijplijnen[soort].set_progress_bar_config(disable=True)
            pijplijn = _bewerk_pijplijnen[soort]

            stappen = o.stappen or standaard
            totaal = max(1, int(stappen * o.sterkte))
            seed = o.seed if o.seed is not None else random.randint(0, 2**31 - 1)
            taak.seed = seed

            def stap_klaar(pipe_, i, _t, kwargs):
                if taak.stop:
                    pipe_._interrupt = True
                taak.voortgang = min(1.0, (i + 1) / totaal)
                taak.stap = f"Bijsturen: stap {i + 1} van {totaal}"
                return kwargs

            args: dict[str, Any] = dict(
                prompt=o.prompt,
                image=bron,
                strength=o.sterkte,
                num_inference_steps=stappen,
                generator=torch.Generator("cpu").manual_seed(seed),
                callback_on_step_end=stap_klaar,
            )
            if sdxl:
                args.update(negative_prompt=o.negatief or None, guidance_scale=_guidance(_pipe_model))
                args.update(_ip_args(pijplijn))
            else:
                args.update(extra, width=breedte, height=hoogte)
            if masker is not None:
                args.update(mask_image=masker, width=breedte, height=hoogte)
                # padding_mask_crop: alleen rond het gebied wordt op volle resolutie gewerkt, wat de details beter maakt.
                if _pipe_model != "zimage":
                    args.update(padding_mask_crop=32)

            taak.stap = "Bijsturen…"
            beeld = pijplijn(**args).images[0]
            if taak.stop:
                raise _Gestopt()

            map_ = UITVOER / taak.job_id
            map_.mkdir(parents=True, exist_ok=True)
            pad = map_ / "beeld.png"
            beeld.save(pad)
            taak.bestand = str(pad)
            taak.voortgang = 1.0
            taak.stap = "Klaar"
            taak.status = "klaar"
            (map_ / "meta.json").write_text(json.dumps(taak.als_dict(), ensure_ascii=False), encoding="utf-8")
        except _Gestopt:
            _zet_gestopt(taak)
        except Exception as fout:  # noqa: BLE001 - alles hoort als melding bij de client te komen
            traceback.print_exc()
            taak.status = "mislukt"
            taak.foutmelding = str(fout)
            taak.stap = "Mislukt"


def _maak_voorproef(pipe, latents, taak: Taak, map_: Path) -> None:
    """
    Decodeert het middelste beeld uit de tussenstand van het maken en zet het als voorproefje klaar voor de app
    (alleen voor videomodellen met `voorproef=True`, nu Wan).
    Draait op de CPU in een eigen draadje, zodat de GPU doorwerkt; het videonetwerk zelf wordt hier niet gebruikt.
    Mislukt het, dan blijft het voorproefje gewoon weg en gaat het maken gewoon door.
    """
    import torch
    from PIL import Image

    try:
        with torch.no_grad():
            vae = getattr(taak, "_vae_kopie", None)
            if vae is None:
                # Een eigen kopie van de VAE op de CPU (float32): de echte staat soms op de GPU en wordt door de offload-haken
                # heen en weer gezet, en de GPU zit vol met het videonetwerk.
                orig = pipe.vae
                vae = type(orig).from_config(orig.config)
                vae.load_state_dict({k: v.detach().cpu().float() for k, v in orig.state_dict().items()})
                vae = vae.to(torch.float32).eval()
                if hasattr(vae, "enable_tiling"):
                    vae.enable_tiling()
                taak._vae_kopie = vae
            z = vae.config.z_dim
            gemiddeld = torch.tensor(vae.config.latents_mean).view(1, z, 1, 1, 1)
            spreiding = 1.0 / torch.tensor(vae.config.latents_std).view(1, z, 1, 1, 1)
            lat = latents / spreiding + gemiddeld
            t = lat.shape[2] // 2
            # _decode en niet decode: decode vuurt de offload-haak af, die dan het videonetwerk van de GPU haalt midden in het maken.
            uit = vae._decode(lat[:, :, t : t + 1].to(vae.dtype)).sample
            beeld = uit[0, :, 0] if uit.dim() == 5 else uit[0]
            beeld = ((beeld.float().clamp(-1, 1) + 1) / 2 * 255).byte().permute(1, 2, 0).numpy()
        nr = taak.voorproef_nr + 1
        pad = map_ / f"voorproef_{nr}.jpg"
        Image.fromarray(beeld).save(pad, quality=85)
        taak.voorproef = str(pad)
        taak.voorproef_nr = nr
        if nr > 2:
            (map_ / f"voorproef_{nr - 2}.jpg").unlink(missing_ok=True)
    except Exception:  # noqa: BLE001 - een voorproefje is een extraatje
        traceback.print_exc()


def _draai_vergroot(taak: Taak) -> None:
    """Een bestaand beeld 2× vergroten met Real-ESRGAN. Klein netwerk (±70 MB): past naast een geladen beeldmodel."""
    with _wachtrij_slot:
        taak.status = "bezig"
        try:
            from PIL import Image

            o = taak.opdracht
            if not _bestaat_pad(o.bron_beeld):
                raise RuntimeError("Het beeld om te vergroten is niet gevonden.")
            taak.stap = "Vergroten…"

            def voortgang(f: float) -> None:
                taak.voortgang = f
                taak.stap = f"Vergroten: {round(f * 100)}%"

            beeld = vergroten.vergroot(Image.open(o.bron_beeld), videomodellen.revisie, voortgang=voortgang)
            # Het formaat van de uitkomst, voor de beeldinfo in de app.
            o.breedte, o.hoogte = beeld.width, beeld.height

            map_ = UITVOER / taak.job_id
            map_.mkdir(parents=True, exist_ok=True)
            pad = map_ / "beeld.png"
            beeld.save(pad)
            taak.bestand = str(pad)
            taak.voortgang = 1.0
            taak.stap = "Klaar"
            taak.status = "klaar"
            (map_ / "meta.json").write_text(json.dumps(taak.als_dict(), ensure_ascii=False), encoding="utf-8")
        except Exception as fout:  # noqa: BLE001 - alles hoort als melding bij de client te komen
            traceback.print_exc()
            taak.status = "mislukt"
            taak.foutmelding = str(fout)
            taak.stap = "Mislukt"


def _draai_video(taak: Taak) -> None:
    with _wachtrij_slot:
        taak.status = "bezig"
        try:
            from PIL import Image

            o = taak.opdracht
            vanaf_beeld = bool(o.bron_beeld)
            if vanaf_beeld and not Path(o.bron_beeld).is_file():
                raise RuntimeError("Het bronbeeld is niet gevonden.")

            # Beide videomodellen (Wan 2.2 TI2V-5B, gewoon en snel) kunnen zowel tekst als beeld naar video.
            vm = videomodellen.kies(o.videomodel)
            pipe = _laad_videopijplijn(lambda tekst: setattr(taak, "stap", tekst), vanaf_beeld, o.videomodel)

            frames = vm.frames(o.frames)
            if vanaf_beeld:
                # Het formaat volgt de verhouding van het bronbeeld.
                bron = Image.open(o.bron_beeld).convert("RGB")
                schaal = (o.breedte * o.hoogte / (bron.width * bron.height)) ** 0.5
                breedte = max(256, round(bron.width * schaal / vm.maat) * vm.maat)
                hoogte = max(256, round(bron.height * schaal / vm.maat) * vm.maat)
                bron = bron.resize((breedte, hoogte), Image.LANCZOS)
            else:
                bron = None
                breedte = max(256, o.breedte // vm.maat * vm.maat)
                hoogte = max(256, o.hoogte // vm.maat * vm.maat)
            stappen = o.stappen or vm.stappen
            seed = o.seed if o.seed is not None else random.randint(0, 2**31 - 1)
            taak.seed = seed

            map_ = UITVOER / taak.job_id
            map_.mkdir(parents=True, exist_ok=True)
            voorproef_draad: list[threading.Thread] = []

            def stap_klaar(pipe_, i, _t, kwargs):
                if taak.stop:
                    pipe_._interrupt = True
                taak.voortgang = (i + 1) / stappen
                taak.stap = f"{'Animeren' if vanaf_beeld else 'Video maken'}: stap {i + 1} van {stappen}"
                bezig = voorproef_draad and voorproef_draad[0].is_alive()
                if i + 1 >= stappen:
                    # Het eindbeeld wordt zo gedecodeerd, met dezelfde VAE: eerst het voorproefje afmaken.
                    if bezig:
                        voorproef_draad[0].join(timeout=180)
                # Pas vanaf stap 8 (daarvoor is het alleen ruis); daarna zodra de vorige klaar is.
                elif vm.voorproef and i + 1 >= 8 and not bezig and "latents" in kwargs:
                    lat = kwargs["latents"].detach().float().cpu()
                    voorproef_draad[:] = [
                        threading.Thread(
                            target=_maak_voorproef,
                            args=(pipe, lat, taak, map_),
                            daemon=True,
                        )
                    ]
                    voorproef_draad[0].start()
                return kwargs

            taak.stap = "Animeren…" if vanaf_beeld else "Video maken…"
            beelden = vm.roep_aan(
                pipe, prompt=o.prompt, negatief=o.negatief, breedte=breedte, hoogte=hoogte, frames=frames,
                stappen=stappen, seed=seed, bron=bron, stap_klaar=stap_klaar,
            )
            if taak.stop:
                raise _Gestopt()

            taak.stap = "Video opslaan…"
            taak.voorproef = None
            taak._vae_kopie = None
            for oud in map_.glob("voorproef_*.jpg"):
                oud.unlink(missing_ok=True)
            pad = map_ / "video.mp4"
            _schrijf_video(beelden, pad, vm.fps)
            taak.bestand = str(pad)
            taak.voortgang = 1.0
            taak.stap = "Klaar"
            taak.status = "klaar"
            (map_ / "meta.json").write_text(json.dumps(taak.als_dict(), ensure_ascii=False), encoding="utf-8")
        except _Gestopt:
            _zet_gestopt(taak)
        except Exception as fout:  # noqa: BLE001 - alles hoort als melding bij de client te komen
            traceback.print_exc()
            taak.status = "mislukt"
            taak.foutmelding = str(fout)
            taak.stap = "Mislukt"


def _naar_uint8(beeld):
    """Eén videobeeld als numpy-array (hoogte, breedte, 3) in 0..255, of het nu PIL, 0..1-float of al uint8 is."""
    import numpy as np

    arr = np.asarray(beeld)
    if arr.dtype != np.uint8:
        arr = (np.clip(arr.astype(np.float32), 0.0, 1.0) * 255.0).round().astype(np.uint8)
    return arr[..., :3]


# Kwaliteit bij het coderen (x264 CRF: lager = beter). Een scène wordt nog een keer gelezen en opnieuw gecodeerd in de
# film, dus die bewaren we bijna verliesvrij; de film zelf en losse video's krijgen één keer een ruime kwaliteit.
CRF_SCENE = 10
CRF_EIND = 17


def _video_schrijver(pad: Path, fps: int, crf: int):
    import imageio.v2 as iio2

    return iio2.get_writer(
        str(pad), fps=fps, codec="libx264", quality=None, macro_block_size=None, pixelformat="yuv420p",
        ffmpeg_params=["-crf", str(crf), "-preset", "slow"],
    )


def _schrijf_video(beelden, pad: Path, fps: int, crf: int = CRF_EIND) -> None:
    schrijver = _video_schrijver(pad, fps, crf)
    try:
        for beeld in beelden:
            schrijver.append_data(_naar_uint8(beeld))
    finally:
        schrijver.close()


def _beste_eindbeeld(beelden, kleur_van=None):
    """
    Het startbeeld voor de volgende scène bij "doorlopend": het scherpste van de laatste beelden (het allerlaatste is
    vaak wat wazig door beweging), met de kleuren half teruggetrokken naar die van het startbeeld van deze scène. Zo
    zakken scherpte en kleur niet scène na scène verder weg.
    """
    import numpy as np
    from PIL import Image

    kandidaten = [_naar_uint8(b) for b in list(beelden)[-6:]]

    def scherpte(arr) -> float:
        grijs = arr.astype(np.float32).mean(axis=2)
        lap = 4 * grijs[1:-1, 1:-1] - grijs[:-2, 1:-1] - grijs[2:, 1:-1] - grijs[1:-1, :-2] - grijs[1:-1, 2:]
        return float(lap.var())

    # Bij gelijke scherpte het laatste: dat sluit het best aan.
    beste = max(range(len(kandidaten)), key=lambda k: (round(scherpte(kandidaten[k]), 1), k))
    arr = kandidaten[beste].astype(np.float32)

    if kleur_van is not None:
        ref = np.asarray(kleur_van.convert("RGB").resize((arr.shape[1], arr.shape[0])), dtype=np.float32)
        gem, spr = arr.mean(axis=(0, 1)), arr.std(axis=(0, 1)) + 1e-3
        ref_gem, ref_spr = ref.mean(axis=(0, 1)), ref.std(axis=(0, 1)) + 1e-3
        gelijk = (arr - gem) / spr * ref_spr + ref_gem
        arr = 0.5 * arr + 0.5 * gelijk

    return Image.fromarray(np.clip(arr, 0, 255).round().astype(np.uint8))


def _startbeeld(sc: "Scene"):
    """Het beeld waarmee een scène begon (sleutelbeeld of startbeeld), of None."""
    from PIL import Image

    return Image.open(sc.sleutel).convert("RGB") if _bestaat_pad(sc.sleutel) else None


def _animatieprompt(sc: "Scene", stijl: str) -> str:
    """Wat het videomodel leest: wat er in beeld is, wat er beweegt, en de beeldstijl (houdt personages en stijl vast)."""
    delen = [d.strip().rstrip(".") for d in (sc.beeld, sc.beweging, stijl) if d and d.strip()]
    return ". ".join(delen) + "." if delen else "natural motion."


class _Gestopt(Exception):
    pass


def _zet_gestopt(taak: Taak) -> None:
    taak.status = "mislukt"
    taak.foutmelding = "Gestopt."
    taak.stap = "Gestopt"


def _ip_args(
    pipe,
    speler=None,
    plek=None,
    speler_sterkte: float = 0.5,
    plek_sterkte: float = 0.4,
    voorwerp=None,
    voorwerp_sterkte: float = 0.35,
) -> dict:
    """
    De extra invoer voor de twee IP-Adapters: adapter 1 het beeld van de speler, adapter 2 het beeld van de plek.
    Ontbreekt er een, dan krijgt die een grijs beeld met sterkte 0.
    """
    if _pipe_model in SDXL_MODELLEN and _ip_beschikbaar:
        from PIL import Image

        leeg = Image.new("RGB", (224, 224), (127, 127, 127))
        pipe.set_ip_adapter_scale(
            [
                speler_sterkte if speler is not None else 0.0,
                plek_sterkte if plek is not None else 0.0,
                voorwerp_sterkte if voorwerp is not None else 0.0,
            ]
        )
        return {
            "ip_adapter_image": [
                speler if speler is not None else leeg,
                plek if plek is not None else leeg,
                voorwerp if voorwerp is not None else leeg,
            ]
        }
    return {}


def _bestaat_pad(pad) -> bool:
    return bool(pad) and Path(pad).is_file()


def _render_sleutelbeeld(
    prompt: str,
    breedte: int,
    hoogte: int,
    seed: int,
    meld,
    bij_stap=None,
    speler=None,
    plek=None,
    speler_sterkte: float = 0.5,
    plek_sterkte: float = 0.4,
    negatief: str | None = None,
    voorwerp=None,
    voorwerp_sterkte: float = 0.35,
):
    """Eén sleutelbeeld voor een scène, op ongeveer 1 megapixel met dezelfde verhouding als de film."""
    import torch

    pipe = _laad_pijplijn(meld)
    flux = _pipe_model not in SDXL_MODELLEN
    standaard, blok, extra = _model_args(_pipe_model) if flux else (30, 8, {})
    k = (1024 * 1024 / (breedte * hoogte)) ** 0.5
    b, h = max(blok, round(breedte * k / blok) * blok), max(blok, round(hoogte * k / blok) * blok)
    args: dict[str, Any] = dict(
        prompt=prompt,
        width=b,
        height=h,
        num_inference_steps=standaard,
        generator=torch.Generator("cpu").manual_seed(seed),
    )
    if bij_stap is not None:
        def na_stap(_pipe, i, _t, kwargs):
            bij_stap(i + 1, args["num_inference_steps"])
            return kwargs

        args["callback_on_step_end"] = na_stap
    if flux:
        args.update(extra)
    else:
        args.update(guidance_scale=_guidance(_pipe_model), negative_prompt=negatief or "blurry, low quality, deformed, text, watermark")
        args.update(_ip_args(pipe, speler, plek, speler_sterkte, plek_sterkte, voorwerp, voorwerp_sterkte))
    return pipe(**args).images[0]


def _maak_sleutelbeelden(taak: "Taak", volgorde: list[int], scenemap: Path, basis_seed: int, na_beeld=None) -> dict:
    """
    Maakt de sleutelbeelden van de scènes in <volgorde> en zet het pad in scene.sleutel.
    Met een voorbeeldbeeld (eigen, of het beeld van scène 1) lijken de personages overal op elkaar.
    na_beeld(k, stap, totaal) wordt tijdens het maken aangeroepen; stap is None zodra beeld k af is.
    """
    from PIL import Image

    o = taak.opdracht
    scenes = o.scenes
    stijl = (o.stijl.strip() + ", ") if o.stijl.strip() else ""
    eigen = Image.open(o.referentie).convert("RGB") if _bestaat_pad(o.referentie) else None
    resultaat: dict[int, Any] = {}

    for k, i in enumerate(volgorde):
        if taak.stop:
            raise _Gestopt()
        taak.stap = f"Sleutelbeeld {k + 1} van {len(volgorde)}: voorbereiden"

        sc = scenes[i]
        speler = Image.open([p for p in sc.speler_refs if _bestaat_pad(p)][0]).convert("RGB") if any(_bestaat_pad(p) for p in sc.speler_refs) else None
        plek = Image.open(sc.plek_ref).convert("RGB") if _bestaat_pad(sc.plek_ref) else None
        voorwerp = Image.open(sc.voorwerp_ref).convert("RGB") if _bestaat_pad(sc.voorwerp_ref) else None
        speler_sterkte = o.speler_sterkte
        if speler is None:
            # Geen speler uit de cast: valt terug op een eigen voorbeeld of het beeld van scène 1.
            speler = eigen
            if speler is None and o.eerste_als_referentie and i != 0 and _bestaat_pad(scenes[0].sleutel):
                speler = Image.open(scenes[0].sleutel).convert("RGB")
            speler_sterkte = o.referentie_sterkte

        def stap(st, totaal, k=k):
            taak.stap = f"Sleutelbeeld {k + 1} van {len(volgorde)}: stap {st} van {totaal}"
            if na_beeld:
                na_beeld(k, st, totaal)

        beeld = _render_sleutelbeeld(
            # De scène eerst: het beeldmodel leest maar ±77 woorddelen en kapt de rest af.
            scenes[i].beeld + (", " + stijl.rstrip(", ") if stijl else ""),
            o.breedte,
            o.hoogte,
            basis_seed + i,
            lambda t: setattr(taak, "stap", t),
            stap,
            speler,
            plek,
            speler_sterkte,
            o.plek_sterkte,
            o.negatief or None,
            voorwerp,
            o.voorwerp_sterkte,
        )
        pad = scenemap / f"sleutel_{i}_{int(time.time() * 1000)}.png"
        beeld.save(pad)
        scenes[i].sleutel = str(pad)
        scenes[i].opnieuw = False
        resultaat[i] = beeld
        if na_beeld:
            na_beeld(k, None, None)

    return resultaat


def _draai_cast(taak: "Taak") -> None:
    """Referentiebeelden maken van de spelers (op een neutrale achtergrond) en de plekken (zonder personages)."""
    with _wachtrij_slot:
        taak.status = "bezig"
        taak.fase = "cast"
        o = taak.opdracht
        cast = o.cast
        try:
            map_ = UITVOER / taak.job_id / "cast"
            map_.mkdir(parents=True, exist_ok=True)
            basis_seed = o.seed if o.seed is not None else random.randint(0, 2**31 - 1)
            taak.seed = basis_seed
            stijl = (o.stijl.strip() + ", ") if o.stijl.strip() else ""
            nodig = [i for i, c in enumerate(cast) if c.opnieuw or not _bestaat_pad(c.referentie)]

            for k, i in enumerate(nodig):
                if taak.stop:
                    raise _Gestopt()
                c = cast[i]
                if c.soort == "speler":
                    prompt = stijl + c.beeld + ", full body, standing, centered, plain light gray studio background"
                    breedte, hoogte = 768, 1024
                elif c.soort == "voorwerp":
                    prompt = stijl + c.beeld + ", a single object, centered, plain light gray studio background, no people"
                    breedte, hoogte = 1024, 1024
                else:
                    prompt = stijl + c.beeld + ", empty landscape, no people, no characters, no animals"
                    breedte, hoogte = o.breedte, o.hoogte
                taak.stap = f"Referentiebeeld {k + 1} van {len(nodig)}: {c.naam}"

                def stap(st, totaal, k=k):
                    taak.voortgang = (k + st / totaal) / max(1, len(nodig))

                beeld = _render_sleutelbeeld(
                    prompt, breedte, hoogte, basis_seed + i, lambda t: setattr(taak, "stap", t), stap,
                    negatief=o.negatief or None,
                )
                pad = map_ / f"cast_{i}_{int(time.time() * 1000)}.png"
                beeld.save(pad)
                c.referentie = str(pad)
                c.opnieuw = False
                taak.voortgang = (k + 1) / max(1, len(nodig))

            taak.voortgang = 1.0
            taak.fase = "cast_klaar"
            taak.stap = "Klaar"
            taak.status = "klaar"
        except _Gestopt:
            taak.status = "mislukt"
            taak.foutmelding = "Gestopt."
            taak.stap = "Gestopt"
        except Exception as fout:  # noqa: BLE001 - alles hoort als melding bij de client te komen
            traceback.print_exc()
            taak.status = "mislukt"
            taak.foutmelding = str(fout)
            taak.stap = "Mislukt"


def _draai_sleutelbeelden(taak: "Taak") -> None:
    """Alleen de sleutelbeelden maken, zodat de gebruiker ze kan beoordelen voordat er geanimeerd wordt."""
    with _wachtrij_slot:
        taak.status = "bezig"
        taak.fase = "sleutelbeelden"
        o = taak.opdracht
        scenes = o.scenes
        try:
            scenemap = UITVOER / taak.job_id / "scenes"
            scenemap.mkdir(parents=True, exist_ok=True)
            basis_seed = o.seed if o.seed is not None else random.randint(0, 2**31 - 1)
            taak.seed = basis_seed

            volgorde = [i for i, sc in enumerate(scenes) if sc.opnieuw or not _bestaat_pad(sc.sleutel)]
            if o.modus == "doorlopend":
                volgorde = [i for i in volgorde if i == 0]  # de rest begint op het laatste beeld van de vorige scène

            def na_beeld(k, st, totaal):
                taak.voortgang = (k + (1 if st is None else st / totaal)) / max(1, len(volgorde))

            _maak_sleutelbeelden(taak, volgorde, scenemap, basis_seed, na_beeld)
            taak.voortgang = 1.0
            taak.fase = "sleutelbeelden_klaar"
            taak.stap = "Klaar"
            taak.status = "klaar"
        except _Gestopt:
            taak.status = "mislukt"
            taak.foutmelding = "Gestopt."
            taak.stap = "Gestopt"
        except Exception as fout:  # noqa: BLE001 - alles hoort als melding bij de client te komen
            traceback.print_exc()
            taak.status = "mislukt"
            taak.foutmelding = str(fout)
            taak.stap = "Mislukt"


def _draai_film(taak: Taak) -> None:
    with _wachtrij_slot:
        taak.status = "bezig"
        o = taak.opdracht
        scenes = o.scenes
        n = len(scenes)
        try:
            import imageio.v3 as iio
            import numpy as np
            from PIL import Image

            map_ = UITVOER / taak.job_id
            scenemap = map_ / "scenes"
            scenemap.mkdir(parents=True, exist_ok=True)
            basis_seed = o.seed if o.seed is not None else random.randint(0, 2**31 - 1)
            taak.seed = basis_seed

            def controleer_stop() -> None:
                if taak.stop:
                    raise _Gestopt()

            def bestaat(sc: Scene) -> bool:
                return bool(sc.bestand) and Path(sc.bestand).is_file()

            te_doen = [i for i, sc in enumerate(scenes) if not bestaat(sc)]
            for i, sc in enumerate(scenes):
                sc.status = "wachtend" if i in te_doen else "klaar"
                if i in te_doen:
                    sc.bestand = None
                    sc.voortgang = 0.0
                    # Een goedgekeurd sleutelbeeld blijft staan; bij "doorlopend" geldt dat alleen voor de eerste scène.
                    if not (_bestaat_pad(sc.sleutel) and (o.modus == "sleutelbeelden" or i == 0)):
                        sc.sleutel = None

            # Sleutelbeelden: bij "sleutelbeelden" voor elke nieuwe scène; bij "doorlopend" alleen voor de eerste,
            # de rest begint op het laatste beeld van de vorige scène.
            gebruik = te_doen if o.modus == "sleutelbeelden" else [i for i in te_doen if i == 0]
            sleutel: dict[int, Image.Image] = {}
            for i in gebruik:
                if _bestaat_pad(scenes[i].sleutel):
                    sleutel[i] = Image.open(scenes[i].sleutel).convert("RGB")  # een eerder (goedgekeurd) beeld
            nodig = [i for i in gebruik if i not in sleutel]
            # A14B via ComfyUI: het animeren gebeurt in ComfyUI (via de broker), niet hier; Wan 5B dient alleen voor
            # de maatregels (veelvouden, stappenteller) en wordt niet geladen.
            comfy = o.videomodel == comfy_via_broker.MODEL
            werkplaats_zelf = False
            vm = videomodellen.kies(videomodellen.STANDAARD if comfy else o.videomodel)
            # Ruwe gewichten voor de voortgang, in "sleutelbeelden": een scène animeren kost er ongeveer 6 (met de
            # snelle Wan 1), de teksten van alle scènes omzetten samen ongeveer 1 plus een kwart per scène.
            per_scene = 6 if comfy or vm.stappen >= 10 else 1
            tekst_eenheden = (1 + 0.25 * len(te_doen)) if te_doen and not comfy else 0
            eenheden_totaal = len(nodig) + tekst_eenheden + per_scene * len(te_doen)
            klaar_eenheden = 0.0

            def zet_voortgang(extra: float = 0.0) -> None:
                taak.voortgang = min(0.97, 0.97 * (klaar_eenheden + extra) / max(1, eenheden_totaal))

            def na_beeld(_k, st, totaal) -> None:
                nonlocal klaar_eenheden
                if st is None:
                    klaar_eenheden += 1
                    zet_voortgang()
                else:
                    zet_voortgang(st / totaal)

            taak.fase = "sleutelbeelden" if nodig else "model"
            sleutel.update(_maak_sleutelbeelden(taak, nodig, scenemap, basis_seed, na_beeld))

            maat = 16 if comfy else vm.maat
            breedte = max(256, o.breedte // maat * maat)
            hoogte = max(256, o.hoogte // maat * maat)
            stijl = o.stijl.strip()
            stappen = vm.stappen

            def aanroep(i: int, bron) -> dict:
                """
                De argumenten voor het animeren van scène i: dezelfde bij het vooraf omzetten van de tekst en bij het animeren.
                Negatief = die van het videomodel (tegen schokkerige, wazige of stilstaande beweging). o.negatief hoort bij de
                beeldstijl ("geen tekening" e.d.) en is alleen voor de sleutelbeelden; die zou Wans eigen negatief vervangen.
                """
                return dict(
                    prompt=_animatieprompt(scenes[i], stijl), negatief=None,
                    breedte=breedte, hoogte=hoogte, frames=vm.frames(scenes[i].seconden * vm.fps + 1),
                    stappen=stappen, seed=basis_seed + i, bron=bron,
                )

            if te_doen and comfy:
                # Eerst het eigen beeldmodel (de sleutelbeelden) loslaten: de broker kan de service tijdens een
                # opdracht niet ontladen. Dan ComfyUI geladen houden voor de hele film (werkplaats van de broker).
                taak.fase = "model"
                _ontlaad_alles()
                werkplaats_zelf = comfy_via_broker.open_werkplaats(lambda t: setattr(taak, "stap", t))
                taak.fase = "scenes"
            elif te_doen:
                taak.fase = "model"
                taak.stap = "Videomodel laden… (de eerste keer duurt dit langer)"
                pipe = _laad_videopijplijn(lambda t: setattr(taak, "stap", t), True, o.videomodel)

                # De teksten van alle scènes in één keer omzetten: de tekstencoder (±11 GB) wordt dan één keer geladen
                # in plaats van per scène. Het startbeeld is nog niet nodig, een grijs vlak van de goede maat volstaat.
                vulbeeld = Image.new("RGB", (breedte, hoogte), (127, 127, 127))

                def tekst_meld(k: int, totaal: int) -> None:
                    controleer_stop()
                    taak.stap = f"Teksten van de scènes voorbereiden: {k + 1} van {totaal}"
                    zet_voortgang(tekst_eenheden * k / max(1, totaal))

                videomodellen.bereid_tekst_voor(vm, pipe, [aanroep(i, vulbeeld) for i in te_doen], tekst_meld)
                klaar_eenheden += tekst_eenheden
                zet_voortgang()
                taak.fase = "scenes"

            vorige_laatste: Image.Image | None = None
            for i, sc in enumerate(scenes):
                controleer_stop()
                if i not in te_doen:
                    # Hergebruikte scène: voor "doorlopend" moet het laatste beeld wel bekend zijn.
                    if o.modus == "doorlopend" and (i + 1) in te_doen:
                        vorige_laatste = _beste_eindbeeld(iio.imread(sc.bestand)[-6:], _startbeeld(sc))
                    continue

                sc.status = "bezig"
                sc.voortgang = 0.0
                if o.modus == "sleutelbeelden" or i == 0:
                    start = sleutel[i]
                else:
                    if vorige_laatste is None:
                        vorige_laatste = _beste_eindbeeld(iio.imread(scenes[i - 1].bestand)[-6:], _startbeeld(scenes[i - 1]))
                    start = vorige_laatste
                    # Bij "doorlopend" is het startbeeld het (beste) laatste beeld van de vorige scène: toon dat.
                    start_pad = scenemap / f"start_{i}.png"
                    start.save(start_pad)
                    sc.sleutel = str(start_pad)

                start = start.convert("RGB").resize((breedte, hoogte), Image.LANCZOS)
                sc.seed = basis_seed + i
                teller = f"Scène {i + 1} van {n}"
                taak.stap = f"{teller}: beeld voorbereiden"

                def stap_klaar(pipe_, st, _t, kwargs, teller=teller, sc_=sc):
                    if taak.stop:
                        pipe_._interrupt = True
                    taak.stap = f"{teller}: animeren, stap {st + 1} van {stappen}"
                    sc_.voortgang = (st + 1) / stappen
                    zet_voortgang(per_scene * (st + 1) / stappen)
                    return kwargs

                pad = scenemap / f"scene_{i}.mp4"
                if comfy:
                    bron_pad = scenemap / f"bron_{i}.png"
                    start.save(bron_pad)
                    eind_pad = None
                    if o.modus == "sleutelbeelden" and o.naar_volgend and i + 1 < n:
                        eind = sleutel.get(i + 1) or _startbeeld(scenes[i + 1])
                        if eind is not None:
                            eind_pad = scenemap / f"eind_{i}.png"
                            eind.convert("RGB").resize((breedte, hoogte), Image.LANCZOS).save(eind_pad)

                    def comfy_meld(stand: str, voortgang: float, teller=teller, sc_=sc) -> None:
                        taak.stap = f"{teller}: {stand or 'ComfyUI'}"
                        sc_.voortgang = voortgang
                        zet_voortgang(per_scene * voortgang)

                    try:
                        mp4 = comfy_via_broker.animeer(
                            str(bron_pad), _animatieprompt(sc, stijl), sc.seconden, breedte, hoogte, basis_seed + i,
                            f"Film: {teller}", comfy_meld, lambda: taak.stop, o.tussenbeelden,
                            str(eind_pad) if eind_pad else None)
                    except RuntimeError:
                        controleer_stop()
                        raise
                    controleer_stop()
                    shutil.copyfile(mp4, pad)
                    beelden = iio.imread(pad)
                else:
                    beelden = vm.roep_aan(pipe, **aanroep(i, start), stap_klaar=stap_klaar)
                    controleer_stop()

                    taak.stap = f"{teller}: opslaan"
                    _schrijf_video(beelden, pad, vm.fps, CRF_SCENE)
                sc.bestand = str(pad)
                sc.status = "klaar"
                sc.voortgang = 1.0
                if o.modus == "doorlopend":
                    vorige_laatste = _beste_eindbeeld(beelden, start)
                klaar_eenheden += per_scene
                zet_voortgang()

            # Samenvoegen, met een zachte overgang waar dat gevraagd is.
            taak.fase = "samenvoegen"
            taak.stap = "Film samenvoegen…"
            # Een zachte overgang duurt een halve seconde (12 beelden bij 24 per seconde, zoals altijd).
            fps_film = comfy_via_broker.FPS * o.tussenbeelden if comfy else 24
            overlap = round(fps_film / 2) if o.overgang == "zacht" else 0
            uit = map_ / "film.mp4"
            schrijver = _video_schrijver(uit, fps_film, CRF_EIND)
            try:
                tail = None
                for idx, sc in enumerate(scenes):
                    taak.stap = f"Film samenvoegen: scène {idx + 1} van {n}"
                    taak.voortgang = 0.97 + 0.03 * idx / max(1, n)
                    arr = iio.imread(sc.bestand)
                    if idx > 0 and overlap and tail is not None:
                        for k in range(overlap):
                            a = (k + 1) / (overlap + 1)
                            schrijver.append_data(
                                ((1 - a) * tail[k].astype(np.float32) + a * arr[k].astype(np.float32)).astype(np.uint8)
                            )
                        begin = overlap
                    else:
                        begin = 0
                    if overlap and idx < n - 1:
                        einde = len(arr) - overlap
                        tail = arr[einde:]
                    else:
                        einde = len(arr)
                        tail = None
                    for frame in arr[begin:einde]:
                        schrijver.append_data(frame)
            finally:
                schrijver.close()

            taak.bestand = str(uit)
            taak.voortgang = 1.0
            taak.fase = "klaar"
            taak.stap = "Klaar"
            taak.status = "klaar"
            (map_ / "meta.json").write_text(json.dumps(taak.als_dict(), ensure_ascii=False), encoding="utf-8")
        except _Gestopt:
            taak.status = "mislukt"
            taak.foutmelding = "Gestopt. De al gemaakte scènes blijven bewaard."
            taak.stap = "Gestopt"
            for sc in scenes:
                if sc.status == "bezig":
                    sc.status = "wachtend"
        except Exception as fout:  # noqa: BLE001 - alles hoort als melding bij de client te komen
            traceback.print_exc()
            taak.status = "mislukt"
            taak.foutmelding = str(fout)
            taak.stap = "Mislukt"
            for sc in scenes:
                if sc.status == "bezig":
                    sc.status = "mislukt"
        finally:
            # Opende deze film de werkplaats, dan ook weer sluiten (ComfyUI stopt, de kaart is vrij).
            if locals().get("werkplaats_zelf"):
                comfy_via_broker.sluit_werkplaats()


_laatst_gebruikt = time.monotonic()


def _draai(taak: Taak) -> None:
    global _laatst_gebruikt, _vraag_model
    _vraag_model = taak.opdracht.beeldmodel
    try:
        if taak.opdracht.soort == "cast":
            _draai_cast(taak)
        elif taak.opdracht.soort == "sleutelbeelden":
            _draai_sleutelbeelden(taak)
        elif taak.opdracht.soort == "film":
            _draai_film(taak)
        elif taak.opdracht.soort == "video":
            _draai_video(taak)
        elif taak.opdracht.soort == "beeld" and taak.opdracht.bron_beeld and taak.opdracht.vergroot:
            _draai_vergroot(taak)
        elif taak.opdracht.soort == "beeld" and taak.opdracht.bron_beeld:
            _draai_bewerk(taak)
        else:
            _draai_beeld(taak)
    finally:
        # De klok voor het ontladen start pas als een opdracht klaar is, niet als hij begint.
        _laatst_gebruikt = time.monotonic()


def _ontlaad_alles() -> bool:
    """Laat het beeldmodel en het videomodel los en geeft GPU en RAM terug. True als er iets geladen was."""
    if _pipe is None and _video_pipe is None and vergroten._net is None:
        return False

    import gc

    _geef_video_vrij()
    _geef_beeld_vrij()
    vergroten._net = None
    gc.collect()
    try:
        import torch

        torch.cuda.empty_cache()
    except Exception:  # noqa: BLE001 - zonder torch valt er ook niets vrij te geven
        pass
    return True


def _ontlaad_wacht() -> None:
    """Achtergrondtaak: ontlaadt de modellen als ze lang genoeg ongebruikt zijn en er geen opdracht loopt."""
    while True:
        time.sleep(15)
        if ONTLAAD_NA <= 0 or time.monotonic() - _laatst_gebruikt < ONTLAAD_NA:
            continue

        # Het slot is van de opdracht die loopt: lukt het nemen, dan loopt er niets en komt er ook geen nieuwe tussendoor.
        if not _wachtrij_slot.acquire(blocking=False):
            continue
        try:
            if _ontlaad_alles():
                print(f"Modellen ontladen na {ONTLAAD_NA} seconden stilstand; de service stopt om ook het werkgeheugen vrij te geven.", flush=True)
                os._exit(0)
        finally:
            _wachtrij_slot.release()


threading.Thread(target=_ontlaad_wacht, daemon=True, name="ontlader").start()


def _hier(pad: str | None, job_id: str) -> str | None:
    """
    Een pad uit een meta.json, omgezet naar de huidige uitvoermap als de map verhuisd is (bijvoorbeeld van de oude
    ImageFunn-map naar de gegevensmap van de Brug): alles vanaf de map van de opdracht blijft gelijk.
    """
    if not pad or Path(pad).is_file():
        return pad
    delen = Path(pad).parts
    if job_id in delen:
        nieuw = UITVOER.joinpath(*delen[delen.index(job_id):])
        if nieuw.is_file():
            return str(nieuw)
    return pad


def _lees_bestaande() -> None:
    for meta in UITVOER.glob("*/meta.json"):
        try:
            d = json.loads(meta.read_text(encoding="utf-8"))
            taak = Taak(
                d["job_id"],
                Opdracht(
                    prompt=d["prompt"],
                    breedte=d["breedte"],
                    hoogte=d["hoogte"],
                    soort=d.get("soort", "beeld"),
                    bron_beeld=d.get("bron_beeld"),
                    frames=d.get("frames", 97),
                    videomodel=d.get("videomodel", videomodellen.STANDAARD),
                    beeldmodel=d.get("beeldmodel", ""),
                    scenes=[Scene(**sc) for sc in d.get("scenes", [])],
                    modus=d.get("modus", "sleutelbeelden"),
                    overgang=d.get("overgang", "zacht"),
                    stijl=d.get("stijl", ""),
                ),
            )
            taak.gemaakt_op, taak.status, taak.stap = d["gemaakt_op"], "klaar", "Klaar"
            jid = d["job_id"]
            for sc in taak.opdracht.scenes:
                sc.bestand, sc.sleutel = _hier(sc.bestand, jid), _hier(sc.sleutel, jid)
            taak.bestand, taak.seed, taak.voortgang = _hier(d["bestand"], jid), d.get("seed"), 1.0
            taak.opdracht.stappen = d.get("stappen")
            TAKEN[taak.job_id] = taak
        except Exception:  # noqa: BLE001 - een kapotte meta.json mag de service niet blokkeren
            continue


_lees_bestaande()


@app.get("/health")
def health() -> dict[str, Any]:
    # Alleen als PyTorch al geladen is: de eerste keer laden kost meer dan een seconde, te lang voor een statuscontrole.
    torch = sys.modules.get("torch")
    try:
        cuda = torch.cuda.is_available() if torch else None
        gpu = torch.cuda.get_device_name(0) if cuda else None
    except Exception:  # noqa: BLE001
        cuda, gpu = False, None
    return {
        "ok": True,
        "versie": VERSIE,
        "uitvoer": str(UITVOER),
        "model": MODEL_KEUZE,
        "model_geladen": _pipe is not None,
        "video_model_geladen": _video_pipe is not None,
        "video_model": _video_model,
        "beeld_model": _pipe_model,
        "ontlaad_na": ONTLAAD_NA,
        "cuda": cuda,
        "gpu": gpu,
    }


@app.post("/jobs")
def start(opdracht: Opdracht) -> dict[str, str]:
    if opdracht.soort == "cast":
        if not opdracht.cast:
            raise HTTPException(400, "Geen spelers of plekken.")
        if any(not c.beeld.strip() for c in opdracht.cast if c.opnieuw or not c.referentie):
            raise HTTPException(400, "Elke speler of plek heeft een omschrijving nodig.")
        opdracht.prompt = opdracht.prompt or "Cast"
    elif opdracht.soort == "sleutelbeelden":
        if not opdracht.scenes:
            raise HTTPException(400, "Geen scènes.")
        if any(not sc.beeld.strip() for sc in opdracht.scenes if sc.opnieuw or not sc.sleutel):
            raise HTTPException(400, "Elke scène waarvan een beeld gemaakt wordt heeft een beeldomschrijving nodig.")
        opdracht.prompt = opdracht.prompt or "Sleutelbeelden"
    elif opdracht.soort == "film":
        if not opdracht.scenes:
            raise HTTPException(400, "Een film heeft minstens één scène nodig.")
        if any(not sc.beeld.strip() for sc in opdracht.scenes if not sc.bestand):
            raise HTTPException(400, "Elke scène die nog gemaakt moet worden heeft een beeldomschrijving nodig.")
        opdracht.prompt = opdracht.prompt or (opdracht.scenes[0].titel or opdracht.scenes[0].gebeurt or "Film")
    elif opdracht.soort == "video":
        # Met bron_beeld: dat beeld laten bewegen. Zonder: een video maken uit alleen de tekst.
        if not opdracht.prompt.strip():
            if not opdracht.bron_beeld:
                raise HTTPException(400, "Lege prompt.")
            opdracht.prompt = "The scene comes to life with subtle, natural motion and a slow, steady camera."
    elif not opdracht.prompt.strip():
        raise HTTPException(400, "Lege prompt.")
    job_id = uuid.uuid4().hex[:12]
    taak = Taak(job_id, opdracht)
    TAKEN[job_id] = taak
    threading.Thread(target=_draai, args=(taak,), daemon=True).start()
    return {"job_id": job_id}


@app.delete("/jobs/{job_id}")
def verwijder(job_id: str) -> dict[str, bool]:
    """Verwijdert een afgeronde opdracht met alle bestanden (beeld, video, scènes). Een lopende opdracht niet."""
    taak = TAKEN.get(job_id)
    if taak is None:
        raise HTTPException(404, "Onbekende taak.")
    if taak.status in ("wachtend", "bezig"):
        raise HTTPException(409, "Deze opdracht loopt nog.")

    # Alleen een map direct onder uitvoer/ - nooit iets daarbuiten.
    map_ = (UITVOER / job_id).resolve()
    if map_.parent != UITVOER.resolve():
        raise HTTPException(400, "Ongeldig pad.")

    if map_.is_dir():
        shutil.rmtree(map_)
    TAKEN.pop(job_id, None)
    return {"verwijderd": True}


@app.post("/ontladen")
def ontladen() -> dict[str, bool]:
    """Laat de modellen meteen los en stopt de service, om al het geheugen vrij te geven. Kan niet tijdens een opdracht."""
    if not _wachtrij_slot.acquire(blocking=False):
        raise HTTPException(409, "Er loopt een opdracht.")
    try:
        ontladen = _ontlaad_alles()
        if ontladen:
            # Even wachten zodat dit antwoord nog verstuurd wordt.
            threading.Timer(0.5, lambda: os._exit(0)).start()
        return {"ontladen": ontladen}
    finally:
        _wachtrij_slot.release()


@app.post("/jobs/{job_id}/stop")
def stop(job_id: str) -> dict[str, bool]:
    if job_id not in TAKEN:
        raise HTTPException(404, "Onbekende taak.")
    TAKEN[job_id].stop = True
    return {"ok": True}


@app.get("/jobs/{job_id}")
def status(job_id: str) -> dict[str, Any]:
    if job_id not in TAKEN:
        raise HTTPException(404, "Onbekende taak.")
    return TAKEN[job_id].als_dict()


@app.get("/jobs")
def lijst(soort: str | None = None) -> list[dict[str, Any]]:
    klaar = [t for t in TAKEN.values() if t.status == "klaar" and (soort is None or t.opdracht.soort == soort)]
    return [t.als_dict() for t in sorted(klaar, key=lambda t: t.gemaakt_op, reverse=True)]
