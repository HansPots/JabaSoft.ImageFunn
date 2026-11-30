"""Haalt Wan 2.2 I2V A14B op voor ComfyUI (GGUF Q4_K_M, beide experts) en de 4-stappen-LoRA (Lightning, Seko V1), plus
configuratie en VAE van het officiële Diffusers-model, in de gewone Hugging Face-cache (HF_HOME). ComfyUI vindt de
experts en de LoRA daar via extra_model_paths.yaml (jabasoft_a14b)."""

from huggingface_hub import hf_hub_download, snapshot_download

GGUF = "QuantStack/Wan2.2-I2V-A14B-GGUF"
for pad in (
    "HighNoise/Wan2.2-I2V-A14B-HighNoise-Q4_K_M.gguf",
    "LowNoise/Wan2.2-I2V-A14B-LowNoise-Q4_K_M.gguf",
):
    print("ophalen:", pad, flush=True)
    print(hf_hub_download(GGUF, pad), flush=True)

LORA = "lightx2v/Wan2.2-Lightning"
for pad in (
    "Wan2.2-I2V-A14B-4steps-lora-rank64-Seko-V1/high_noise_model.safetensors",
    "Wan2.2-I2V-A14B-4steps-lora-rank64-Seko-V1/low_noise_model.safetensors",
):
    print("ophalen:", pad, flush=True)
    print(hf_hub_download(LORA, pad), flush=True)

print("ophalen: configuratie en VAE van Wan-AI/Wan2.2-I2V-A14B-Diffusers", flush=True)
print(
    snapshot_download(
        "Wan-AI/Wan2.2-I2V-A14B-Diffusers",
        allow_patterns=[
            "model_index.json",
            "scheduler/*",
            "tokenizer/*",
            "text_encoder/config.json",
            "transformer/config.json",
            "transformer_2/config.json",
            "vae/*",
        ],
    ),
    flush=True,
)
print("klaar", flush=True)
