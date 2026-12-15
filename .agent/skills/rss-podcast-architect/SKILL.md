---
name: rss-podcast-architect
description: Estándares de arquitectura, audio y CI/CD para el pipeline de podcast RSS diario en GitHub Pages.
---
- Python 3.12+, código tipado y limpio.
- Dependencias en `requirements.txt`: `google-genai>=1.0.0`, `pydantic>=2.0.0`, `feedparser>=6.0.11`, `edge-tts>=7.3.1`, `python-dotenv>=1.0.0` (nunca fijar `edge-tts` < 7.3.1).
- Ingesta RSS separada en dos grupos (`AI_FEEDS` y `SEC_FEEDS`) con timeout 15s, User-Agent explícito y deduplicación por URL en `dist/metadata.json`.
- Audio: motor principal `gemini-3.8-flash-tts` multi-speaker (`v1beta`, `audio/l16` PCM `s16le` 24kHz mono) agrupando cada bloque en chunks de 6 a 8 turnos (máx. ~450 palabras) con reintentos + backoff ante errores 429/503 y pausa entre chunks; fallback automático por chunk a `edge-tts` (`+0%`) si Gemini TTS falla definitivamente; pausa de 220ms entre chunks y 800ms entre bloques (IA y Ciberseguridad), y concatenación con `ffmpeg` aplicando `loudnorm=I=-16:TP=-1.5:LRA=11`, mono (`-ac 1`), 24kHz, MP3 64kbps.
- Retención: máximo 14 episodios en `dist/episodes/` y 400 URLs en `seen_urls`.
- Feed RSS 2.0 válido (`"IA y Ciberseguridad al Día"`) con namespace `itunes` (`itunes:duration`, `itunes:author`, `itunes:explicit`) y `<enclosure>` con tamaño exacto en bytes.
- Flag CLI `--dry-run`: descarga noticias y genera guion de ambos bloques en consola sin sintetizar audio ni modificar `dist/`.
- Deploy en GitHub Actions mediante rama huérfana (`orphan`) `gh-pages` con `.nojekyll`.
