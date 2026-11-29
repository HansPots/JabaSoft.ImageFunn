"""Proef: Wan 2.2 I2V A14B (GGUF Q4_K_M) met de 4-stappen-LoRA (Lightning), los van de app en de service.

Maakt van een bestaand beeld een korte clip en meet laadtijd, maaktijd, videogeheugen en werkgeheugen. De video en
een contactblad (eerste/midden/laatste beeld) komen in uitvoer\\test als a14b_i2v.mp4/.png, naast wat
test_videomodel.py voor Wan 2.2 snel maakt (fastwan_i2v), om te vergelijken.

Geheugen (32 GB werkgeheugen, 12 GB videokaart):
- eerst de prompt omzetten met de tekst-encoder van Wan 2.2 5B (dezelfde umT5-XXL), op de processor, en die weggooien;
- dan pas de twee experts (elk ±9,7 GB in GGUF) in het werkgeheugen;
- "groep" (standaard): per blok naar de videokaart en terug (group offloading), zodat de piek op de kaart laag blijft.
  Op 12 GB passen 9,7 GB plus tussenresultaten niet; Windows leent dan werkgeheugen en dat maakt het juist trager.
  "model": de hele expert op de kaart (sneller als het past).

Gebruik: .venv\\Scripts\\python.exe test_a14b.py [seconden=3] [breedte=832] [hoogte=480] [groep|model] [beeld.png]
"""

import gc
import sys
import time
from pathlib import Path

import psutil
import torch
from diffusers import (
    AutoencoderKLWan,
    FlowMatchEulerDiscreteScheduler,
    GGUFQuantizationConfig,
    WanImageToVideoPipeline,
    WanTransformer3DModel,
)
from diffusers.utils import export_to_video
from huggingface_hub import hf_hub_download, snapshot_download
from PIL import Image
from transformers import AutoTokenizer, UMT5EncoderModel

A14B = "Wan-AI/Wan2.2-I2V-A14B-Diffusers"
TEKST = "Wan-AI/Wan2.2-TI2V-5B-Diffusers"  # zelfde umT5-XXL, staat er al
GGUF = "QuantStack/Wan2.2-I2V-A14B-GGUF"
LORA = "lightx2v/Wan2.2-Lightning"
LORA_MAP = "Wan2.2-I2V-A14B-4steps-lora-rank64-Seko-V1"
FPS = 16
STAPPEN = 4

seconden = float(sys.argv[1]) if len(sys.argv) > 1 else 3.0
breedte = int(sys.argv[2]) if len(sys.argv) > 2 else 832
hoogte = int(sys.argv[3]) if len(sys.argv) > 3 else 480
offload = sys.argv[4] if len(sys.argv) > 4 else "groep"
breedte, hoogte = breedte // 16 * 16, hoogte // 16 * 16
frames = (round(seconden * FPS) // 4) * 4 + 1  # Wan wil 4k+1 beelden

hier = Path(__file__).parent
uit = hier / "uitvoer" / "test"
uit.mkdir(parents=True, exist_ok=True)
proces = psutil.Process()


def meld(tekst):
    ram = proces.memory_info().rss / 1e9
    vram = torch.cuda.memory_allocated() / 1e9 if torch.cuda.is_available() else 0
    print(f"[{time.strftime('%H:%M:%S')}] {tekst}  (werkgeheugen {ram:.1f} GB, videokaart {vram:.1f} GB)", flush=True)


if len(sys.argv) > 5:
    foto = Path(sys.argv[5])
else:
    foto = next((hier / "uitvoer").glob("*/beeld_*.png"), None) or next((hier / "uitvoer").glob("*/*.png"))
bron = Image.open(foto).convert("RGB").resize((breedte, hoogte), Image.LANCZOS)
prompt = (
    "The scene comes gently to life: subtle natural motion, the subject moves slightly and breathes, "
    "soft light shifts, the camera slowly pushes in, cinematic, smooth and realistic"
)
negatief = "static, frozen, blurry, distorted, deformed, low quality, flicker, jitter, text, watermark"
meld(f"bronbeeld {foto}, {frames} beelden ({frames / FPS:.1f} s) op {breedte}x{hoogte}, offload {offload}")

# ---- 1. prompt omzetten (op de processor), daarna de tekst-encoder weg
t0 = time.time()
tekstmap = Path(snapshot_download(TEKST, allow_patterns=["text_encoder/*", "tokenizer/*"]))
tokenizer = AutoTokenizer.from_pretrained(tekstmap / "tokenizer")
encoder = UMT5EncoderModel.from_pretrained(tekstmap / "text_encoder", torch_dtype=torch.bfloat16)
meld("tekst-encoder geladen")


def inbedding(tekst):
    """Zoals WanPipeline: maximaal 512 tokens, alles na de echte tokens op nul."""
    t = tokenizer([tekst], padding="max_length", max_length=512, truncation=True, add_special_tokens=True,
                  return_attention_mask=True, return_tensors="pt")
    with torch.no_grad():
        uitkomst = encoder(t.input_ids, t.attention_mask).last_hidden_state
    lengte = int(t.attention_mask.sum())
    schoon = torch.zeros_like(uitkomst)
    schoon[:, :lengte] = uitkomst[:, :lengte]
    return schoon.to(torch.bfloat16)


prompt_embeds = inbedding(prompt)
negatief_embeds = inbedding(negatief)
del encoder
gc.collect()
meld(f"prompt omgezet in {time.time() - t0:.0f} s, tekst-encoder weg")

# ---- 2. de twee experts (GGUF) en de pijplijn
t1 = time.time()
config = Path(snapshot_download(A14B, allow_patterns=["model_index.json", "scheduler/*", "transformer/config.json",
                                                      "transformer_2/config.json", "vae/*"]))
gguf = GGUFQuantizationConfig(compute_dtype=torch.bfloat16)
hoog = WanTransformer3DModel.from_single_file(
    hf_hub_download(GGUF, "HighNoise/Wan2.2-I2V-A14B-HighNoise-Q4_K_M.gguf"),
    quantization_config=gguf, config=str(config / "transformer"), torch_dtype=torch.bfloat16)
meld("expert hoge ruis geladen")
laag = WanTransformer3DModel.from_single_file(
    hf_hub_download(GGUF, "LowNoise/Wan2.2-I2V-A14B-LowNoise-Q4_K_M.gguf"),
    quantization_config=gguf, config=str(config / "transformer_2"), torch_dtype=torch.bfloat16)
meld("expert lage ruis geladen")
vae = AutoencoderKLWan.from_pretrained(str(config / "vae"), torch_dtype=torch.float32)
pipe = WanImageToVideoPipeline.from_pretrained(
    str(config), transformer=hoog, transformer_2=laag, vae=vae, text_encoder=None, tokenizer=None,
    image_encoder=None, image_processor=None, torch_dtype=torch.bfloat16)

# 4-stappen-LoRA op beide experts; zonder guidance (1.0), met het Euler-schema waarvoor hij getraind is (shift 5).
pipe.load_lora_weights(hf_hub_download(LORA, f"{LORA_MAP}/high_noise_model.safetensors"), adapter_name="snel")
pipe.load_lora_weights(hf_hub_download(LORA, f"{LORA_MAP}/low_noise_model.safetensors"), adapter_name="snel_2",
                       load_into_transformer_2=True)
pipe.set_adapters(["snel", "snel_2"], adapter_weights=[1.0, 1.0])
pipe.scheduler = FlowMatchEulerDiscreteScheduler.from_config(pipe.scheduler.config, shift=5.0)
meld("4-stappen-LoRA op beide experts")

if offload == "model":
    pipe.enable_model_cpu_offload()
else:
    # Zonder use_stream: dat zet het hele netwerk vast in werkgeheugen (pinned) voor snelle overdracht, en dat liep
    # bij 2 × 9,7 GB vast met "CUDA error: out of memory" nog vóór de eerste stap. Zonder is elke blokwissel iets trager.
    for netwerk in (pipe.transformer, pipe.transformer_2):
        netwerk.enable_group_offload(onload_device=torch.device("cuda"), offload_device=torch.device("cpu"),
                                     offload_type="block_level", num_blocks_per_group=1, use_stream=False)
    pipe.vae.to("cuda")
pipe.vae.enable_tiling()
laadtijd = time.time() - t0
meld(f"pijplijn klaar ({time.time() - t1:.0f} s voor de experts; samen {laadtijd:.0f} s)")

# ---- 3. de clip
torch.cuda.reset_peak_memory_stats()
t2 = time.time()


def stap_klaar(p, i, t, kw):
    meld(f"stap {i + 1}/{STAPPEN} na {time.time() - t2:.0f} s")
    return kw


beelden = pipe(
    image=bron, prompt_embeds=prompt_embeds, negative_prompt_embeds=negatief_embeds,
    height=hoogte, width=breedte, num_frames=frames, num_inference_steps=STAPPEN,
    guidance_scale=1.0, guidance_scale_2=1.0, generator=torch.Generator("cpu").manual_seed(7),
    callback_on_step_end=stap_klaar, output_type="pil",
).frames[0]
duur = time.time() - t2
piek = torch.cuda.max_memory_allocated() / 1e9
meld(f"KLAAR: {len(beelden)} beelden {breedte}x{hoogte}, {STAPPEN} stappen in {duur:.0f} s, piek videokaart {piek:.1f} GB, "
     f"laden {laadtijd:.0f} s")

pad = uit / "a14b_i2v.mp4"
export_to_video(beelden, str(pad), fps=FPS)
blad = Image.new("RGB", (breedte * 3, hoogte))
for k, idx in enumerate((0, len(beelden) // 2, len(beelden) - 1)):
    blad.paste(beelden[idx].convert("RGB"), (k * breedte, 0))
blad.save(uit / "a14b_i2v.png")
(uit / "a14b_i2v.txt").write_text(
    f"bron {foto}\n{len(beelden)} beelden {breedte}x{hoogte} @ {FPS} fps, {STAPPEN} stappen, offload {offload}\n"
    f"laden {laadtijd:.0f} s, maken {duur:.0f} s, piek videokaart {piek:.1f} GB\nprompt: {prompt}\n", encoding="utf-8")
meld(f"opgeslagen: {pad}")
