"""
firecrawl_complementario.py
Ingesta complementaria vía Firecrawl para medios que bloquean al runner de GitHub Actions
(Cloudflare). Plan Fase II, SCRUM-33/34.

Por cada medio: pide la portada (solo enlaces), descarta las notas que ya están en PostgreSQL
(urls-conocidas, igual que el resto de scrapers), pide cada nota nueva en markdown, la limpia y la
entrega como registro de 8 campos. El resto lo hace el flujo normal: BaseScraper valida y
deduplica, escribe el CSV y el job de consolidación aplica clean_dataframe (limpiar_relleno,
exclusiones, mínimo de 300 caracteres) antes de cargar a la base. Este módulo NO escribe en la base.

Variables de entorno:
    FIRECRAWL_API_KEY       obligatoria (secreto del repo; nunca va en el código ni en logs)
    FIRECRAWL_MAX_NOTAS     tope de notas nuevas por medio y corrida (por defecto 30)
    N8N_URLS_CONOCIDAS_URL / N8N_WEBHOOK_TOKEN   como en el resto de scrapers

    python pipeline_runner.py --only ncrnoticias_firecrawl --test
"""

import os
import re
import time
from datetime import datetime

import requests
from dateutil import parser as dtparser

from output_cleaner import url_key
from scrapers.base_scraper import BaseScraper, CR_TZ

FIRECRAWL_URL = "https://api.firecrawl.dev/v2/scrape"
MAX_NOTAS_POR_DEFECTO = 30
MAX_NOTAS_TEST = 2
PAUSA_ENTRE_LLAMADAS_SEG = 2.0
TIMEOUT_SEG = 120
REINTENTOS = 3
MIN_LINEA = 15               # líneas más cortas son restos de menú, botones o pies
MIN_TEXTO = 300              # mismo mínimo que BaseScraper / clean_dataframe

_IMAGEN = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_ENLACE = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_ENCABEZADO = re.compile(r"^#+\s*", re.M)
_ESCAPE = re.compile(r"\\([_.*-])")
_ENFASIS = re.compile(r"(^|[\s(«\"“])[_*]([^_*\n]+)[_*](?=[\s.,;:)»\"”]|$)", re.M)
# "ShortHorizontal" es la etiqueta del reproductor de video incrustado de Acontecer (junto a su miniatura
# y "Ver en YouTube"): no es texto de la nota.
_RUIDO = re.compile(r"^(Continuar leyendo|Etiquetas|Ver en YouTube\s*$|[A-Za-z]+(Horizontal|Vertical)\s*$)", re.I)
# Marcador de cita en bloque del markdown: queda la frase, sin el ">".
_CITA = re.compile(r"^>\s?", re.M)
_SECCION_EDITORIAL = re.compile(r"^destacadas?$", re.I)


class FirecrawlError(RuntimeError):
    """Error de Firecrawl que no debe esconderse (sin clave, sin créditos, etc.)."""


class FirecrawlAccesoError(FirecrawlError):
    """Clave inválida o sin créditos: seguir pidiendo notas no tiene sentido."""


# ----------------------------------------------------------------------
# Funciones puras (probadas en tests/test_firecrawl_complementario.py)
# ----------------------------------------------------------------------

def limpiar_markdown(md: str) -> str:
    """Markdown de Firecrawl -> texto plano en párrafos. Quita imágenes, enlaces (deja su texto),
    encabezados, énfasis y las líneas de ruido conocido ("Continuar leyendo", "Etiquetas…")."""
    t = _IMAGEN.sub("", md or "")
    t = _ENLACE.sub(r"\1", t)
    t = _ENCABEZADO.sub("", t)
    t = _CITA.sub("", t)
    t = t.replace("**", "").replace("__", "")
    t = _ESCAPE.sub(r"\1", t)
    t = _ENFASIS.sub(r"\1\2", t)
    lineas = [ln.strip() for ln in t.split("\n")]
    return "\n\n".join(ln for ln in lineas if len(ln) >= MIN_LINEA and not _RUIDO.match(ln))


def fecha_cr(valor) -> str | None:
    """Fecha ISO con zona horaria -> hora de Costa Rica 'YYYY-MM-DD HH:MM:SS'.
    Sin zona horaria o ilegible devuelve None: no se adivina la hora."""
    if isinstance(valor, list):
        valor = valor[0] if valor else None
    if not valor or not isinstance(valor, str):
        return None
    try:
        f = dtparser.isoparse(valor)
    except (ValueError, OverflowError):
        return None
    if f.tzinfo is None:
        return None
    return f.astimezone(CR_TZ).strftime("%Y-%m-%d %H:%M:%S")


def elegir_urls(links, patron, excluir_seg=(), solo_seg=None) -> list[tuple[str, str]]:
    """Enlaces de la portada -> [(url, segmento)] de notas del medio, sin duplicados ni #fragmentos,
    en el orden de la portada."""
    vistas, salida = set(), []
    for raw in links or []:
        if not isinstance(raw, str):
            continue
        u = raw.split("#", 1)[0]
        if u in vistas:
            continue
        vistas.add(u)
        m = patron.match(u)
        if not m:
            continue
        seg = m.group(1)
        if seg in excluir_seg:
            continue
        if solo_seg is not None and seg not in solo_seg:
            continue
        salida.append((u, seg))
    return salida


def _uno(v):
    return v[0] if isinstance(v, list) and v else (v or "")


# ----------------------------------------------------------------------
# Scraper base
# ----------------------------------------------------------------------

class FirecrawlScraper(BaseScraper):
    """Clase base: cada medio define SOURCE_NAME, BASE_URL y su configuración de selectores."""

    PATRON: re.Pattern = None          # enlace de nota; grupo 1 = segmento (sección)
    EXCLUIR_SEG: tuple = ()
    SOLO_SEG: tuple | None = None
    INCLUIR: list = []                 # includeTags de Firecrawl
    EXCLUIR: list = []                 # excludeTags de Firecrawl
    SECCION_META: str | None = None    # metadato con la sección (p. ej. article:section)
    SECCION_MAPA: dict | None = None   # segmento de URL -> nombre de sección
    TITULO_SUFIJO: re.Pattern | None = None

    def __init__(self, output_dir: str = "output", log_dir: str = "logs", test_mode: bool = False):
        super().__init__(output_dir=output_dir, log_dir=log_dir)
        self.test_mode = test_mode
        self.api_key = os.environ.get("FIRECRAWL_API_KEY", "")
        tope = int(os.environ.get("FIRECRAWL_MAX_NOTAS") or MAX_NOTAS_POR_DEFECTO)
        self.max_notas = min(tope, MAX_NOTAS_TEST) if test_mode else tope
        self.motivos: dict[str, int] = {}

    # --- nombres de archivo propios: no chocan con los CSV de otros scrapers de la misma fuente ---
    def _get_output_filename(self) -> str:
        fecha = datetime.now(CR_TZ).strftime("%Y%m%d")
        return os.path.join(self.output_dir, f"firecrawl_{self.SOURCE_NAME}_{fecha}.csv")

    def _get_log_filename(self) -> str:
        fecha = datetime.now(CR_TZ).strftime("%Y%m%d")
        return os.path.join(self.log_dir, f"firecrawl_{self.SOURCE_NAME}_{fecha}_discarded.csv")

    # --- API ---
    def _llamar(self, payload: dict) -> dict:
        """POST a Firecrawl con reintentos acotados. Sin créditos o clave inválida: error inmediato."""
        cab = {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}
        ultimo = None
        for intento in range(1, REINTENTOS + 1):
            try:
                r = requests.post(FIRECRAWL_URL, json=payload, headers=cab, timeout=TIMEOUT_SEG)
            except requests.RequestException as e:
                ultimo = f"red: {type(e).__name__}"
                time.sleep(2 * intento)
                continue
            if r.status_code in (401, 402, 403):
                raise FirecrawlAccesoError(f"Firecrawl respondió HTTP {r.status_code} (clave inválida o sin créditos)")
            if r.status_code == 429 or r.status_code >= 500:
                ultimo = f"HTTP {r.status_code}"
                time.sleep(5 * intento)
                continue
            r.raise_for_status()
            return r.json()
        raise FirecrawlError(f"Firecrawl no respondió tras {REINTENTOS} intentos ({ultimo})")

    def _contar(self, motivo: str) -> None:
        self.motivos[motivo] = self.motivos.get(motivo, 0) + 1

    # --- una nota ---
    def armar_registro(self, url: str, seg: str, data: dict) -> dict | None:
        """Respuesta de Firecrawl -> registro de 8 campos, o None (con motivo contado) si no es confiable."""
        d = (data or {}).get("data") or {}
        m = d.get("metadata") or {}
        if m.get("statusCode") != 200:
            self._contar(f"HTTP {m.get('statusCode')}")
            return None
        devuelta = m.get("sourceURL")
        if devuelta and url_key(devuelta) != url_key(url):
            self._contar("la URL devuelta no coincide con la pedida")
            return None
        titulo = _uno(m.get("ogTitle")) or _uno(m.get("title")) or _uno(m.get("headline"))
        if self.TITULO_SUFIJO:
            titulo = self.TITULO_SUFIJO.sub("", titulo)
        titulo = titulo.strip()
        if not titulo:
            self._contar("sin título")
            return None
        fecha = fecha_cr(m.get("article:published_time") or m.get("publishedTime"))
        if not fecha:
            self._contar("sin fecha con zona horaria")
            return None
        if self.SECCION_META:
            seccion = _uno(m.get(self.SECCION_META))
        elif self.SECCION_MAPA is not None:
            seccion = self.SECCION_MAPA.get(seg, "")
        else:
            seccion = seg
        if _SECCION_EDITORIAL.match(seccion or ""):
            seccion = seg.replace("-", " ").capitalize()
        if not seccion:
            self._contar("sin sección")
            return None
        texto = limpiar_markdown(d.get("markdown"))
        if len(texto) < MIN_TEXTO:
            self._contar(f"texto corto (< {MIN_TEXTO})")
            return None
        return {"url": url, "title": titulo, "publication_date": fecha,
                "section": seccion, "full_text": texto}

    # --- corrida ---
    def scrape(self) -> list[dict]:
        if not self.api_key:
            raise FirecrawlError("Falta FIRECRAWL_API_KEY")
        portada = self._llamar({"url": self.BASE_URL, "formats": ["links"], "maxAge": 0})
        links = ((portada.get("data") or {}).get("links")) or []
        candidatas = elegir_urls(links, self.PATRON, self.EXCLUIR_SEG, self.SOLO_SEG)
        if not candidatas:
            raise FirecrawlError(f"La portada de {self.SOURCE_NAME} no devolvió enlaces de notas")
        if not self.incremental:
            self.logger.warning("Sin lista de URLs conocidas: se pedirán notas que podrían estar ya cargadas")
        nuevas = [(u, s) for u, s in candidatas if not self.debe_omitir(u)]
        self.logger.info(f"{self.SOURCE_NAME}: candidatas={len(candidatas)} "
                         f"ya_en_base={len(candidatas) - len(nuevas)} nuevas={len(nuevas)} (tope {self.max_notas})")

        registros, fallos = [], 0
        for url, seg in nuevas[: self.max_notas]:
            if self.tiempo_agotado():
                break
            time.sleep(PAUSA_ENTRE_LLAMADAS_SEG)
            try:
                resp = self._llamar({"url": url, "formats": ["markdown"], "includeTags": self.INCLUIR,
                                     "excludeTags": self.EXCLUIR, "maxAge": 0})
            except FirecrawlAccesoError:
                raise
            except FirecrawlError as e:
                fallos += 1
                self.logger.warning(f"No se pudo leer {url}: {e}")
                continue
            reg = self.armar_registro(url, seg, resp)
            if reg:
                registros.append(reg)
        pedidas = min(len(nuevas), self.max_notas)
        if self.motivos:
            self.logger.warning(f"Notas no aceptadas por motivo: {self.motivos}")
        if pedidas and not registros:
            raise FirecrawlError(f"{self.SOURCE_NAME}: se pidieron {pedidas} notas y ninguna fue confiable "
                                 f"(fallos de red: {fallos}, motivos: {self.motivos})")
        return registros


# ----------------------------------------------------------------------
# Medios
# ----------------------------------------------------------------------

class NCRFirecrawlScraper(FirecrawlScraper):
    SOURCE_NAME = "ncrnoticias"
    BASE_URL = "https://ncrnoticias.com"
    PATRON = re.compile(r"^https://ncrnoticias\.com/([^/?#]+)/([^/?#]+)/$")
    EXCLUIR_SEG = ("category", "author", "tag", "page", "wp-content", "nosotros", "anunciese")
    # Contenedor completo (no "p"): con ".td-post-content p" se perdían los subtítulos, y con una lista
    # p + h2 + h3 Firecrawl los devuelve al final, fuera de su lugar. Verificado en vivo: texto y
    # subtítulos salen en orden y sin ruido.
    INCLUIR = [".td-post-content"]
    EXCLUIR = [".td-a-ad", "figure", "figcaption", "[class*=share]", "[class*=related]",
               "script", "style", "aside", "iframe", "ins"]
    SECCION_META = "article:section"
    TITULO_SUFIJO = re.compile(r"\s+-\s+NCR Noticias.*$")


class TrivisionFirecrawlScraper(FirecrawlScraper):
    SOURCE_NAME = "trivisioncr"
    BASE_URL = "https://trivisioncr.com"
    PATRON = re.compile(r"^https://trivisioncr\.com/([^/?#]+)/([^/?#]+)/$")
    SECCION_MAPA = {
        "noticias-nacionales": "Nacionales", "noticias-de-politica": "Política",
        "noticias-de-economia": "Economía", "noticias-guanacastecas": "Guanacastecas",
        "noticias-de-tecnologia": "Tecnología", "noticias-del-clima": "Clima",
        "noticias-de-salud": "Salud", "noticias-de-educacion": "Educación",
    }
    SOLO_SEG = tuple(SECCION_MAPA)     # las mismas 8 secciones que cubre scrapers/trivisioncr.py
    INCLUIR = [".elementor-widget-theme-post-content"]    # contenedor completo, como NCR y Acontecer
    EXCLUIR = ["figure", "figcaption", "[class*=share]", "[class*=related]",
               "script", "style", "aside", "iframe", "ins"]


class AcontecerFirecrawlScraper(FirecrawlScraper):
    SOURCE_NAME = "acontecer_cr"       # nombre con el que está en la base (1.207 notas)
    BASE_URL = "https://acontecer.co.cr"
    PATRON = re.compile(r"^https://acontecer\.co\.cr/([^/?#]+)/([^/?#]+)$")
    SOLO_SEG = ("nacionales", "internacionales", "deportes", "economia",
                "entretenimiento", "salud", "tecnologia", "opinion")
    # .nv2-article-body completo (no "p"): con "p" Firecrawl deja solo párrafos y las exclusiones
    # por contenedor ya no encuentran nada que quitar (se colaban anuncios y titulares relacionados).
    INCLUIR = [".nv2-article-body"]
    # Las citas textuales destacadas son <figure class="nv2-cita-destacada"> y no se repiten en el cuerpo:
    # se conservan (la frase va en un blockquote); su firma es un figcaption y sigue excluida.
    EXCLUIR = [".nv2-lea-mas-wrap", ".nv2-topic-links", ".nv2-paute-inline", ".nv2-author-card",
               "figcaption", "figure:not(.nv2-cita-destacada)", "aside", "script", "style"]
