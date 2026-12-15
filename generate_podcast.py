from __future__ import annotations

import argparse
import asyncio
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
from typing import Any, Literal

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
MIN_ARTICLES_THRESHOLD = 4
MAX_ARTICLES_FOR_PROMPT = 30
MIN_TURNS = 28
MIN_WORDS = 1300
DEFAULT_FALLBACK_MODELS: tuple[str, ...] = (
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
)

PODCAST_TITLE = "IA Diaria"
PODCAST_AUTHOR = "Tomás y Elena"
PODCAST_DESCRIPTION = (
    "Podcast diario técnico de inteligencia artificial en español: arquitectura, "
    "benchmarks, producto y limitaciones reales de la industria."
)
PODCAST_LANGUAGE = "es"

VOICE_MAP: dict[str, str] = {
    "Tomas": "es-AR-TomasNeural",
    "Elena": "es-AR-ElenaNeural",
}
VOICE_RATE = "+6%"

RSS_FEEDS: list[tuple[str, str]] = [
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

SYSTEM_PROMPT = """Eres el guionista principal de "IA Diaria", un podcast técnico diario sobre inteligencia artificial en español.

REGLAS EDITORIALES Y DE FORMATO:
1. Idioma y tono: Español natural (rioplatense suave o neutro técnico cercano), conversacional, ágil y preciso, sin sonar robótico ni acartonado.
2. Conductores (alternar dinámicamente):
   - "Tomas": ingeniero escéptico. Se enfoca en arquitectura, benchmarks, costos de inferencia, reproducibilidad, latencia y limitaciones reales.
   - "Elena": visión de producto, estrategia, adopción empresarial, implicancias prácticas y ecosistema.
3. Selección y desarrollo profundo de noticias:
   - Elegí entre 4 y 6 noticias de mayor señal técnica real dentro del lote recibido.
   - Descartá clickbait, anuncios vacíos o noticias duplicadas (agrupá distintos ángulos de un mismo tema en una sola discusión).
   - Para CADA noticia seleccionada desarrollá un bloque profundo de 6 a 8 turnos alternados cubriendo sin saltear pasos:
     a) Qué salió exactamente y el contexto del anuncio.
     b) Cómo funciona técnicamente (arquitectura, entrenamiento o inferencia, benchmarks, trade-offs y costos).
     c) Limitaciones reales, riesgos y escepticismo técnico planteados por Tomas.
     d) Impacto práctico, estrategia de producto, ecosistema y debate entre Tomas y Elena.
4. Extensión y ritmo OBLIGATORIOS:
   - Duración objetivo: 10 a 12 minutos al ritmo hablado (+6%).
   - MÍNIMO ESTRICTO: al menos 28 turnos (objetivo 32 a 42 turnos ágiles) y más de 1.400 palabras totales (objetivo 1.400 a 1.800 palabras, aproximadamente 45 a 65 palabras por turno).
   - No entregues resúmenes breves ni guiones cortos: cada turno debe aportar análisis concreto, ejemplos y repreguntas reales.
   - Incluí una apertura breve presentando la fecha/tema del día y un cierre corto.
5. LIMPIEZA ESTRICTA PARA TTS (Text-to-Speech):
   - PROHIBIDO usar markdown (nada de **, *, _, #, `, listas con guiones).
   - PROHIBIDO usar emojis.
   - PROHIBIDO incluir URLs o leer enlaces en voz alta.
   - PROHIBIDO incluir acotaciones escénicas o sonidos entre corchetes o paréntesis como [ríe], [pausa], (suspiro) o nombres de hablantes dentro del texto.
   - Escribí números, porcentajes, versiones y siglas de forma natural para ser leída en voz alta (por ejemplo, "dos coma cinco" o "ochenta por ciento" si ayuda a la fluidez, o siglas claras como "API", "LLM", "GPU").
6. Salida estructurada:
   - Respondé únicamente con JSON válido acorde al esquema solicitado (`episode_title`, `summary`, `turns` con `speaker` y `text`)."""


class DialogueTurn(BaseModel):
    speaker: Literal["Tomas", "Elena"]
    text: str = Field(
        ...,
        min_length=1,
        description="Intervención conversacional limpia para TTS (sin markdown, emojis, URLs ni acotaciones). Apuntar a 45-70 palabras por turno con detalle técnico real.",
    )


class PodcastScript(BaseModel):
    episode_title: str = Field(..., min_length=5, max_length=140)
    summary: str = Field(..., min_length=20, max_length=600)
    turns: list[DialogueTurn] = Field(
        ...,
        min_length=MIN_TURNS,
        description="Entre 30 y 45 turnos ágiles alternando entre Tomas y Elena (mínimo 28 turnos) sumando entre 1.400 y 1.800 palabras totales.",
    )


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


def fetch_news(seen_urls: set[str], force: bool = False) -> list[NewsItem]:
    """Download news from configured RSS feeds, filter by recency, and deduplicate."""
    all_items: list[NewsItem] = []
    for source_name, feed_url in RSS_FEEDS:
        try:
            feed_items = fetch_single_feed(source_name, feed_url)
            logger.info("Feed '%s': %d entradas leídas.", source_name, len(feed_items))
            all_items.extend(feed_items)
        except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
            logger.warning("No se pudo leer el feed '%s': %s", source_name, exc)

    if not all_items:
        raise RuntimeError("Todos los feeds RSS fallaron o no devolvieron entradas.")

    # Deduplicate within the downloaded batch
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

    if len(unseen_primary) >= MIN_ARTICLES_THRESHOLD:
        return select_diverse_articles(unseen_primary, MAX_ARTICLES_FOR_PROMPT)

    cutoff_fallback = now_utc - timedelta(hours=FALLBACK_WINDOW_HOURS)
    recent_fallback = [item for item in unique_items if item.published_at >= cutoff_fallback]
    unseen_fallback = [
        item for item in recent_fallback if item.normalized_url not in seen_urls
    ]

    if unseen_fallback:
        logger.warning(
            "Solo %d noticias nuevas en las últimas %dh; ampliando ventana a %dh (%d noticias).",
            len(unseen_primary),
            PRIMARY_WINDOW_HOURS,
            FALLBACK_WINDOW_HOURS,
            len(unseen_fallback),
        )
        if len(unseen_fallback) >= MIN_ARTICLES_THRESHOLD or not force:
            return select_diverse_articles(unseen_fallback, MAX_ARTICLES_FOR_PROMPT)

    if force and recent_primary:
        logger.warning(
            "Modo --force activo con pocas URLs inéditas: reutilizando noticias recientes de las últimas %dh.",
            PRIMARY_WINDOW_HOURS,
        )
        return select_diverse_articles(recent_primary, MAX_ARTICLES_FOR_PROMPT)

    if force and recent_fallback:
        logger.warning(
            "Modo --force activo: reutilizando noticias de las últimas %dh.",
            FALLBACK_WINDOW_HOURS,
        )
        return select_diverse_articles(recent_fallback, MAX_ARTICLES_FOR_PROMPT)

    return select_diverse_articles(unseen_primary or unseen_fallback, MAX_ARTICLES_FOR_PROMPT)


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


def build_prompt(articles: list[NewsItem], today_str: str) -> str:
    """Format fetched news items into the prompt for Gemini."""
    lines = [
        f"Fecha del episodio: {today_str} (hora Argentina).",
        f"A continuación tenés {len(articles)} noticias técnicas candidatas recopiladas de feeds RSS.",
        (
            "Seleccioná entre 4 y 6 noticias de mayor señal técnica, evitá duplicados y desarrollá cada una en "
            "6 a 8 turnos profundos (qué salió, cómo funciona técnicamente, limitaciones y debate entre Tomas y Elena) "
            "hasta superar las 1.400 palabras totales y al menos 28 turnos (objetivo 32-42 turnos, 10-12 minutos)."
        ),
        "",
        "NOTICIAS CANDIDATAS:",
    ]
    for idx, item in enumerate(articles, start=1):
        pub_ar = item.published_at.astimezone(ARGENTINA_TZ).strftime("%Y-%m-%d %H:%M ART")
        lines.append(
            f"{idx}. [{item.source}] ({pub_ar}) {item.title}\n"
            f"   URL: {item.url}\n"
            f"   Resumen: {item.summary or 'Sin resumen adicional.'}"
        )
    return "\n".join(lines)


def generate_script(
    api_key: str,
    model_name: str,
    articles: list[NewsItem],
    today_str: str,
    fallback_models: tuple[str, ...] = DEFAULT_FALLBACK_MODELS,
) -> tuple[PodcastScript, str]:
    """Call Gemini Interactions API with structured Pydantic JSON output, fallback models, and retries."""
    client = genai.Client(
        api_key=api_key,
        http_options=types.HttpOptions(
            timeout=90_000,
            retry_options=types.HttpRetryOptions(attempts=1),
        ),
    )
    base_prompt = build_prompt(articles, today_str)
    schema = PodcastScript.model_json_schema()

    candidate_models = list(dict.fromkeys([model_name, *fallback_models]))
    last_exc: Exception | None = None

    for candidate in candidate_models:
        feedback_suffix = ""
        max_attempts = 3
        attempt = 1
        while attempt <= max_attempts:
            try:
                logger.info(
                    "Generando guion con %s (intento %d/%d)...",
                    candidate,
                    attempt,
                    max_attempts,
                )
                interaction = client.interactions.create(
                    model=candidate,
                    system_instruction=SYSTEM_PROMPT,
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

                script = PodcastScript.model_validate_json(raw_json)
                cleaned_turns: list[DialogueTurn] = []
                for turn in script.turns:
                    clean_text = sanitize_tts_text(turn.text)
                    if clean_text:
                        cleaned_turns.append(
                            DialogueTurn(speaker=turn.speaker, text=clean_text)
                        )

                total_words = sum(len(turn.text.split()) for turn in cleaned_turns)
                if len(cleaned_turns) < MIN_TURNS or total_words < MIN_WORDS:
                    feedback_suffix = (
                        f"\n\nCORRECCIÓN OBLIGATORIA: tu respuesta anterior tuvo solo {len(cleaned_turns)} turnos "
                        f"y {total_words} palabras. Expandí cada una de las 4 a 6 noticias con 6 a 8 turnos "
                        "detallados (arquitectura, benchmarks, limitaciones reales e impacto de producto) para "
                        "superar obligatoriamente los 30 turnos y las 1.450 palabras totales."
                    )
                    raise ValueError(
                        f"Guion demasiado corto ({len(cleaned_turns)} turnos, {total_words} palabras; "
                        f"mínimo {MIN_TURNS} turnos y {MIN_WORDS} palabras)."
                    )

                return (
                    PodcastScript(
                        episode_title=sanitize_tts_text(script.episode_title),
                        summary=sanitize_tts_text(script.summary),
                        turns=cleaned_turns,
                    ),
                    candidate,
                )
            except Exception as exc:
                last_exc = exc
                is_length_issue = isinstance(exc, ValueError) and (
                    "demasiado corto" in str(exc) or "turns" in str(exc)
                )
                logger.warning(
                    "Fallo con modelo %s (intento %d/%d): %s",
                    candidate,
                    attempt,
                    max_attempts,
                    exc,
                )
                if not is_length_issue and attempt >= 2:
                    break
                if attempt < max_attempts:
                    time.sleep(2)
            attempt += 1

    raise RuntimeError(
        f"No se pudo generar el guion con ninguno de los modelos ({', '.join(candidate_models)}): {last_exc}"
    )


async def synthesize_turn_with_retry(
    text: str,
    voice: str,
    output_path: Path,
    turn_index: int,
) -> None:
    """Synthesize a single turn with edge-tts using 3 retries and exponential backoff."""
    last_exc: Exception | None = None
    for attempt in range(1, 4):
        try:
            communicate = edge_tts.Communicate(text=text, voice=voice, rate=VOICE_RATE)
            await communicate.save(str(output_path))
            if not output_path.exists() or output_path.stat().st_size == 0:
                raise RuntimeError("El archivo de audio generado está vacío.")
            return
        except Exception as exc:
            last_exc = exc
            logger.warning(
                "Error TTS en turno %d (%s), intento %d/3: %s",
                turn_index,
                voice,
                attempt,
                exc,
            )
            if attempt < 3:
                await asyncio.sleep(2 ** attempt)

    raise RuntimeError(f"Error TTS definitivo en turno {turn_index}: {last_exc}")


async def synthesize_all_turns(turns: list[DialogueTurn], work_dir: Path) -> list[Path]:
    """Synthesize all dialogue turns sequentially to avoid rate limits."""
    turn_files: list[Path] = []
    for idx, turn in enumerate(turns, start=1):
        voice = VOICE_MAP[turn.speaker]
        turn_path = work_dir / f"turn_{idx:03d}.mp3"
        logger.info("Sintetizando turno %d/%d (%s)...", idx, len(turns), turn.speaker)
        await synthesize_turn_with_retry(turn.text, voice, turn_path, idx)
        turn_files.append(turn_path)
    return turn_files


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


def build_episode_audio(turns: list[DialogueTurn], output_mp3: Path) -> float:
    """Synthesize turns, interleave 220ms silence, normalize with ffmpeg, and return duration."""
    output_mp3.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="ia_podcast_") as tmp:
        work_dir = Path(tmp)
        turn_files = asyncio.run(synthesize_all_turns(turns, work_dir))

        silence_path = work_dir / "silence.mp3"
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
                str(silence_path),
            ]
        )

        concat_list = work_dir / "concat_list.txt"
        lines: list[str] = []
        for idx, turn_file in enumerate(turn_files):
            lines.append(f"file '{turn_file.as_posix()}'")
            if idx < len(turn_files) - 1:
                lines.append(f"file '{silence_path.as_posix()}'")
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
    script: PodcastScript, articles_count: int, used_model: str
) -> None:
    """Print the dry-run summary and dialogue script to stdout."""
    total_words = sum(len(turn.text.split()) for turn in script.turns)
    print("=" * 72)
    print(
        f"DRY RUN COMPLETADO | Noticias candidatas: {articles_count} | Modelo usado: {used_model}"
    )
    print(f"Título: {script.episode_title}")
    print(f"Resumen: {script.summary}")
    print(f"Turnos: {len(script.turns)} | Palabras totales: {total_words}")
    print("=" * 72)
    for idx, turn in enumerate(script.turns, start=1):
        print(f"[{idx:02d}] {turn.speaker}: {turn.text}")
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

    articles = fetch_news(seen_urls_set, force=force)
    if not articles:
        logger.warning("No se encontraron noticias nuevas para generar el episodio.")
        return 0

    logger.info("Noticias seleccionadas para prompt: %d", len(articles))
    script, used_model = generate_script(
        api_key, model_name, articles, today_str, fallback_models=fallback_models
    )

    if args.dry_run:
        print_dry_run_output(script, len(articles), used_model)
        return 0

    episodes_dir.mkdir(parents=True, exist_ok=True)
    filename = f"ia-diaria-{today_str}.mp3"
    output_mp3 = episodes_dir / filename

    duration_seconds = build_episode_audio(script.turns, output_mp3)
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

    seen_urls_list.extend(item.normalized_url for item in articles)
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
