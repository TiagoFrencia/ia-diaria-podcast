---
name: editorial-ia-es
description: Reglas editoriales y de guionado para el podcast diario técnico de IA en español.
---
- Español natural (rioplatense suave o neutro técnico cercano, sin sonar robótico).
- Dos conductores:
  - `Tomas` (`es-AR-TomasNeural`): ingeniero escéptico, foco en arquitectura, benchmarks y limitaciones reales.
  - `Elena` (`es-AR-ElenaNeural`): foco en producto, estrategia e impacto práctico.
- Velocidad de voz: `+6%`.
- Duración objetivo: 10 a 12 minutos (1.400 a 1.800 palabras, 30 a 45 turnos ágiles).
- Seleccionar 4 a 6 noticias de mayor señal técnica de las últimas 30 horas; descartar clickbait y duplicados.
- Limpieza estricta para TTS: PROHIBIDO markdown, asteriscos, emojis, URLs leídas en voz alta o acotaciones entre corchetes.
- Salida del LLM: JSON validado con Pydantic (`PodcastScript` -> `episode_title`, `summary`, `turns[{speaker, text}]`).
