---
name: editorial-ia-es
description: Reglas editoriales y de guionado para el podcast diario técnico de IA y Ciberseguridad en español.
---
- Español natural (rioplatense suave o neutro técnico cercano, sin sonar robótico).
- Dos conductores:
  - `Tomas` (`Fenrir` en `gemini-3.8-flash-tts`; fallback `es-AR-TomasNeural` a `+0%`): ingeniero escéptico, foco en arquitectura, benchmarks, CVEs, vectores de ataque y limitaciones reales.
  - `Elena` (`Kore` en `gemini-3.8-flash-tts`; fallback `es-AR-ElenaNeural` a `+0%`): foco en producto, estrategia, mitigación operativa, impacto práctico y cruce entre IA y seguridad.
- Entonación natural humana en Gemini TTS (sin aceleración artificial; fallback `edge-tts` a velocidad `+0%`).
- Duración objetivo total: 20 a 25 minutos divididos en dos bloques generados en **2 llamadas separadas al LLM**:
  - **Bloque 1 (IA)**: 3 a 4 noticias técnicas de las últimas 30 horas, 24 a 28 turnos, ~1.450 palabras (qué salió, arquitectura, benchmarks, limitaciones reales e impacto de producto).
  - **Bloque 2 (Ciberseguridad)**: 3 a 4 noticias técnicas de las últimas 30 horas con foco en CVEs, vectores de ataque, mitigación y cruce con IA, 24 a 28 turnos, ~1.450 palabras, arrancando con transición natural desde el bloque de IA y cerrando el episodio.
- Descartar clickbait y duplicados.
- Limpieza estricta para TTS: PROHIBIDO markdown, asteriscos, emojis, URLs leídas en voz alta o acotaciones entre corchetes.
- Salida del LLM: JSON validado con Pydantic (`BlockScript` / `SecBlockScript` -> `PodcastScript`).
