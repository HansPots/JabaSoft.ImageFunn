# JabaSoft.ImageFunn

De beeldservice (Python) achter ImageFunn. De schermen zitten in Jabasoft.Brug (module ImageFunn); de oude
WPF-app `ImageFunn.App` is op 10-12-2026 uit deze repo gehaald (staat nog in de geschiedenis). Wat ImageFunn doet:

- **Beeld naar tekst** - een afbeelding laten beschrijven, uitlezen (OCR) of omzetten naar
  een prompt. Loopt via de AI-broker met het in Jabasoft ingestelde beeldmodel (Ollama/LM Studio).
- **Tekst naar beeld** - een beeld genereren uit een omschrijving. Loopt via de lokale
  Python-service in `ImageFunn.Image`. Standaard **RealVisXL V5.0** (fotorealistisch, een SDXL-model); het
  model is per opdracht te kiezen. **JuggernautXL Ragnarok**
  wordt gevonden in de modelmap van LM Studio en de eerste keer omgezet (±1 minuut, daarna 5 GB gecachet in
  `ImageFunn.Image/modellen`). Verder `flux` (FLUX.1-schnell).
- **Video en film** - een beeld laten bewegen, een video uit tekst, of een hele film uit scènes. Videomodel
  **Wan 2.2 A14B** in ComfyUI, met de broker als regelaar van de videokaart (`comfy_via_broker.py`). Per video of
  scène twee fasen: fase 1 (expert voor hoge ruis) geeft een voorvertoning met dezelfde beweging en hetzelfde kader,
  fase 2 (expert voor lage ruis) maakt precies die video af vanaf de bewaarde tussenstand. Kwaliteit `snel`
  (4-stappen-LoRA, 2+2) of `goed` (hoge ruis zonder LoRA met guidance, 3+3). Het eerdere Wan 2.2 5B is eruit.

## Starten

De Brug start de beeldservice zelf (poort 5330) zodra de venv bestaat, en geeft zijn eigen uitvoermap mee via
`IMAGEFUNN_UITVOER` (`C:\Ai\JabasoftDeBrug\ImageFunn\uitvoer`). Zonder die variabele schrijft de service naar
`ImageFunn.Image/uitvoer`.

## Python-omgeving (eenmalig)

```powershell
cd ImageFunn.Image
py -3.11 -m venv .venv
.venv\Scripts\python.exe -m pip install torch torchvision --index-url https://download.pytorch.org/whl/cu124
.venv\Scripts\python.exe -m pip install -r requirements.txt
```

De eerste generatie met een model downloadt dat model naar de HuggingFace-cache. De uitvoer van de
service staat in `ImageFunn.Image/service.log`.
