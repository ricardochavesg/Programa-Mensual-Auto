"""
guia.py
Obtiene automáticamente la Guía de actividades (Vida y Ministerio Cristianos)
de cada semana del mes desde wol.jw.org o jw.org — ya no hace falta descargar
el HTML a mano.

Orden de búsqueda por semana:
  1. input_html/   → archivo descargado manualmente (tiene prioridad, sirve
                     para corregir una semana concreta).
  2. cache_guias/  → copia de una descarga anterior (funciona sin internet).
  3. wol.jw.org    → descarga y guarda en cache_guias/.
  4. jw.org        → cuadernillo bimestral (ej. enero-febrero-2027-mwb), que
                     suele publicarse antes que en wol.jw.org.

Configurable en config.json:
  "wol_idioma": "es", "wol_r": "r4", "wol_lp": "lp-s"
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from datetime import date, timedelta
from typing import Optional
from urllib.parse import urljoin

from bs4 import BeautifulSoup

import parser as weekly_parser
from paths import external_path

CACHE_DIR = external_path("cache_guias")
WOL_BASE  = "https://wol.jw.org"

try:
    _cfg = json.loads(external_path("config.json").read_text(encoding="utf-8"))
except Exception:
    _cfg = {}
WOL_IDIOMA: str = _cfg.get("wol_idioma", "es")
WOL_R: str      = _cfg.get("wol_r", "r4")
WOL_LP: str     = _cfg.get("wol_lp", "lp-s")

_MESES_ES = [
    "", "enero", "febrero", "marzo", "abril", "mayo", "junio", "julio",
    "agosto", "septiembre", "octubre", "noviembre", "diciembre",
]
_TIMEOUT = 20


class SinConexion(RuntimeError):
    """No hay internet o wol.jw.org no responde."""


class GuiaNoDisponible(RuntimeError):
    """wol.jw.org respondió, pero esa semana aún no está publicada."""


# ─────────────────────────────────────────────────────────────────────────────
# Fechas
# ─────────────────────────────────────────────────────────────────────────────

def _lunes_de(d: date) -> date:
    return d - timedelta(days=d.weekday())


def lunes_del_mes(anio: int, mes: int) -> list[date]:
    """
    Lunes de las semanas cuya reunión de entre semana cae dentro del mes.
    (Ej.: si la reunión es el miércoles, la semana del 30-mar al 5-abr
    pertenece a abril solo si su miércoles es en abril.)
    """
    primero = date(anio, mes, 1)
    lunes = primero - timedelta(days=primero.weekday() + 7)
    resultado = []
    while lunes <= date(anio, mes, 28) + timedelta(days=7):
        reunion = weekly_parser.calcular_dia_reunion(lunes)
        if reunion.year == anio and reunion.month == mes:
            resultado.append(lunes)
        lunes += timedelta(days=7)
    return resultado


def rango_texto(lunes: date) -> str:
    """'27 de octubre a 2 de noviembre de 2026' (mismo formato que JW.org)."""
    domingo = lunes + timedelta(days=6)
    if lunes.month == domingo.month:
        return f"{lunes.day} a {domingo.day} de {_MESES_ES[domingo.month]} de {domingo.year}"
    if lunes.year == domingo.year:
        return (f"{lunes.day} de {_MESES_ES[lunes.month]} a "
                f"{domingo.day} de {_MESES_ES[domingo.month]} de {domingo.year}")
    return (f"{lunes.day} de {_MESES_ES[lunes.month]} de {lunes.year} a "
            f"{domingo.day} de {_MESES_ES[domingo.month]} de {domingo.year}")


# ─────────────────────────────────────────────────────────────────────────────
# Descarga
# ─────────────────────────────────────────────────────────────────────────────

def url_semana(lunes: date) -> str:
    anio, semana, _ = lunes.isocalendar()
    return f"{WOL_BASE}/{WOL_IDIOMA}/wol/meetings/{WOL_R}/{WOL_LP}/{anio}/{semana}"


def _descargar(url: str) -> str:
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (Programa-Mensual-Auto)",
        "Accept-Language": WOL_IDIOMA,
    })
    with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
        charset = resp.headers.get_content_charset() or "utf-8"
        return resp.read().decode(charset, errors="replace")


def _secciones_completas(secciones: dict) -> bool:
    return bool(secciones.get("tesoros")) and bool(secciones.get("maestros"))


def _extraer_guia(html: str, url_base: str) -> tuple[dict, str]:
    """
    Busca dentro de la página de reuniones el bloque de la guía de actividades.
    Devuelve (secciones, html_util). Si la página solo trae un enlace al
    artículo, lo sigue y extrae del artículo.
    """
    soup = BeautifulSoup(html, "lxml")

    # 1. Bloques propios de la guía (clase 'pub-mwb…') o artículos de la página
    candidatos = soup.select('[class*="pub-mwb"]') + soup.find_all("article")
    for cont in candidatos:
        secciones = weekly_parser._extraer_secciones_articulo(cont)
        if _secciones_completas(secciones):
            return secciones, str(cont)

    # 2. Enlace al documento de la guía
    enlaces = []
    for bloque in soup.select('[class*="pub-mwb"]') or [soup]:
        enlaces += [a["href"] for a in bloque.find_all("a", href=True) if "/wol/d/" in a["href"]]
    for href in enlaces[:3]:
        try:
            doc = _descargar(urljoin(url_base, href))
        except (urllib.error.URLError, TimeoutError, OSError):
            continue
        secciones = weekly_parser._extraer_secciones_articulo(BeautifulSoup(doc, "lxml"))
        if _secciones_completas(secciones):
            return secciones, doc

    # 3. Último recurso: toda la página (como Tag, para no limitarse al primer
    #    <article>; las secciones que no son de la guía se ignoran solas)
    return weekly_parser._extraer_secciones_articulo(soup.body or soup), html


def _ruta_cache(lunes: date):
    anio, semana, _ = lunes.isocalendar()
    return CACHE_DIR / f"{WOL_IDIOMA}_{anio}-W{semana:02d}.html"


# ─────────────────────────────────────────────────────────────────────────────
# Fuente alternativa: jw.org (publica la guía antes que wol.jw.org)
# ─────────────────────────────────────────────────────────────────────────────

JW_BIBLIOTECA = f"https://www.jw.org/{WOL_IDIOMA}/biblioteca/guia-actividades-reunion-testigos-jehova/"
_PARES_MESES = ["enero-febrero", "marzo-abril", "mayo-junio",
                "julio-agosto", "septiembre-octubre", "noviembre-diciembre"]
_indices_jw: dict[str, str] = {}   # url del cuadernillo → html (en memoria)


def _normalizar_texto(texto: str) -> str:
    """'Vida-y-Ministerio_ 4-a-10-de-Enero' → 'vida y ministerio 4 a 10 de enero' (sin acentos)."""
    import unicodedata
    from urllib.parse import unquote

    t = unicodedata.normalize("NFKD", unquote(texto)).encode("ascii", "ignore").decode().lower()
    return " ".join(t.replace("-", " ").replace("_", " ").replace("–", " ").split())


def urls_cuadernillo_jw(lunes: date) -> list[str]:
    """Cuadernillos bimestrales que podrían contener la semana (ej. enero-febrero-2027-mwb)."""
    urls = []
    for d in (lunes, lunes + timedelta(days=6)):
        url = f"{JW_BIBLIOTECA}{_PARES_MESES[(d.month - 1) // 2]}-{d.year}-mwb/"
        if url not in urls:
            urls.append(url)
    return urls


def _enlace_semana_jw(indice_html: str, url_indice: str, lunes: date) -> Optional[str]:
    """Busca en el índice del cuadernillo el enlace a la semana que empieza en `lunes`."""
    objetivo = _normalizar_texto(rango_texto(lunes))
    patron = re.compile(
        r"\d{1,2}(?: de \w+)?(?: de \d{4})? a \d{1,2} de \w+ de \d{4}"
    )
    for a in BeautifulSoup(indice_html, "lxml").find_all("a", href=True):
        for texto in (a.get_text(" ", strip=True), a["href"]):
            norm = _normalizar_texto(texto)
            if objetivo in norm:
                return urljoin(url_indice, a["href"])
            m = patron.search(norm)
            if m and weekly_parser.extraer_fecha_inicio(m.group(0)) == lunes:
                return urljoin(url_indice, a["href"])
    return None


def _desde_jw(lunes: date) -> tuple[dict, str, str]:
    """Descarga la semana desde jw.org. Devuelve (secciones, html, url)."""
    sin_conexion = True
    for url_indice in urls_cuadernillo_jw(lunes):
        try:
            if url_indice not in _indices_jw:
                _indices_jw[url_indice] = _descargar(url_indice)
            sin_conexion = False
        except urllib.error.HTTPError:
            sin_conexion = False      # el cuadernillo aún no existe
            continue
        except (urllib.error.URLError, TimeoutError, OSError):
            continue
        enlace = _enlace_semana_jw(_indices_jw[url_indice], url_indice, lunes)
        if not enlace:
            continue
        try:
            html = _descargar(enlace)
        except (urllib.error.URLError, TimeoutError, OSError):
            continue
        secciones, html_util = _extraer_guia(html, enlace)
        if _secciones_completas(secciones):
            return secciones, html_util, enlace
    if sin_conexion:
        raise SinConexion("No se pudo conectar con jw.org")
    raise GuiaNoDisponible(f"jw.org aún no tiene la semana {rango_texto(lunes)}")


def _desde_wol(lunes: date) -> tuple[dict, str, str]:
    """Descarga la semana desde wol.jw.org. Devuelve (secciones, html, url)."""
    url = url_semana(lunes)
    try:
        html = _descargar(url)
    except urllib.error.HTTPError as exc:
        raise GuiaNoDisponible(f"{url} respondió {exc.code}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise SinConexion(f"No se pudo descargar {url}: {exc}") from exc

    secciones, html_util = _extraer_guia(html, url)
    if not _secciones_completas(secciones):
        raise GuiaNoDisponible(f"La página {url} no contiene la guía de actividades esperada.")
    return secciones, html_util, url


# Última fuente usada por semana (para mostrarla en la actividad)
fuente_semana: dict[date, str] = {}


def obtener_semana(lunes: date, usar_cache: bool = True) -> dict:
    """
    Devuelve el dict de semana (formato de parser.construir_semana) para el
    lunes indicado: caché → wol.jw.org → jw.org.
    Lanza SinConexion o GuiaNoDisponible (ambas RuntimeError) si no se pudo.
    """
    cache = _ruta_cache(lunes)
    nombre = f"wol {lunes.isocalendar()[0]}-W{lunes.isocalendar()[1]:02d}"

    if usar_cache and cache.exists():
        secciones = weekly_parser._extraer_secciones_articulo(
            BeautifulSoup(cache.read_text(encoding="utf-8"), "lxml")
        )
        if _secciones_completas(secciones):
            fuente_semana[lunes] = "caché"
            return weekly_parser.construir_semana(nombre, rango_texto(lunes), lunes, secciones)

    errores: list[RuntimeError] = []
    for fuente in (_desde_wol, _desde_jw):
        try:
            secciones, html_util, url = fuente(lunes)
            break
        except (SinConexion, GuiaNoDisponible) as exc:
            errores.append(exc)
    else:
        # Si alguna fuente respondió "no publicada", no es problema de conexión
        if any(isinstance(e, GuiaNoDisponible) for e in errores):
            raise GuiaNoDisponible(" / ".join(str(e) for e in errores))
        raise SinConexion(" / ".join(str(e) for e in errores))

    fuente_semana[lunes] = url
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        cache.write_text(f"<html><body><article>{html_util}</article></body></html>"
                         if not html_util.lstrip().lower().startswith(("<html", "<!doctype"))
                         else html_util, encoding="utf-8")
    except OSError as exc:
        # La guía ya se descargó: se usa igual aunque no quede copia (carpeta bloqueada)
        print(f"  [WARN] No se pudo guardar la copia de la guía ({cache.name}): {exc}")
    return weekly_parser.construir_semana(nombre, rango_texto(lunes), lunes, secciones)


def _limpiar_html_panel(raw_html: str, origen: str) -> str:
    """
    Extrae y limpia el artículo de la guía de actividades para mostrarlo en el
    Side View local (sin scripts, controles ni bloqueos de iframe).
    """
    soup = BeautifulSoup(raw_html, "lxml")
    cont = None
    for cand in soup.select('article[class*="pub-mwb"], div[class*="pub-mwb"]'):
        if _secciones_completas(weekly_parser._extraer_secciones_articulo(cand)):
            cont = cand
            break
    if cont is None:
        cont = soup.find("article") or soup.body or soup

    # Eliminar elementos no útiles o interactivos (nunca eliminar el propio contenedor)
    for sel in (
        "script", "style", "noscript", "nav", "header", "footer",
        "iframe", "audio", "video", ".pswp", "[aria-hidden='true']",
        ".siteFooter", ".docControls", ".audioPlayer",
        ".mediaPlayer", ".shareButton", ".printButton", ".du-display--none",
    ):
        for el in cont.select(sel):
            if el is not cont:
                el.decompose()

    # Reescribir enlaces relativos a URLs absolutas que abren en nueva pestaña
    for a in cont.find_all("a", href=True):
        href = a["href"].strip()
        if href.startswith("#") or href.lower().startswith("javascript:"):
            a.unwrap()
            continue
        if href.startswith("/"):
            base = WOL_BASE if ("/wol/" in href or origen == "wol") else "https://www.jw.org"
            href = urljoin(base, href)
        a["href"] = href
        a["target"] = "_blank"
        a["rel"] = "noopener noreferrer"

    # Limpiar imágenes (eliminar rutas locales de "_files/" que no se sirven)
    for img in cont.find_all("img"):
        src = (img.get("src") or "").strip()
        if not src or "_files/" in src or src.startswith("file:"):
            img.decompose()
            continue
        if src.startswith("/"):
            base = WOL_BASE if ("/wol/" in src or origen == "wol") else "https://www.jw.org"
            img["src"] = urljoin(base, src)
        img["onerror"] = "this.style.display='none'"
        img.attrs.pop("srcset", None)

    # Etiquetar encabezados de sección para colorearlos igual que el editor
    for h2 in cont.find_all("h2"):
        tl = h2.get_text(" ", strip=True).lower()
        clases = list(h2.get("class") or [])
        if "tesoros" in tl:
            clases.append("sec-tesoros")
        elif "seamos mejores" in tl or "maestros" in tl:
            clases.append("sec-maestros")
        elif "vida cristiana" in tl or "nuestra vida" in tl:
            clases.append("sec-vida")
        if clases:
            h2["class"] = clases

    return str(cont)


def obtener_html_semana(lunes: date) -> dict:
    """
    Devuelve la guía HTML sanitizada para el Side View local:
      {"html": str, "rango": str, "fuente": str, "url_wol": str, "url_jw": str}
    Busca en input_html/ → cache_guias/ → descarga (wol.jw.org / jw.org).
    """
    lunes = _lunes_de(lunes)
    url_wol = url_semana(lunes)
    url_jw = urls_cuadernillo_jw(lunes)[0]
    rango = rango_texto(lunes)

    # 1. Archivo manual en input_html/
    if weekly_parser.INPUT_DIR.exists():
        for ruta in sorted(
            list(weekly_parser.INPUT_DIR.glob("*.html"))
            + list(weekly_parser.INPUT_DIR.glob("*.htm")),
            key=lambda p: p.name,
        ):
            try:
                raw = ruta.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                raw = ruta.read_text(encoding="latin-1")
            sem = weekly_parser.parsear_html(raw, ruta.name, ruta=ruta)
            if sem.get("fecha_inicio") and _lunes_de(sem["fecha_inicio"]) == lunes:
                origen = "wol" if "wol.jw.org" in raw[:5000] else "jw"
                return {
                    "html": _limpiar_html_panel(raw, origen),
                    "rango": sem.get("rango_fechas") or rango,
                    "fuente": f"input_html/{ruta.name}",
                    "url_wol": url_wol,
                    "url_jw": url_jw,
                }

    # 2. Caché local
    cache = _ruta_cache(lunes)
    if cache.exists():
        raw = cache.read_text(encoding="utf-8", errors="replace")
        origen = "wol" if "/wol/" in raw else "jw"
        return {
            "html": _limpiar_html_panel(raw, origen),
            "rango": rango,
            "fuente": f"cache_guias/{cache.name}",
            "url_wol": url_wol,
            "url_jw": url_jw,
        }

    # 3. Descarga directa (wol → jw.org)
    errores: list[RuntimeError] = []
    for fuente_fn, nombre_origen in ((_desde_wol, "wol"), (_desde_jw, "jw")):
        try:
            _, html_util, url_usada = fuente_fn(lunes)
            try:
                CACHE_DIR.mkdir(parents=True, exist_ok=True)
                doc = (
                    f"<html><body><article>{html_util}</article></body></html>"
                    if not html_util.lstrip().lower().startswith(("<html", "<!doctype"))
                    else html_util
                )
                cache.write_text(doc, encoding="utf-8")
            except OSError:
                pass
            return {
                "html": _limpiar_html_panel(html_util, nombre_origen),
                "rango": rango,
                "fuente": url_usada,
                "url_wol": url_wol,
                "url_jw": url_jw,
            }
        except (SinConexion, GuiaNoDisponible) as exc:
            errores.append(exc)
    if any(isinstance(e, GuiaNoDisponible) for e in errores):
        raise GuiaNoDisponible(" / ".join(str(e) for e in errores))
    raise SinConexion(" / ".join(str(e) for e in errores))


# ─────────────────────────────────────────────────────────────────────────────
# Disponibilidad (para el selector de mes)
# ─────────────────────────────────────────────────────────────────────────────

# Resultados ya consultados en esta sesión: {(anio, mes): (estado, momento)}.
# 'disponible' no cambia; los demás se vuelven a consultar pasados unos minutos.
_consultas: dict[tuple[int, int], tuple[str, float]] = {}
_REPETIR_TRAS = 600   # segundos


def disponibilidad_mes(anio: int, mes: int) -> str:
    """
    'disponible'    → la guía de la última semana del mes está en caché o en wol.
    'no_disponible' → wol aún no la publicó.
    'sin_conexion'  → no se pudo consultar (sin internet).
    La descarga queda en caché, así que generar ese mes luego es inmediato.
    """
    import time

    previo = _consultas.get((anio, mes))
    if previo and (previo[0] == "disponible" or time.time() - previo[1] < _REPETIR_TRAS):
        return previo[0]

    semanas = lunes_del_mes(anio, mes)
    if not semanas:
        estado = "no_disponible"
    else:
        try:
            obtener_semana(semanas[-1])
            estado = "disponible"
        except GuiaNoDisponible:
            estado = "no_disponible"
        except SinConexion:
            estado = "sin_conexion"
        except Exception as exc:   # página inesperada: no bloquear el selector
            print(f"  [WARN] Disponibilidad {anio}-{mes:02d}: {exc}")
            estado = "sin_conexion"
    _consultas[(anio, mes)] = (estado, time.time())
    print(f"     Guía {anio}-{mes:02d}: {estado.replace('_', ' ')}")
    return estado


# ─────────────────────────────────────────────────────────────────────────────
# Entrada principal
# ─────────────────────────────────────────────────────────────────────────────

def obtener_semanas_mes(anio: int, mes: int) -> tuple[list[dict], list[str]]:
    """
    Devuelve (semanas, avisos) para todas las semanas del mes.
    Una semana que no se pudo obtener se incluye sin partes (solo logística)
    y se reporta en avisos.
    """
    locales: dict[date, dict] = {}
    for semana in weekly_parser.parsear_todos(silencioso=True):
        if semana.get("fecha_inicio"):
            locales[_lunes_de(semana["fecha_inicio"])] = semana

    semanas: list[dict] = []
    avisos: list[str] = []
    for lunes in lunes_del_mes(anio, mes):
        if lunes in locales:
            print(f"     {rango_texto(lunes)}: usando input_html/{locales[lunes]['archivo']}")
            semanas.append(locales[lunes])
            continue
        try:
            semana = obtener_semana(lunes)
            print(f"     {rango_texto(lunes)}: guía obtenida ({fuente_semana.get(lunes, '')})")
        except RuntimeError as exc:
            print(f"  [WARN] {exc}")
            avisos.append(
                f"No se pudo obtener la guía de la semana {rango_texto(lunes)}. "
                "Descarga el HTML manualmente en la carpeta input_html/ y vuelve a generar."
            )
            semana = weekly_parser.construir_semana(
                "sin guía", rango_texto(lunes), lunes,
                {"tesoros": [], "maestros": [], "vida_cristiana": []},
            )
        semanas.append(semana)
    return semanas, avisos


if __name__ == "__main__":
    import sys

    hoy = date.today()
    a, m = (int(x) for x in sys.argv[1].split("-")) if len(sys.argv) > 1 else (hoy.year, hoy.month)
    semanas, avisos = obtener_semanas_mes(a, m)
    for s in semanas:
        print(f"\n{s['rango_fechas']}  ({s['fecha_exacta']})")
        for sec, partes in s["partes"].items():
            for p in partes:
                print(f"  {sec:<15} {p.get('tipo', ''):<11} {p['titulo'][:60]}")
    for a in avisos:
        print("[!]", a)
