from __future__ import annotations

import argparse
import asyncio
import base64
import email.utils
import html
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal, TypeVar

import edge_tts
import feedparser
from dotenv import load_dotenv
from google import genai
from google.genai import types
from pydantic import BaseModel, Field

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("ia-diaria-podcast")

ARGENTINA_TZ = timezone(timedelta(hours=-3))
USER_AGENT = "IADiariaPodcast/1.0 (+https://github.com/ia-diaria-podcast)"
HTTP_TIMEOUT_SECONDS = 15
MAX_EPISODES = 14
MAX_SEEN_URLS = 400
PRIMARY_WINDOW_HOURS = 30
FALLBACK_WINDOW_HOURS = 72
MIN_ARTICLES_PER_BLOCK = 3
MAX_ARTICLES_PER_BLOCK = 20
BLOCK_MIN_TURNS = 24
BLOCK_TARGET_WORDS = 1350
BLOCK_ACCEPTABLE_WORDS = 1150
DEFAULT_FALLBACK_MODELS: tuple[str, ...] = (
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
)

PODCAST_TITLE = "IA y Ciberseguridad al Día"
PODCAST_AUTHOR = "Tomás y Elena"
PODCAST_DESCRIPTION = (
    "Podcast diario técnico de inteligencia artificial y ciberseguridad en español: "
    "arquitectura, benchmarks, CVEs, vectores de ataque, mitigación e impacto práctico."
)
PODCAST_LANGUAGE = "es"

GEMINI_TTS_MODEL = "gemini-3.8-flash-tts"
GEMINI_VOICE_MAP: dict[str, str] = {
    "Tomas": "Fenrir",
    "Elena": "Kore",
}
TTS_STYLE_INSTRUCTION = (
    "Leé este diálogo de podcast técnico en español rioplatense/neutro natural, "
    "conversacional, ágil y cálido, con entonación humana y sin sonar robótico"
)
TTS_SPEAKER_STYLES: dict[str, str] = {
    "Tomas": f"{TTS_STYLE_INSTRUCTION}; tono masculino analítico, cercano y natural",
    "Elena": f"{TTS_STYLE_INSTRUCTION}; tono femenino cálido, claro y dinámico",
}
EDGE_VOICE_MAP: dict[str, str] = {
    "Tomas": "es-AR-TomasNeural",
    "Elena": "es-AR-ElenaNeural",
}
EDGE_VOICE_RATE = "+0%"
TTS_CHUNK_MAX_TURNS = 8
TTS_CHUNK_MAX_WORDS = 450
TTS_CHUNK_DELAY_SECONDS = 3.0
TTS_MAX_RETRIES = 4

AI_FEEDS: list[tuple[str, str]] = [
    (
        "Hacker News AI",
        "https://hnrss.org/newest?q=AI+OR+LLM+OR+Claude+OR+Gemini+OR+OpenAI+OR+Qwen&points=80",
    ),
    ("Hugging Face", "https://huggingface.co/blog/feed.xml"),
    ("OpenAI", "https://openai.com/news/rss.xml"),
    ("Google AI", "https://blog.google/technology/ai/rss/"),
    ("Ars Technica AI", "https://arstechnica.com/ai/feed/"),
    (
        "The Verge AI",
        "https://www.theverge.com/rss/ai-artificial-intelligence/index.xml",
    ),
]

SEC_FEEDS: list[tuple[str, str]] = [
    ("The Hacker News", "https://feeds.feedburner.com/TheHackersNews"),
    ("BleepingComputer", "https://www.bleepingcomputer.com/feed/"),
    ("Krebs on Security", "https://krebsonsecurity.com/feed/"),
    ("Una al Día - Hispasec", "https://unaaldia.hispasec.com/feed"),
]

_COMMON_TTS_RULES = """REGLAS EDITORIALES Y LIMPIEZA TTS:
- Idioma y tono: Español natural (rioplatense suave o neutro técnico cercano), conversacional, ágil y preciso, sin sonar robótico.
- Conductores (alternar dinámicamente):
  - "Tomas": ingeniero escéptico. Foco en arquitectura, benchmarks, CVEs, vectores de ataque, latencia, costos y limitaciones reales.
  - "Elena": producto, estrategia, adopción empresarial, mitigación operativa, impacto práctico y ecosistema.
- LIMPIEZA ESTRICTA PARA TTS (Text-to-Speech):
  - PROHIBIDO usar markdown (nada de **, *, _, #, `, listas con guiones).
  - PROHIBIDO usar emojis.
  - PROHIBIDO incluir URLs o leer enlaces en voz alta.
  - PROHIBIDO incluir acotaciones escénicas o sonidos entre corchetes o paréntesis como [ríe], [pausa], (suspiro) o nombres de hablantes dentro del texto.
  - Escribí números, porcentajes, versiones, CVEs y siglas de forma natural para ser leída en voz alta."""

AI_BLOCK_SYSTEM_PROMPT = f"""Eres el guionista principal del Bloque 1 (Inteligencia Artificial) de "IA y Ciberseguridad al Día".

OBJETIVO DEL BLOQUE 1 (IA):
- Seleccioná 4 noticias de mayor señal técnica dentro del lote de IA (descartá clickbait y duplicados).
- Desarrollá CADA noticia con 6 a 7 turnos alternados cubriendo: qué salió, cómo funciona técnicamente (arquitectura, inferencia/entrenamiento, benchmarks, costos), limitaciones reales planteadas por Tomas e impacto de producto/estrategia debatido con Elena.
- Apertura: presentá brevemente el podcast "IA y Ciberseguridad al Día", la fecha y adelantá que hoy arrancan con IA antes de pasar al bloque de ciberseguridad.
- Cierre del bloque: NO te despidas del episodio; cerrá el bloque de IA dejando el pie listo para pasar al bloque de ciberseguridad tras una breve pausa.
- Extensión OBLIGATORIA: entre 24 y 28 turnos ágiles y alrededor de 1.450 palabras (mínimo estricto: 24 turnos y 1.350 palabras; apuntá a 55-75 palabras por turno con contenido técnico denso).

{_COMMON_TTS_RULES}
- Respondé únicamente con JSON válido acorde al esquema (`block_title`, `block_summary`, `turns`)."""

SEC_BLOCK_SYSTEM_PROMPT = f"""Eres el guionista principal del Bloque 2 (Ciberseguridad) de "IA y Ciberseguridad al Día".

OBJETIVO DEL BLOQUE 2 (CIBERSEGURIDAD):
- Seleccioná 4 noticias técnicas de ciberseguridad del lote recibido (descartá clickbait y duplicados).
- Foco técnico obligatorio en cada noticia (6 a 7 turnos por noticia): CVEs o vulnerabilidades concretas si existen, vectores de ataque, impacto operativo, estrategias reales de mitigación/parcheo y cruce con inteligencia artificial (automatización ofensiva/defensiva, phishing o agentes) cuando aplique.
- Transición inicial: el primer turno DEBE arrancar con una transición natural retomando brevemente el cierre del bloque anterior de IA para conectar ambos mundos sin repetir la bienvenida inicial del programa.
- Cierre del bloque: cerrá el episodio completo con una despedida breve y natural de Tomas y Elena hasta mañana.
- Extensión OBLIGATORIA: entre 24 y 28 turnos ágiles y alrededor de 1.450 palabras (mínimo estricto: 24 turnos y 1.350 palabras; apuntá a 55-75 palabras por turno con detalle técnico real).
- Además generá `episode_title`: un título atractivo y conciso para el episodio completo que integre los temas clave de IA y Ciberseguridad del día.

{_COMMON_TTS_RULES}
- Respondé únicamente con JSON válido acorde al esquema (`episode_title`, `block_title`, `block_summary`, `turns`)."""


class DialogueTurn(BaseModel):
    speaker: Literal["Tomas", "Elena"]
    text: str = Field(
        ...,
        min_length=1,
        description="Intervención conversacional limpia para TTS (sin markdown, emojis, URLs ni acotaciones). Apuntar a 55-80 palabras por turno con detalle técnico real.",
    )


class BlockScript(BaseModel):
    block_title: str = Field(..., min_length=5, max_length=300)
    block_summary: str = Field(..., min_length=20, max_length=1200)
    turns: list[DialogueTurn] = Field(
        ...,
        min_length=BLOCK_MIN_TURNS,
        description="Entre 24 y 28 turnos ágiles alternando entre Tomas y Elena (mínimo 24 turnos) sumando alrededor de 1.450 palabras.",
    )


class SecBlockScript(BlockScript):
    episode_title: str = Field(
        ...,
        min_length=5,
        max_length=300,
        description="Título integrado del episodio completo cubriendo el bloque de IA y el de Ciberseguridad.",
    )


class PodcastScript(BaseModel):
    episode_title: str = Field(..., min_length=5, max_length=300)
    summary: str = Field(..., min_length=20, max_length=2500)
    turns: list[DialogueTurn] = Field(..., min_length=BLOCK_MIN_TURNS * 2)


TBlock = TypeVar("TBlock", bound=BlockScript)


@dataclass(frozen=True)
class NewsItem:
    source: str
    title: str
    url: str
    normalized_url: str
    published_at: datetime
    summary: str


def normalize_url(raw_url: str) -> str:
    """Normalize a URL by removing tracking query params, fragments, and trailing slashes."""
    parsed = urllib.parse.urlsplit(raw_url.strip())
    filtered_query = [
        (k, v)
        for k, v in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
        if not k.lower().startswith("utm_")
        and k.lower() not in {"ref", "source", "fbclid", "gclid", "mc_cid", "mc_eid"}
    ]
    clean_query = urllib.parse.urlencode(filtered_query)
    clean_path = parsed.path.rstrip("/") or "/"
    return urllib.parse.urlunsplit(
        (parsed.scheme.lower(), parsed.netloc.lower(), clean_path, clean_query, "")
    )


def strip_html(raw_html: str) -> str:
    """Strip HTML tags and collapse whitespace."""
    if not raw_html:
        return ""
    text = html.unescape(raw_html)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def sanitize_tts_text(text: str) -> str:
    """Remove markdown, bracketed stage directions, URLs, and emojis for clean TTS."""
    cleaned = text
    cleaned = re.sub(r"\[[^\]]*\]", "", cleaned)
    cleaned = re.sub(r"https?://\S+", "", cleaned)
    cleaned = re.sub(r"www\.\S+", "", cleaned)
    cleaned = re.sub(r"(\*\*|__|\*|_|`|#+)", "", cleaned)
    cleaned = re.sub(r"^\s*[-•*]\s+", "", cleaned, flags=re.MULTILINE)
    # Remove common emoji/symbol unicode ranges
    cleaned = re.sub(
        r"[\U0001F300-\U0001FAFF\U00002700-\U000027BF\U00002600-\U000026FF]+",
        "",
        cleaned,
    )
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def parse_entry_datetime(entry: Any, fallback: datetime) -> datetime:
    """Extract a UTC-aware datetime from a feedparser entry."""
    for attr in ("published_parsed", "updated_parsed", "created_parsed"):
        parsed_struct = getattr(entry, attr, None)
        if parsed_struct:
            try:
                timestamp = time.mktime(parsed_struct)
                return datetime.fromtimestamp(timestamp, tz=timezone.utc)
            except (OverflowError, ValueError, TypeError):
                continue
    for attr in ("published", "updated"):
        raw = getattr(entry, attr, None)
        if isinstance(raw, str) and raw.strip():
            try:
                dt = email.utils.parsedate_to_datetime(raw)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return dt.astimezone(timezone.utc)
            except (TypeError, ValueError):
                continue
    return fallback


def fetch_single_feed(source_name: str, feed_url: str) -> list[NewsItem]:
    """Fetch and parse a single RSS/Atom feed with explicit timeout and User-Agent."""
    req = urllib.request.Request(
        feed_url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
        },
    )
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SECONDS) as resp:
        raw_bytes = resp.read()

    parsed = feedparser.parse(raw_bytes)
    if getattr(parsed, "bozo", False) and not getattr(parsed, "entries", None):
        raise ValueError(f"Feed malformado: {getattr(parsed, 'bozo_exception', 'error desconocido')}")

    now_utc = datetime.now(timezone.utc)
    items: list[NewsItem] = []
    for entry in parsed.entries:
        title = strip_html(getattr(entry, "title", ""))
        link = (getattr(entry, "link", "") or "").strip()
        if not title or not link:
            continue

        raw_summary = ""
        if getattr(entry, "summary", None):
            raw_summary = entry.summary
        elif getattr(entry, "description", None):
            raw_summary = entry.description
        elif getattr(entry, "content", None):
            raw_summary = entry.content[0].get("value", "")

        summary = strip_html(raw_summary)[:600]
        published_at = parse_entry_datetime(entry, fallback=now_utc)
        items.append(
            NewsItem(
                source=source_name,
                title=title,
                url=link,
                normalized_url=normalize_url(link),
                published_at=published_at,
                summary=summary,
            )
        )
    return items


def select_diverse_articles(items: list[NewsItem], limit: int) -> list[NewsItem]:
    """Sort articles newest-first while ensuring source diversity up to limit."""
    sorted_items = sorted(items, key=lambda item: item.published_at, reverse=True)
    by_source: dict[str, list[NewsItem]] = {}
    for item in sorted_items:
        by_source.setdefault(item.source, []).append(item)

    selected: list[NewsItem] = []
    seen_urls: set[str] = set()
    # Round-robin across sources first so one noisy feed doesn't crowd out the rest
    while len(selected) < limit and any(by_source.values()):
        for source in list(by_source.keys()):
            queue = by_source[source]
            if not queue:
                continue
            candidate = queue.pop(0)
            if candidate.normalized_url not in seen_urls:
                selected.append(candidate)
                seen_urls.add(candidate.normalized_url)
                if len(selected) >= limit:
                    break
    return sorted(selected, key=lambda item: item.published_at, reverse=True)


def fetch_news(
    feeds: list[tuple[str, str]],
    category_label: str,
    seen_urls: set[str],
    force: bool = False,
) -> list[NewsItem]:
    """Download news from a feed group, filter by recency, and deduplicate."""
    all_items: list[NewsItem] = []
    for source_name, feed_url in feeds:
        try:
            feed_items = fetch_single_feed(source_name, feed_url)
            logger.info("[%s] Feed '%s': %d entradas leídas.", category_label, source_name, len(feed_items))
            all_items.extend(feed_items)
        except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
            logger.warning("[%s] No se pudo leer el feed '%s': %s", category_label, source_name, exc)

    if not all_items:
        raise RuntimeError(f"Todos los feeds de {category_label} fallaron o no devolvieron entradas.")

    dedup_batch: dict[str, NewsItem] = {}
    for item in sorted(all_items, key=lambda x: x.published_at, reverse=True):
        dedup_batch.setdefault(item.normalized_url, item)
    unique_items = list(dedup_batch.values())

    now_utc = datetime.now(timezone.utc)
    cutoff_primary = now_utc - timedelta(hours=PRIMARY_WINDOW_HOURS)
    recent_primary = [item for item in unique_items if item.published_at >= cutoff_primary]
    unseen_primary = [
        item for item in recent_primary if item.normalized_url not in seen_urls
    ]

    if len(unseen_primary) >= MIN_ARTICLES_PER_BLOCK:
        return select_diverse_articles(unseen_primary, MAX_ARTICLES_PER_BLOCK)

    cutoff_fallback = now_utc - timedelta(hours=FALLBACK_WINDOW_HOURS)
    recent_fallback = [item for item in unique_items if item.published_at >= cutoff_fallback]
    unseen_fallback = [
        item for item in recent_fallback if item.normalized_url not in seen_urls
    ]

    if unseen_fallback:
        logger.warning(
            "[%s] Solo %d noticias nuevas en las últimas %dh; ampliando ventana a %dh (%d noticias).",
            category_label,
            len(unseen_primary),
            PRIMARY_WINDOW_HOURS,
            FALLBACK_WINDOW_HOURS,
            len(unseen_fallback),
        )
        if len(unseen_fallback) >= MIN_ARTICLES_PER_BLOCK or not force:
            return select_diverse_articles(unseen_fallback, MAX_ARTICLES_PER_BLOCK)

    if force and recent_primary:
        logger.warning(
            "[%s] Modo --force activo con pocas URLs inéditas: reutilizando noticias de las últimas %dh.",
            category_label,
            PRIMARY_WINDOW_HOURS,
        )
        return select_diverse_articles(recent_primary, MAX_ARTICLES_PER_BLOCK)

    if force and recent_fallback:
        logger.warning(
            "[%s] Modo --force activo: reutilizando noticias de las últimas %dh.",
            category_label,
            FALLBACK_WINDOW_HOURS,
        )
        return select_diverse_articles(recent_fallback, MAX_ARTICLES_PER_BLOCK)

    return select_diverse_articles(unseen_primary or unseen_fallback, MAX_ARTICLES_PER_BLOCK)


def load_metadata(metadata_path: Path) -> dict[str, Any]:
    """Load dist/metadata.json safely if it exists."""
    if not metadata_path.exists():
        return {"seen_urls": [], "episodes": []}
    try:
        data = json.loads(metadata_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {"seen_urls": [], "episodes": []}
        data.setdefault("seen_urls", [])
        data.setdefault("episodes", [])
        return data
    except (json.JSONDecodeError, OSError) as exc:
        logger.warning("No se pudo leer %s (%s); iniciando metadatos vacíos.", metadata_path, exc)
        return {"seen_urls": [], "episodes": []}


def format_articles_block(articles: list[NewsItem]) -> str:
    """Render candidate news items as numbered prompt lines."""
    lines: list[str] = []
    for idx, item in enumerate(articles, start=1):
        pub_ar = item.published_at.astimezone(ARGENTINA_TZ).strftime("%Y-%m-%d %H:%M ART")
        lines.append(
            f"{idx}. [{item.source}] ({pub_ar}) {item.title}\n"
            f"   URL: {item.url}\n"
            f"   Resumen: {item.summary or 'Sin resumen adicional.'}"
        )
    return "\n".join(lines)


def build_ai_block_prompt(articles: list[NewsItem], today_str: str) -> str:
    """Build prompt for Block 1 (AI)."""
    return "\n".join(
        [
            f"Fecha del episodio: {today_str} (hora Argentina).",
            f"Este es el BLOQUE 1 (Inteligencia Artificial). Tenés {len(articles)} noticias candidatas.",
            (
                "Seleccioná 4 noticias de mayor señal técnica (6-7 turnos cada una), evitá duplicados y generá "
                "entre 24 y 28 turnos alternados (~1.450 palabras totales, mínimo 24 turnos y 1.350 palabras) "
                "con análisis profundo de arquitectura, benchmarks, limitaciones reales e impacto de producto."
            ),
            "",
            "NOTICIAS CANDIDATAS DE IA:",
            format_articles_block(articles),
        ]
    )


def build_sec_block_prompt(
    articles: list[NewsItem],
    today_str: str,
    ai_block: BlockScript,
) -> str:
    """Build prompt for Block 2 (Cybersecurity) with transition context from Block 1."""
    last_speaker = ai_block.turns[-1].speaker
    next_speaker = "Elena" if last_speaker == "Tomas" else "Tomas"
    return "\n".join(
        [
            f"Fecha del episodio: {today_str} (hora Argentina).",
            "CONTEXTO DEL BLOQUE 1 (IA) YA GRABADO:",
            f"- Título del bloque IA: {ai_block.block_title}",
            f"- Resumen del bloque IA: {ai_block.block_summary}",
            f"- Último hablante del bloque IA: {last_speaker} (arrancá preferentemente con {next_speaker} haciendo una transición natural hacia Ciberseguridad).",
            "",
            f"Este es el BLOQUE 2 (Ciberseguridad). Tenés {len(articles)} noticias candidatas.",
            (
                "Seleccioná 4 noticias técnicas (6-7 turnos cada una), evitá duplicados y generá entre 24 y 28 turnos alternados "
                "(~1.450 palabras totales, mínimo 24 turnos y 1.350 palabras) con foco técnico en CVEs, "
                "vectores de ataque, mitigación y cruce con IA. Cerrá el episodio completo al final."
            ),
            "",
            "NOTICIAS CANDIDATAS DE CIBERSEGURIDAD:",
            format_articles_block(articles),
        ]
    )


def generate_block_script(
    client: genai.Client,
    candidate_models: list[str],
    schema_cls: type[TBlock],
    system_prompt: str,
    base_prompt: str,
    block_label: str,
) -> tuple[TBlock, str]:
    """Call Gemini Interactions API for one podcast block with fallback models and length validation."""
    schema = schema_cls.model_json_schema()
    last_exc: Exception | None = None
    best_result: tuple[TBlock, str, int] | None = None

    for candidate in candidate_models:
        feedback_suffix = ""
        max_attempts = 3
        attempt = 1
        while attempt <= max_attempts:
            try:
                logger.info(
                    "[%s] Generando guion con %s (intento %d/%d)...",
                    block_label,
                    candidate,
                    attempt,
                    max_attempts,
                )
                interaction = client.interactions.create(
                    model=candidate,
                    system_instruction=system_prompt,
                    input=base_prompt + feedback_suffix,
                    response_format={
                        "type": "text",
                        "mime_type": "application/json",
                        "schema": schema,
                    },
                    generation_config={
                        "temperature": 0.7,
                        "max_output_tokens": 8192,
                    },
                    store=False,
                )
                raw_json = interaction.output_text
                if not raw_json:
                    raise ValueError("Gemini devolvió una respuesta vacía.")

                parsed = schema_cls.model_validate_json(raw_json)
                cleaned_turns: list[DialogueTurn] = []
                for turn in parsed.turns:
                    clean_text = sanitize_tts_text(turn.text)
                    if clean_text:
                        cleaned_turns.append(
                            DialogueTurn(speaker=turn.speaker, text=clean_text)
                        )

                if len(cleaned_turns) < BLOCK_MIN_TURNS:
                    feedback_suffix = (
                        f"\n\nCORRECCIÓN OBLIGATORIA: tras limpiar los textos quedaron {len(cleaned_turns)} turnos. "
                        f"Generá entre 24 y 28 turnos válidos y al menos 1.450 palabras."
                    )
                    raise ValueError(
                        f"Bloque {block_label} con pocos turnos válidos ({len(cleaned_turns)} < {BLOCK_MIN_TURNS})."
                    )

                update_data: dict[str, Any] = {
                    "block_title": sanitize_tts_text(parsed.block_title),
                    "block_summary": sanitize_tts_text(parsed.block_summary),
                    "turns": cleaned_turns,
                }
                if isinstance(parsed, SecBlockScript):
                    update_data["episode_title"] = sanitize_tts_text(parsed.episode_title)

                sanitized_block = parsed.model_copy(update=update_data)
                total_words = sum(len(turn.text.split()) for turn in cleaned_turns)

                if total_words >= BLOCK_ACCEPTABLE_WORDS and (
                    best_result is None or total_words > best_result[2]
                ):
                    best_result = (sanitized_block, candidate, total_words)

                if total_words >= BLOCK_TARGET_WORDS:
                    return sanitized_block, candidate

                feedback_suffix = (
                    f"\n\nCORRECCIÓN OBLIGATORIA: tu respuesta anterior tuvo {len(cleaned_turns)} turnos "
                    f"pero solo {total_words} palabras. Expandí cada una de las 4 noticias con más detalle técnico, "
                    "repreguntas y debate entre Tomas y Elena para superar obligatoriamente las 1.450 palabras."
                )
                raise ValueError(
                    f"Bloque {block_label} demasiado corto ({len(cleaned_turns)} turnos, {total_words} palabras; "
                    f"objetivo {BLOCK_TARGET_WORDS} palabras)."
                )
            except Exception as exc:
                last_exc = exc
                is_validation_or_length = isinstance(exc, ValueError)
                logger.warning(
                    "[%s] Fallo con modelo %s (intento %d/%d): %s",
                    block_label,
                    candidate,
                    attempt,
                    max_attempts,
                    exc,
                )
                if not is_validation_or_length and attempt >= 2:
                    break
                if attempt < max_attempts:
                    time.sleep(2)
            attempt += 1

    if best_result is not None:
        logger.warning(
            "[%s] Ningún intento alcanzó %d palabras; usando el mejor candidato válido (%s, %d palabras).",
            block_label,
            BLOCK_TARGET_WORDS,
            best_result[1],
            best_result[2],
        )
        return best_result[0], best_result[1]

    raise RuntimeError(
        f"No se pudo generar el bloque {block_label} con ninguno de los modelos "
        f"({', '.join(candidate_models)}): {last_exc}"
    )


def generate_episode_script(
    api_key: str,
    model_name: str,
    ai_articles: list[NewsItem],
    sec_articles: list[NewsItem],
    today_str: str,
    fallback_models: tuple[str, ...] = DEFAULT_FALLBACK_MODELS,
) -> tuple[PodcastScript, list[list[DialogueTurn]], list[str]]:
    """Generate the 2-block episode script via two separate LLM calls."""
    client = genai.Client(
        api_key=api_key,
        http_options=types.HttpOptions(
            timeout=45_000,
            retry_options=types.HttpRetryOptions(attempts=1),
        ),
    )
    candidate_models = list(dict.fromkeys([model_name, *fallback_models]))

    ai_block, ai_model = generate_block_script(
        client=client,
        candidate_models=candidate_models,
        schema_cls=BlockScript,
        system_prompt=AI_BLOCK_SYSTEM_PROMPT,
        base_prompt=build_ai_block_prompt(ai_articles, today_str),
        block_label="IA",
    )

    sec_block, sec_model = generate_block_script(
        client=client,
        candidate_models=candidate_models,
        schema_cls=SecBlockScript,
        system_prompt=SEC_BLOCK_SYSTEM_PROMPT,
        base_prompt=build_sec_block_prompt(sec_articles, today_str, ai_block),
        block_label="Ciberseguridad",
    )

    combined_summary = (
        f"IA: {ai_block.block_summary} | Ciberseguridad: {sec_block.block_summary}"
    )
    combined_turns = [*ai_block.turns, *sec_block.turns]
    script = PodcastScript(
        episode_title=sec_block.episode_title,
        summary=combined_summary,
        turns=combined_turns,
    )
    return script, [ai_block.turns, sec_block.turns], [ai_model, sec_model]


def chunk_turns(
    turns: list[DialogueTurn],
    max_turns: int = TTS_CHUNK_MAX_TURNS,
    max_words: int = TTS_CHUNK_MAX_WORDS,
) -> list[list[DialogueTurn]]:
    """Group turns into multi-speaker chunks of 6-8 turns (~450 words max per chunk)."""
    chunks: list[list[DialogueTurn]] = []
    current_chunk: list[DialogueTurn] = []
    current_words = 0

    for turn in turns:
        turn_words = len(turn.text.split())
        would_exceed_turns = len(current_chunk) >= max_turns
        would_exceed_words = current_chunk and (current_words + turn_words > max_words)
        if would_exceed_turns or would_exceed_words:
            chunks.append(current_chunk)
            current_chunk = []
            current_words = 0
        current_chunk.append(turn)
        current_words += turn_words

    if current_chunk:
        if len(current_chunk) <= 2 and chunks:
            prev_words = sum(len(t.text.split()) for t in chunks[-1])
            if len(chunks[-1]) + len(current_chunk) <= 9 and prev_words + current_words <= 550:
                chunks[-1].extend(current_chunk)
                return chunks
        chunks.append(current_chunk)

    return chunks


def run_subprocess(cmd: list[str]) -> str:
    """Execute a subprocess and raise a clear error on non-zero exit code."""
    result = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"Comando falló ({result.returncode}): {' '.join(cmd)}\n{result.stderr.strip()}"
        )
    return result.stdout.strip()


def create_silence_wav(output_path: Path, duration_seconds: float) -> None:
    """Create a silent mono 24kHz PCM WAV clip of the requested duration."""
    run_subprocess(
        [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=24000:cl=mono",
            "-t",
            f"{duration_seconds:.2f}",
            "-ar",
            "24000",
            "-ac",
            "1",
            "-c:a",
            "pcm_s16le",
            str(output_path),
        ]
    )


def synthesize_chunk_gemini_tts(
    tts_client: genai.Client,
    tts_model: str,
    chunk: list[DialogueTurn],
    chunk_wav: Path,
    work_dir: Path,
    chunk_label: str,
) -> None:
    """Synthesize a multi-speaker dialogue chunk using Gemini 3.8 Flash TTS (v1beta)."""
    content = [
        {
            "type": "text",
            "text": turn.text,
            "annotations": [
                {
                    "type": "speech_metadata",
                    "speaker": turn.speaker,
                    "style": TTS_SPEAKER_STYLES[turn.speaker],
                }
            ],
        }
        for turn in chunk
    ]
    speech_speakers = [
        {"speaker": speaker, "voice": voice}
        for speaker, voice in GEMINI_VOICE_MAP.items()
    ]
    retry_delays = (5, 15, 30)
    last_exc: Exception | None = None

    for attempt in range(1, TTS_MAX_RETRIES + 1):
        try:
            logger.info(
                "[TTS] %s (%d turnos, %d palabras) -> %s (intento %d/%d)...",
                chunk_label,
                len(chunk),
                sum(len(t.text.split()) for t in chunk),
                tts_model,
                attempt,
                TTS_MAX_RETRIES,
            )
            interaction = tts_client.interactions.create(
                model=tts_model,
                input=[{"type": "user_input", "content": content}],
                response_format={
                    "type": "audio",
                    "mime_type": "audio/l16",
                    "sample_rate": 24000,
                },
                generation_config={
                    "speech_config": {
                        "speakers": speech_speakers,
                    }
                },
                store=False,
            )
            output_audio = getattr(interaction, "output_audio", None)
            audio_b64 = getattr(output_audio, "data", None) if output_audio else None
            if not audio_b64:
                raise ValueError("Gemini TTS devolvió output_audio vacío.")

            raw_bytes = base64.b64decode(audio_b64)
            if not raw_bytes:
                raise ValueError("Gemini TTS devolvió 0 bytes de audio.")

            if raw_bytes[:4] == b"RIFF":
                raw_path = work_dir / f"{chunk_wav.stem}_raw.wav"
                raw_path.write_bytes(raw_bytes)
                run_subprocess(
                    [
                        "ffmpeg",
                        "-y",
                        "-i",
                        str(raw_path),
                        "-ar",
                        "24000",
                        "-ac",
                        "1",
                        "-c:a",
                        "pcm_s16le",
                        str(chunk_wav),
                    ]
                )
            else:
                pcm_path = work_dir / f"{chunk_wav.stem}.pcm"
                pcm_path.write_bytes(raw_bytes)
                run_subprocess(
                    [
                        "ffmpeg",
                        "-y",
                        "-f",
                        "s16le",
                        "-ar",
                        "24000",
                        "-ac",
                        "1",
                        "-i",
                        str(pcm_path),
                        "-ar",
                        "24000",
                        "-ac",
                        "1",
                        "-c:a",
                        "pcm_s16le",
                        str(chunk_wav),
                    ]
                )

            if not chunk_wav.exists() or chunk_wav.stat().st_size <= 44:
                raise RuntimeError("El archivo WAV convertido resultó vacío.")
            return
        except Exception as exc:
            last_exc = exc
            logger.warning(
                "[TTS] %s fallo en %s (intento %d/%d): %s",
                chunk_label,
                tts_model,
                attempt,
                TTS_MAX_RETRIES,
                exc,
            )
            if attempt < TTS_MAX_RETRIES:
                delay = retry_delays[min(attempt - 1, len(retry_delays) - 1)]
                time.sleep(delay)

    raise RuntimeError(
        f"Gemini TTS falló definitivamente en {chunk_label} tras {TTS_MAX_RETRIES} intentos: {last_exc}"
    )


async def synthesize_edge_turn_with_retry(
    text: str,
    voice: str,
    output_path: Path,
    turn_label: str,
) -> None:
    """Synthesize a single turn with edge-tts (+0%) using 3 retries and exponential backoff."""
    last_exc: Exception | None = None
    for attempt in range(1, 4):
        try:
            communicate = edge_tts.Communicate(
                text=text, voice=voice, rate=EDGE_VOICE_RATE
            )
            await communicate.save(str(output_path))
            if not output_path.exists() or output_path.stat().st_size == 0:
                raise RuntimeError("El archivo de audio de edge-tts está vacío.")
            return
        except Exception as exc:
            last_exc = exc
            logger.warning(
                "[TTS-Fallback] %s (%s), intento %d/3: %s",
                turn_label,
                voice,
                attempt,
                exc,
            )
            if attempt < 3:
                await asyncio.sleep(2 ** attempt)

    raise RuntimeError(f"Error edge-tts definitivo en {turn_label}: {last_exc}")


async def _synthesize_chunk_edge_turns(
    chunk: list[DialogueTurn],
    chunk_dir: Path,
    chunk_label: str,
) -> list[Path]:
    turn_mp3s: list[Path] = []
    for idx, turn in enumerate(chunk, start=1):
        voice = EDGE_VOICE_MAP[turn.speaker]
        turn_path = chunk_dir / f"turn_{idx:02d}.mp3"
        await synthesize_edge_turn_with_retry(
            turn.text, voice, turn_path, f"{chunk_label}-T{idx}"
        )
        turn_mp3s.append(turn_path)
    return turn_mp3s


def synthesize_chunk_edge_fallback(
    chunk: list[DialogueTurn],
    chunk_wav: Path,
    work_dir: Path,
    chunk_label: str,
) -> None:
    """Fallback synthesizer for a single chunk using edge-tts at +0% rate."""
    chunk_dir = work_dir / f"{chunk_wav.stem}_edge"
    chunk_dir.mkdir(parents=True, exist_ok=True)
    turn_mp3s = asyncio.run(
        _synthesize_chunk_edge_turns(chunk, chunk_dir, chunk_label)
    )

    silence_mp3 = chunk_dir / "silence_220ms.mp3"
    run_subprocess(
        [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=24000:cl=mono",
            "-t",
            "0.22",
            "-ar",
            "24000",
            "-ac",
            "1",
            "-c:a",
            "libmp3lame",
            "-b:a",
            "64k",
            str(silence_mp3),
        ]
    )

    edge_concat = chunk_dir / "edge_concat.txt"
    lines: list[str] = []
    for idx, mp3_path in enumerate(turn_mp3s):
        lines.append(f"file '{mp3_path.as_posix()}'")
        if idx < len(turn_mp3s) - 1:
            lines.append(f"file '{silence_mp3.as_posix()}'")
    edge_concat.write_text("\n".join(lines) + "\n", encoding="utf-8")

    run_subprocess(
        [
            "ffmpeg",
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(edge_concat),
            "-ar",
            "24000",
            "-ac",
            "1",
            "-c:a",
            "pcm_s16le",
            str(chunk_wav),
        ]
    )


def build_episode_audio(
    blocks: list[list[DialogueTurn]],
    output_mp3: Path,
    api_key: str,
    tts_model: str = GEMINI_TTS_MODEL,
) -> float:
    """Synthesize blocks in multi-speaker chunks via Gemini TTS (with edge-tts fallback), normalize, and return duration."""
    output_mp3.parent.mkdir(parents=True, exist_ok=True)
    tts_client = genai.Client(
        api_key=api_key,
        http_options=types.HttpOptions(
            api_version="v1beta",
            timeout=120_000,
            retry_options=types.HttpRetryOptions(attempts=1),
        ),
    )

    non_empty_blocks = [b for b in blocks if b]
    gemini_chunks_ok = 0
    fallback_chunks_ok = 0

    with tempfile.TemporaryDirectory(prefix="ia_podcast_") as tmp:
        work_dir = Path(tmp)
        block_chunk_wavs: list[list[Path]] = []
        chunk_counter = 0

        for block_idx, block_turns in enumerate(non_empty_blocks, start=1):
            chunks = chunk_turns(block_turns)
            logger.info(
                "[TTS] Bloque %d dividido en %d chunks (%d turnos totales).",
                block_idx,
                len(chunks),
                len(block_turns),
            )
            wavs_in_block: list[Path] = []
            for local_idx, chunk in enumerate(chunks, start=1):
                if chunk_counter > 0:
                    time.sleep(TTS_CHUNK_DELAY_SECONDS)
                chunk_counter += 1
                chunk_label = f"B{block_idx}-C{local_idx}/{len(chunks)}"
                chunk_wav = work_dir / f"chunk_b{block_idx}_{local_idx:02d}.wav"

                try:
                    synthesize_chunk_gemini_tts(
                        tts_client=tts_client,
                        tts_model=tts_model,
                        chunk=chunk,
                        chunk_wav=chunk_wav,
                        work_dir=work_dir,
                        chunk_label=chunk_label,
                    )
                    gemini_chunks_ok += 1
                except Exception as exc:
                    logger.warning(
                        "[TTS] %s usando fallback edge-tts (+0%%) tras fallo de Gemini TTS: %s",
                        chunk_label,
                        exc,
                    )
                    synthesize_chunk_edge_fallback(
                        chunk=chunk,
                        chunk_wav=chunk_wav,
                        work_dir=work_dir,
                        chunk_label=chunk_label,
                    )
                    fallback_chunks_ok += 1

                wavs_in_block.append(chunk_wav)
            block_chunk_wavs.append(wavs_in_block)

        total_chunks = gemini_chunks_ok + fallback_chunks_ok
        logger.info(
            "[TTS] Resumen síntesis: %d/%d chunks con %s, %d/%d chunks con fallback edge-tts.",
            gemini_chunks_ok,
            total_chunks,
            tts_model,
            fallback_chunks_ok,
            total_chunks,
        )

        silence_chunk = work_dir / "silence_220ms.wav"
        silence_block = work_dir / "silence_800ms.wav"
        create_silence_wav(silence_chunk, 0.22)
        create_silence_wav(silence_block, 0.80)

        concat_list = work_dir / "concat_list.txt"
        lines: list[str] = []
        for b_idx, wavs in enumerate(block_chunk_wavs):
            for c_idx, wav_path in enumerate(wavs):
                lines.append(f"file '{wav_path.as_posix()}'")
                if c_idx < len(wavs) - 1:
                    lines.append(f"file '{silence_chunk.as_posix()}'")
            if b_idx < len(block_chunk_wavs) - 1:
                lines.append(f"file '{silence_block.as_posix()}'")
        concat_list.write_text("\n".join(lines) + "\n", encoding="utf-8")

        run_subprocess(
            [
                "ffmpeg",
                "-y",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(concat_list),
                "-af",
                "loudnorm=I=-16:TP=-1.5:LRA=11",
                "-ac",
                "1",
                "-ar",
                "24000",
                "-c:a",
                "libmp3lame",
                "-b:a",
                "64k",
                str(output_mp3),
            ]
        )

    duration_raw = run_subprocess(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(output_mp3),
        ]
    )
    return float(duration_raw)


def format_itunes_duration(seconds: float) -> str:
    """Format duration in seconds as MM:SS or HH:MM:SS for itunes:duration."""
    total_seconds = max(1, int(round(seconds)))
    hours, rem = divmod(total_seconds, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def build_rss_feed(episodes: list[dict[str, Any]], base_url: str, feed_path: Path) -> None:
    """Generate a valid RSS 2.0 podcast feed with iTunes namespace and exact enclosures."""
    itunes_ns = "http://www.itunes.com/dtds/podcast-1.0.dtd"
    atom_ns = "http://www.w3.org/2005/Atom"
    ET.register_namespace("itunes", itunes_ns)
    ET.register_namespace("atom", atom_ns)

    rss = ET.Element("rss", {"version": "2.0"})
    channel = ET.SubElement(rss, "channel")

    ET.SubElement(channel, "title").text = PODCAST_TITLE
    ET.SubElement(channel, "link").text = f"{base_url}/"
    ET.SubElement(channel, "description").text = PODCAST_DESCRIPTION
    ET.SubElement(channel, "language").text = PODCAST_LANGUAGE
    ET.SubElement(channel, "lastBuildDate").text = email.utils.format_datetime(
        datetime.now(timezone.utc)
    )
    ET.SubElement(
        channel,
        f"{{{atom_ns}}}link",
        {
            "href": f"{base_url}/feed.xml",
            "rel": "self",
            "type": "application/rss+xml",
        },
    )
    ET.SubElement(channel, f"{{{itunes_ns}}}author").text = PODCAST_AUTHOR
    ET.SubElement(channel, f"{{{itunes_ns}}}explicit").text = "false"
    ET.SubElement(channel, f"{{{itunes_ns}}}summary").text = PODCAST_DESCRIPTION
    owner = ET.SubElement(channel, f"{{{itunes_ns}}}owner")
    ET.SubElement(owner, f"{{{itunes_ns}}}name").text = PODCAST_AUTHOR
    ET.SubElement(channel, f"{{{itunes_ns}}}category", {"text": "Technology"})

    for ep in episodes:
        item = ET.SubElement(channel, "item")
        ET.SubElement(item, "title").text = ep["title"]
        ET.SubElement(item, "description").text = ep["summary"]
        ET.SubElement(item, "guid", {"isPermaLink": "false"}).text = ep["guid"]
        ET.SubElement(item, "pubDate").text = ep["pub_date"]

        audio_url = f"{base_url}/episodes/{ep['filename']}"
        ET.SubElement(
            item,
            "enclosure",
            {
                "url": audio_url,
                "length": str(ep["bytes"]),
                "type": "audio/mpeg",
            },
        )
        ET.SubElement(item, f"{{{itunes_ns}}}author").text = PODCAST_AUTHOR
        ET.SubElement(item, f"{{{itunes_ns}}}explicit").text = "false"
        ET.SubElement(item, f"{{{itunes_ns}}}duration").text = ep["duration_str"]
        ET.SubElement(item, f"{{{itunes_ns}}}summary").text = ep["summary"]

    tree = ET.ElementTree(rss)
    ET.indent(tree, space="  ")
    tree.write(feed_path, encoding="utf-8", xml_declaration=True)


def build_index_html(episodes: list[dict[str, Any]], base_url: str, index_path: Path) -> None:
    """Write a lightweight static page linking the RSS feed and episode players."""
    items_html: list[str] = []
    for ep in episodes:
        safe_title = html.escape(ep["title"])
        safe_summary = html.escape(ep["summary"])
        safe_date = html.escape(ep["date"])
        safe_duration = html.escape(ep["duration_str"])
        audio_rel = f"episodes/{html.escape(ep['filename'])}"
        items_html.append(
            f"""      <article class="episode">
        <div class="meta">{safe_date} &middot; {safe_duration}</div>
        <h2>{safe_title}</h2>
        <p>{safe_summary}</p>
        <audio controls preload="none" src="{audio_rel}"></audio>
      </article>"""
        )

    episodes_block = "\n".join(items_html) if items_html else "<p>Sin episodios aún.</p>"
    feed_url = html.escape(f"{base_url}/feed.xml")
    page = f"""<!doctype html>
<html lang="es">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{html.escape(PODCAST_TITLE)}</title>
  <style>
    body {{ font-family: system-ui, -apple-system, sans-serif; max-width: 760px; margin: 2rem auto; padding: 0 1rem; line-height: 1.6; color: #111827; background: #f9fafb; }}
    header {{ margin-bottom: 2rem; border-bottom: 1px solid #e5e7eb; padding-bottom: 1rem; }}
    .feed-link {{ display: inline-block; padding: 0.5rem 0.9rem; background: #111827; color: #fff; text-decoration: none; border-radius: 6px; font-size: 0.9rem; }}
    .episode {{ background: #fff; border: 1px solid #e5e7eb; border-radius: 8px; padding: 1rem 1.25rem; margin-bottom: 1rem; }}
    .meta {{ font-size: 0.85rem; color: #6b7280; }}
    h2 {{ margin: 0.25rem 0 0.5rem; font-size: 1.15rem; }}
    audio {{ width: 100%; margin-top: 0.5rem; }}
  </style>
</head>
<body>
  <header>
    <h1>{html.escape(PODCAST_TITLE)}</h1>
    <p>{html.escape(PODCAST_DESCRIPTION)}</p>
    <a class="feed-link" href="feed.xml">Suscribirse al Feed RSS ({feed_url})</a>
  </header>
  <main>
{episodes_block}
  </main>
</body>
</html>
"""
    index_path.write_text(page, encoding="utf-8")


def enforce_retention(
    episodes: list[dict[str, Any]],
    seen_urls: list[str],
    episodes_dir: Path,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Keep at most 14 episodes on disk and 400 seen URLs in metadata."""
    sorted_eps = sorted(episodes, key=lambda ep: ep["date"], reverse=True)
    kept_eps = sorted_eps[:MAX_EPISODES]
    kept_filenames = {ep["filename"] for ep in kept_eps}

    if episodes_dir.exists():
        for mp3_file in episodes_dir.glob("*.mp3"):
            if mp3_file.name not in kept_filenames:
                logger.info("Eliminando episodio antiguo por retención: %s", mp3_file.name)
                mp3_file.unlink(missing_ok=True)

    # Deduplicate preserving order and keep the most recent MAX_SEEN_URLS
    deduped_urls = list(dict.fromkeys(seen_urls))
    if len(deduped_urls) > MAX_SEEN_URLS:
        deduped_urls = deduped_urls[-MAX_SEEN_URLS:]

    return kept_eps, deduped_urls


def print_dry_run_output(
    script: PodcastScript,
    blocks: list[list[DialogueTurn]],
    ai_count: int,
    sec_count: int,
    used_models: list[str],
) -> None:
    """Print the 2-block dry-run summary and dialogue script to stdout."""
    total_words = sum(len(turn.text.split()) for turn in script.turns)
    ai_words = sum(len(turn.text.split()) for turn in blocks[0])
    sec_words = sum(len(turn.text.split()) for turn in blocks[1])
    print("=" * 72)
    print(
        f"DRY RUN COMPLETADO | IA: {ai_count} candidatas ({used_models[0]}) | "
        f"Ciberseguridad: {sec_count} candidatas ({used_models[1]})"
    )
    print(f"Título: {script.episode_title}")
    print(f"Resumen: {script.summary}")
    print(
        f"Turnos totales: {len(script.turns)} (IA: {len(blocks[0])}, Sec: {len(blocks[1])}) | "
        f"Palabras totales: {total_words} (IA: {ai_words}, Sec: {sec_words})"
    )
    print("=" * 72)
    labels = ["BLOQUE 1: INTELIGENCIA ARTIFICIAL", "BLOQUE 2: CIBERSEGURIDAD"]
    turn_num = 1
    for block_idx, block_turns in enumerate(blocks):
        print(f"--- {labels[block_idx]} ---")
        for turn in block_turns:
            print(f"[{turn_num:02d}] {turn.speaker}: {turn.text}")
            turn_num += 1
        if block_idx == 0:
            print("[PAUSA ENTRE BLOQUES: 800ms]")
    print("=" * 72)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Generador diario del podcast técnico IA Diaria."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Descarga noticias y genera el guion en consola sin sintetizar audio ni modificar dist/.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Fuerza la regeneración del episodio del día aunque ya exista.",
    )
    return parser.parse_args()


def main() -> int:
    load_dotenv()
    args = parse_args()

    force = args.force or os.getenv("FORCE", "0").strip() == "1"
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        logger.error("Falta la variable de entorno GEMINI_API_KEY.")
        return 1

    tts_model = os.getenv("GEMINI_TTS_MODEL", GEMINI_TTS_MODEL).strip() or GEMINI_TTS_MODEL
    model_name = os.getenv("GEMINI_MODEL", "gemini-3.8-flash").strip() or "gemini-3.8-flash"
    raw_fallbacks = os.getenv("GEMINI_FALLBACK_MODELS", "").strip()
    fallback_models = (
        tuple(m.strip() for m in raw_fallbacks.split(",") if m.strip())
        if raw_fallbacks
        else DEFAULT_FALLBACK_MODELS
    )
    raw_base_url = os.getenv("BASE_URL", "https://TU_USUARIO.github.io/ia-diaria-podcast").strip().rstrip("/")
    parsed_base = urllib.parse.urlsplit(raw_base_url)
    base_url = urllib.parse.urlunsplit(
        (
            parsed_base.scheme.lower(),
            parsed_base.netloc.lower(),
            parsed_base.path.rstrip("/"),
            "",
            "",
        )
    )

    project_root = Path(__file__).resolve().parent
    dist_dir = project_root / "dist"
    episodes_dir = dist_dir / "episodes"
    metadata_path = dist_dir / "metadata.json"

    metadata = load_metadata(metadata_path)
    seen_urls_list: list[str] = list(metadata.get("seen_urls", []))
    seen_urls_set = set(seen_urls_list)
    episodes: list[dict[str, Any]] = list(metadata.get("episodes", []))

    now_ar = datetime.now(ARGENTINA_TZ)
    today_str = now_ar.strftime("%Y-%m-%d")

    if not args.dry_run and not force:
        already_exists = any(ep.get("date") == today_str for ep in episodes)
        if already_exists:
            logger.info(
                "El episodio para %s ya existe en dist/metadata.json y --force no está activo. Saliendo.",
                today_str,
            )
            return 0

    ai_articles = fetch_news(AI_FEEDS, "IA", seen_urls_set, force=force)
    sec_articles = fetch_news(SEC_FEEDS, "Ciberseguridad", seen_urls_set, force=force)
    if not ai_articles or not sec_articles:
        logger.warning(
            "Noticias insuficientes para ambos bloques (IA=%d, Ciberseguridad=%d).",
            len(ai_articles),
            len(sec_articles),
        )
        return 0

    logger.info(
        "Noticias seleccionadas -> IA: %d | Ciberseguridad: %d",
        len(ai_articles),
        len(sec_articles),
    )
    script, blocks, used_models = generate_episode_script(
        api_key=api_key,
        model_name=model_name,
        ai_articles=ai_articles,
        sec_articles=sec_articles,
        today_str=today_str,
        fallback_models=fallback_models,
    )

    if args.dry_run:
        print_dry_run_output(
            script, blocks, len(ai_articles), len(sec_articles), used_models
        )
        return 0

    episodes_dir.mkdir(parents=True, exist_ok=True)
    filename = f"ia-diaria-{today_str}.mp3"
    output_mp3 = episodes_dir / filename

    duration_seconds = build_episode_audio(
        blocks, output_mp3, api_key=api_key, tts_model=tts_model
    )
    file_bytes = output_mp3.stat().st_size
    duration_str = format_itunes_duration(duration_seconds)

    logger.info(
        "Audio generado: %s (%.1fs / %s, %d bytes)",
        output_mp3,
        duration_seconds,
        duration_str,
        file_bytes,
    )

    # Replace existing entry for today if --force was used
    episodes = [ep for ep in episodes if ep.get("date") != today_str]
    episodes.append(
        {
            "date": today_str,
            "guid": f"ia-diaria-{today_str}",
            "title": script.episode_title,
            "summary": script.summary,
            "filename": filename,
            "bytes": file_bytes,
            "duration_seconds": round(duration_seconds, 2),
            "duration_str": duration_str,
            "pub_date": email.utils.format_datetime(now_ar.astimezone(timezone.utc)),
        }
    )

    seen_urls_list.extend(item.normalized_url for item in (*ai_articles, *sec_articles))
    episodes, seen_urls_list = enforce_retention(episodes, seen_urls_list, episodes_dir)

    metadata_to_save = {
        "seen_urls": seen_urls_list,
        "episodes": episodes,
    }
    metadata_path.write_text(
        json.dumps(metadata_to_save, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    build_rss_feed(episodes, base_url, dist_dir / "feed.xml")
    build_index_html(episodes, base_url, dist_dir / "index.html")
    logger.info("Feed RSS y sitio estático actualizados en %s", dist_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
