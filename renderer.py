"""
renderer.py
Genera Programa_Mes.png a partir del dict de salida del assignator.

Flujo:
  1. Carga fotos como base64 desde /fotos (fallback: iniciales)
  2. Normaliza el programa en filas de tabla
  3. Renderiza templates/programa.html con Jinja2 → temp.html
  4. Captura PNG con Chrome/Edge headless (ver _capturar)
  5. Recorta espacio blanco inferior con PIL

(El historial de asignaciones se guarda desde app.py en la base de datos.)
"""

from __future__ import annotations

import base64
import platform
import shutil
import subprocess
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Optional

from jinja2 import Environment, FileSystemLoader
from PIL import Image

import config
import db
import limpieza
import parser as weekly_parser
from paths import external_path, internal_path

# Externos: junto al .exe, el usuario interactúa con ellos
FOTOS_DIR     = external_path("fotos")
TEMP_HTML     = external_path("temp.html")
OUTPUT_PNG    = external_path("Programa_Mes.png")

# Interno: empaquetado dentro del .exe
TEMPLATES_DIR = internal_path("templates")

# ─────────────────────────────────────────────────────────────────────────────
# Config visual: colores por sección
# ─────────────────────────────────────────────────────────────────────────────

SECCION_CFG = {
    "entre_semana": {
        "label":     "ENTRE SEMANA",
        "hdr_bg":    "#334155",
        "row_bg":    "#f8fafc",
        "row_color": "#334155",
        "badge":     "#475569",
    },
    "tesoros": {
        "label":     "TESOROS DE LA BIBLIA",
        "hdr_bg":    "#0f766e",
        "row_bg":    "#f0fdfa",
        "row_color": "#0f766e",
        "badge":     "#0f766e",
    },
    "maestros": {
        "label":     "SEAMOS MEJORES MAESTROS",
        "hdr_bg":    "#b45309",
        "row_bg":    "#fffbeb",
        "row_color": "#92400e",
        "badge":     "#b45309",
    },
    "vida_cristiana": {
        "label":     "NUESTRA VIDA CRISTIANA",
        "hdr_bg":    "#991b1b",
        "row_bg":    "#fff1f2",
        "row_color": "#991b1b",
        "badge":     "#991b1b",
    },
    "fin_de_semana": {
        "label":     "FIN DE SEMANA",
        "hdr_bg":    "#334155",
        "row_bg":    "#f8fafc",
        "row_color": "#334155",
        "badge":     "#475569",
    },
    "limpieza": {
        "label":     "LIMPIEZA",
        "hdr_bg":    "#15803d",
        "row_bg":    "#f0fdf4",
        "row_color": "#15803d",
        "badge":     "#15803d",
    },
}

LOGISTICA_META = {
    "presidente":   ("🎤", "Presidente"),
    "camara":       ("🎥", "Cámara/PC 💻"),
    "zoom":         ("💻", "Zoom"),
    "acomodadores": ("🪑", "Acomodadores"),
}

# Colores para avatares sin foto
AVATAR_PALETTE = [
    "#4f46e5", "#0891b2", "#059669", "#d97706",
    "#dc2626", "#7c3aed", "#db2777", "#0284c7",
]


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

def _iniciales(nombre: str) -> str:
    partes = nombre.split()
    if len(partes) >= 2:
        return (partes[0][0] + partes[-1][0]).upper()
    return nombre[:2].upper()


def _color_avatar(nombre: str) -> str:
    idx = sum(ord(c) for c in nombre) % len(AVATAR_PALETTE)
    return AVATAR_PALETTE[idx]


_MIME_MAP = {
    "jpg":  "image/jpeg",
    "jpeg": "image/jpeg",
    "png":  "image/png",
    "gif":  "image/gif",
    "webp": "image/webp",
}
_EXTENSIONES_FALLBACK = [".png", ".jpg", ".jpeg", ".webp"]


def _buscar_archivo_foto(fotos_dir: Path, nombre_archivo: str) -> Optional[Path]:
    """
    Busca nombre_archivo en fotos_dir de forma case-insensitive.

    · Si nombre_archivo tiene extensión  → busca ese nombre (cualquier capitalización).
    · Si NO tiene extensión              → prueba .png / .jpg / .jpeg / .webp en ese orden.

    Usa FOTOS_DIR (resuelto desde paths.py) para evitar problemas de CWD y .exe.
    """
    # Construir índice case-insensitive del directorio una sola vez
    try:
        indice: dict[str, Path] = {
            f.name.lower(): f for f in FOTOS_DIR.iterdir() if f.is_file()
        }
    except (FileNotFoundError, PermissionError):
        return None

    stem = Path(nombre_archivo).stem   # "Pedro"
    ext  = Path(nombre_archivo).suffix # ".jpg"  o  ""

    if ext:
        # Tiene extensión: buscar case-insensitive
        clave = f"{stem}{ext}".lower()
        return indice.get(clave)
    else:
        # Sin extensión: probar todas las extensiones conocidas
        for e in _EXTENSIONES_FALLBACK:
            clave = f"{stem}{e}".lower()
            if clave in indice:
                return indice[clave]
        return None


def _foto_a_b64(nombre_archivo: str) -> Optional[str]:
    """
    Busca nombre_archivo en FOTOS_DIR, lo convierte a data URI base64.
    Solo imprime si falla la lectura de un archivo existente.
    Devuelve None si no se encuentra o falla la lectura (→ avatar con iniciales).
    """
    found = _buscar_archivo_foto(FOTOS_DIR, nombre_archivo)

    if found is None:
        return None

    try:
        ext  = found.suffix.lower().lstrip(".")
        mime = _MIME_MAP.get(ext, f"image/{ext}")
        with open(found, "rb") as fh:
            raw = fh.read()
        data = base64.b64encode(raw).decode("ascii").replace("\n", "")
        return f"data:{mime};base64,{data}"
    except Exception as exc:
        print(f"      ERROR al convertir {found.name}: {exc}")
        return None


def _build_foto_map() -> dict[str, Optional[str]]:
    """
    Devuelve {nombre_persona: data_uri_o_None}.

    Estrategia de búsqueda por persona:
      1. Si Foto_Path tiene valor  → buscar ese nombre de archivo (case-insensitive,
                                     con o sin extensión).
      2. Si Foto_Path está vacío   → intentar Nombre + extensiones conocidas.
    """
    archivos_en_disco = list(FOTOS_DIR.glob("*.*")) if FOTOS_DIR.exists() else []
    print(f"         Carpeta fotos : {FOTOS_DIR}")
    print(f"         Fotos en disco: {len(archivos_en_disco)} archivo(s)")

    foto_map: dict[str, Optional[str]] = {}

    for persona in db.listar_personas():
        nombre   = persona["nombre"]
        foto_rel = persona["foto_path"]

        # Elegir candidato a buscar: Foto_Path si existe, sino el Nombre de la persona
        candidato = foto_rel if foto_rel else nombre
        foto_map[nombre] = _foto_a_b64(candidato)

    encontradas = sum(1 for v in foto_map.values() if v)
    print(f"         Resultado     : {encontradas}/{len(foto_map)} fotos cargadas.")
    return foto_map


def _extraer_personas_parte(parte: dict) -> list:
    """
    Extrae todos los nombres de persona de una parte en orden canónico:
      trigo → asignado → lector → ayudante → extra_0 → extra_1 → …

    Omite cualquier campo cuyo valor sea None, null o string vacío,
    evitando círculos vacíos en la imagen final.
    Garantiza devolver al menos [None] si no hay nadie asignado.
    """
    personas: list[str] = []
    for campo in ("trigo", "asignado", "lector", "ayudante"):
        if campo in parte:
            v = parte[campo]
            if v:  # ignorar None y string vacío
                personas.append(v)
    n = 0
    while f"extra_{n}" in parte:
        v = parte[f"extra_{n}"]
        if v:  # ignorar None y string vacío
            personas.append(v)
        n += 1
    return personas if personas else [None]


def _persona_celda(nombre: Optional[str], foto_map: dict) -> dict:
    """
    Construye el dict de una persona para la plantilla.
    Si nombre es None → celda vacía (guion).
    """
    if not nombre:
        return {"nombre": "—", "foto": None, "iniciales": "—", "color": "#cbd5e1", "vacio": True}
    return {
        "nombre":    nombre,
        "foto":      foto_map.get(nombre),
        "iniciales": _iniciales(nombre),
        "color":     _color_avatar(nombre),
        "vacio":     False,
    }


# ─────────────────────────────────────────────────────────────────────────────
# Normalización del programa → tabla de filas
# ─────────────────────────────────────────────────────────────────────────────

def _normalizar(programa: dict, foto_map: dict, mostrar_limpieza: bool = True) -> dict:
    """
    Convierte el dict del programa en la estructura plana que consume
    el template Jinja2:

        {
          "titulo": str,
          "generado": str,
          "headers": [{"rango": str, "fecha": str}, ...],
          "filas": [
              {
                "seccion":        str,
                "mostrar_cabecera": bool,
                "icono":           str,   # emoji
                "numero":          int,   # badge numérico (0 = sin badge)
                "etiqueta":        str,
                "celdas":          list,  # one per week; each = list[persona_dict]
                "es_limpieza":     bool,
              }, ...
          ],
          "seccion_cfg": SECCION_CFG,
        }
    """
    semanas = programa.get("semanas", [])

    headers = [
        {"rango": s["rango_fechas"], "fecha": s.get("fecha_exacta", ""),
         "asamblea": bool(s.get("asamblea")),
         "visita": bool(s.get("visita")),
         "fecha_fds": weekly_parser.fecha_reunion_texto(s, "fds")}
        for s in semanas
    ]

    filas: list[dict] = []

    def _fila(seccion, icono, numero, etiqueta, celdas, es_limpieza=False):
        filas.append({
            "seccion":         seccion,
            "mostrar_cabecera": False,   # se rellena al final
            "icono":           icono,
            "numero":          numero,
            "etiqueta":        etiqueta,
            "celdas":          celdas,
            "es_limpieza":     es_limpieza,
        })

    def _celdas_logistica(key: str, n: int, es_fin: bool) -> list:
        celdas = []
        reunion = "fin_de_semana" if es_fin else "entre_semana"
        for s in semanas:
            nombres = s["asignaciones"][reunion].get(key, [None] * n)
            celdas.append([_persona_celda(nm, foto_map) for nm in nombres])
        return celdas

    # ── Entre semana ──────────────────────────────────────────────────────────
    for key, (emo, lbl) in LOGISTICA_META.items():
        n = 2 if key in ("camara", "acomodadores") else 1
        _fila("entre_semana", emo, 0, lbl, _celdas_logistica(key, n, False))

    # ── Tesoros ───────────────────────────────────────────────────────────────
    for i in range(3):
        celdas = []
        for s in semanas:
            partes = s["asignaciones"]["tesoros"]
            if i < len(partes):
                celdas.append([_persona_celda(partes[i]["asignado"], foto_map)])
            else:
                celdas.append([_persona_celda(None, foto_map)])
        lbl_tesoros = ["Tesoros", "Perlas", "Lectura"][i]
        _fila("tesoros", "", i + 1, lbl_tesoros, celdas)

    # ── Maestros ─────────────────────────────────────────────────────────────
    max_maestros = max((len(s["asignaciones"]["maestros"]) for s in semanas), default=0)
    trigo_num = 4
    for i in range(max_maestros):
        celdas = []
        for s in semanas:
            partes = s["asignaciones"]["maestros"]
            if i < len(partes):
                parte = partes[i]
                if parte.get("tipo") == "Presidente":
                    celdas.append([{
                        "es_fijo":  True,
                        "texto":    "Presidente",
                        "duracion": parte.get("duracion") or "",
                        "vacio":    False,
                    }])
                else:
                    nombres = _extraer_personas_parte(parte)
                    celdas.append([_persona_celda(n, foto_map) for n in nombres])
            else:
                celdas.append([{"sin_parte": True, "vacio": False}])

        _fila("maestros", "", trigo_num, "", celdas)
        trigo_num += 1

    # ── Vida Cristiana ───────────────────────────────────────────────────────
    # Alinear siempre Estudio del libro en la última fila de la sección.
    prevs_por_sem = [
        [p for p in s["asignaciones"]["vida_cristiana"] if p.get("tipo") != "Libro"]
        for s in semanas
    ]
    libs_por_sem = [
        [p for p in s["asignaciones"]["vida_cristiana"] if p.get("tipo") == "Libro"]
        for s in semanas
    ]
    max_prev  = max((len(p) for p in prevs_por_sem), default=0)
    max_lib   = max((len(l) for l in libs_por_sem), default=0)
    oveja_num = 1

    def _celda_vc(parte: dict) -> list[dict]:
        if parte.get("tipo") == "Necesidades":
            return [{
                "es_necesidades": True,
                "texto":          "Necesidades",
                "duracion":       parte.get("duracion") or "",
                "vacio":          False,
            }]
        return [_persona_celda(n, foto_map) for n in _extraer_personas_parte(parte)]

    for k in range(max_prev):
        celdas = [
            _celda_vc(prevs_por_sem[si][k]) if k < len(prevs_por_sem[si])
            else [{"sin_parte": True, "vacio": False}]
            for si in range(len(semanas))
        ]
        _fila("vida_cristiana", "", oveja_num, "", celdas)
        oveja_num += 1

    for k in range(max_lib):
        celdas = [
            _celda_vc(libs_por_sem[si][k]) if k < len(libs_por_sem[si])
            else [{"sin_parte": True, "vacio": False}]
            for si in range(len(semanas))
        ]
        _fila("vida_cristiana", "", oveja_num, "", celdas)
        oveja_num += 1

    # ── Limpieza: leve entre semana, profunda el fin de semana ───────────────
    limpiezas = [limpieza.normalizar(s["asignaciones"].get("limpieza")) for s in semanas]
    if mostrar_limpieza:
        _fila("limpieza", "🧹", 0, "Limpieza leve",
              [lp["es"] for lp in limpiezas], es_limpieza=True)

    # ── Fin de semana ─────────────────────────────────────────────────────────
    hay_atalaya = any(
        bool((s["asignaciones"].get("fin_de_semana", {}).get("atalaya") or [None])[0])
        for s in semanas
    )
    for key, (emo, lbl) in LOGISTICA_META.items():
        n = 2 if key in ("camara", "acomodadores") else 1
        _fila("fin_de_semana", emo, 0, lbl, _celdas_logistica(key, n, True))
        if key == "presidente" and hay_atalaya:
            try:
                titular_at = next(
                    (p["nombre"] for p in db.listar_personas()
                     if p["activo"] and "Conductor_Atalaya" in p["roles"]),
                    "",
                )
            except Exception:
                titular_at = ""
            celdas_at = []
            for s in semanas:
                lst_at = s["asignaciones"].get("fin_de_semana", {}).get("atalaya") or []
                nombre_at = (lst_at[0] if lst_at else None) or (
                    None if s.get("asamblea") else (titular_at or None)
                )
                if nombre_at:
                    celdas_at.append([_persona_celda(nombre_at, foto_map)])
                else:
                    celdas_at.append([{"sin_parte": True, "vacio": False}])
            _fila("fin_de_semana", "📖", 0, "Conductor Atalaya", celdas_at)

    if mostrar_limpieza:
        _fila("limpieza", "🧹", 0, "Limpieza profunda",
              [lp["fds"] for lp in limpiezas], es_limpieza=True)

    # ── Marcar cabeceras de sección (las filas de limpieza no llevan) ────────
    seccion_vista: set[str] = {"limpieza"}
    for fila in filas:
        if fila["seccion"] not in seccion_vista:
            fila["mostrar_cabecera"] = True
            seccion_vista.add(fila["seccion"])

    # ── Título del mes ────────────────────────────────────────────────────────
    titulo = "PROGRAMA DE REUNIONES"
    if semanas:
        try:
            from datetime import date as _date
            fecha_str = semanas[0].get("fecha_reunion", "")
            if fecha_str:
                d = _date.fromisoformat(fecha_str)
                MESES_ES = [
                    "", "Enero", "Febrero", "Marzo", "Abril", "Mayo", "Junio",
                    "Julio", "Agosto", "Septiembre", "Octubre", "Noviembre", "Diciembre"
                ]
                titulo = f"PROGRAMA DE REUNIONES — {MESES_ES[d.month].upper()} {d.year}"
        except Exception:
            pass

    return {
        "titulo":      titulo,
        "banner_color": programa.get("banner_color") or config.PALETA_BANNER[0],
        "generado":    datetime.now().strftime("%d/%m/%Y %H:%M"),
        "headers":     headers,
        "filas":       filas,
        "seccion_cfg": SECCION_CFG,
    }


# ─────────────────────────────────────────────────────────────────────────────
# Recorte de espacio blanco
# ─────────────────────────────────────────────────────────────────────────────

def _recortar_blanco(png_path: Path, padding: int = 40) -> None:
    """
    Elimina espacio vacío en la parte inferior de la imagen.
    Busca la última fila con al menos un píxel que no sea blanco/casi-blanco.
    Umbral conservador: suma RGB < 765 (cualquier pixel no puramente blanco).
    """
    img = Image.open(png_path).convert("RGB")
    pixels = list(img.getdata())
    w, h   = img.size

    last_row = h - 1
    for y in range(h - 1, -1, -1):
        row = pixels[y * w : (y + 1) * w]
        # Un pixel "no blanco" tiene al menos un canal < 250
        if any(min(p) < 250 for p in row):
            last_row = y
            break

    new_h = min(last_row + padding, h)
    # quality=95: sin pérdida visible; PNG es lossless así que el parámetro
    # equivale a compress_level bajo — máxima fidelidad, mínima compresión.
    img.crop((0, 0, w, new_h)).save(png_path, optimize=False, compress_level=1)


# ─────────────────────────────────────────────────────────────────────────────
# Captura con Chrome / Edge headless
# ─────────────────────────────────────────────────────────────────────────────

def _buscar_navegadores() -> list[str]:
    """Ejecutables de Chrome y Edge instalados (en ese orden)."""
    from html2image.browsers.chrome import _find_chrome
    from html2image.browsers.edge import _find_edge

    encontrados: list[str] = []
    for buscar in (_find_chrome, _find_edge):
        try:
            exe = buscar()
        except Exception:
            continue
        if exe and exe not in encontrados:
            encontrados.append(exe)
    return encontrados


def _capturar(html: Path, png: Path, tamano: tuple[int, int]) -> None:
    """
    Toma la captura de `html` y la guarda en `png`.

    Se lanza el navegador directamente (no con html2image, que oculta los
    errores) con un perfil temporal propio —así no choca con el Chrome que el
    usuario tiene abierto— y la captura se escribe en una carpeta temporal
    (fuera de Documentos/OneDrive) antes de moverla a su lugar. Se prueba
    Chrome y luego Edge, cada uno con el modo headless nuevo y el antiguo.
    Si todo falla, el error incluye lo que respondió el navegador.
    """
    navegadores = _buscar_navegadores()
    if not navegadores:
        raise RuntimeError("No se encontró Google Chrome ni Microsoft Edge instalado; "
                           "hace falta uno de los dos para generar la imagen.")

    extra = {}
    if platform.system() == "Windows":
        extra["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    fallos: list[str] = []
    for exe in navegadores:
        for headless in ("--headless=new", "--headless"):
            with tempfile.TemporaryDirectory(prefix="programa_reuniones_") as tmp:
                salida = Path(tmp) / "captura.png"
                comando = [
                    exe, headless,
                    f"--user-data-dir={Path(tmp) / 'perfil'}",
                    f"--screenshot={salida}",
                    f"--window-size={tamano[0]},{tamano[1]}",
                    "--force-device-scale-factor=2",       # resolución 2× (efecto Retina)
                    "--hide-scrollbars",
                    "--disable-gpu",
                    "--no-sandbox",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--disable-extensions",
                    "--virtual-time-budget=3000",          # deja cargar fotos y el script de asamblea
                    html.resolve().as_uri(),
                ]
                try:
                    r = subprocess.run(comando, stdin=subprocess.DEVNULL, capture_output=True,
                                       text=True, errors="replace", timeout=120, **extra)
                    detalle = (r.stderr or r.stdout or "").strip().splitlines()[-3:]
                except subprocess.TimeoutExpired:
                    detalle = ["no respondió en 2 minutos"]
                except OSError as exc:
                    detalle = [str(exc)]

                if salida.exists() and salida.stat().st_size > 0:
                    shutil.move(str(salida), str(png))
                    print(f"              Captura con {Path(exe).name} ({headless})")
                    return
                fallos.append(f"{Path(exe).name} {headless}: " + (" | ".join(detalle) or "sin respuesta"))
                print(f"[WARN] Falló la captura con {exe} {headless}: {fallos[-1]}")

    raise RuntimeError("El navegador no generó la imagen.\n" + "\n".join(fallos))


# ─────────────────────────────────────────────────────────────────────────────
# Función principal
# ─────────────────────────────────────────────────────────────────────────────

def renderizar(programa: dict) -> Path:
    """
    Genera Programa_Mes.png a partir del dict del assignator.

    Args:
        programa: Dict devuelto por assignator.generar_programa() (ya editado).

    Returns:
        Path del PNG generado.
    """
    # 1. Fotos
    print("[Renderer 1/4] Cargando fotos...")
    foto_map = _build_foto_map()
    fotos_ok  = sum(1 for v in foto_map.values() if v)
    print(f"              {fotos_ok}/{len(foto_map)} fotos encontradas.")

    # 2. Normalizar datos
    print("[Renderer 2/4] Normalizando datos para el template...")
    ctx = _normalizar(programa, foto_map, config.leer()["mostrar_limpieza"])
    n_semanas = len(ctx["headers"])
    n_filas   = len(ctx["filas"])
    print(f"              {n_semanas} semana(s), {n_filas} fila(s) de tabla.")

    # 3. Renderizar HTML
    print("[Renderer 3/4] Renderizando HTML...")
    TEMPLATES_DIR.mkdir(exist_ok=True)
    env  = Environment(loader=FileSystemLoader(str(TEMPLATES_DIR)), autoescape=False)
    tmpl = env.get_template("programa.html")
    html = tmpl.render(**ctx)
    TEMP_HTML.write_text(html, encoding="utf-8")
    print(f"              HTML guardado en: {TEMP_HTML.resolve()}")
    print(f"              (Abrelo en Chrome para verificar imagenes antes del PNG)")

    # 4. Capturar PNG
    print("[Renderer 4/4] Capturando PNG con Chrome headless (2x Retina)...")
    # Altura con margen de sobra (letra grande, fechas en 2 líneas, celdas con
    # varias personas): el espacio blanco sobrante se recorta después con PIL,
    # así que pasarse no afecta, pero quedarse corto corta la imagen.
    n_secciones = len({f["seccion"] for f in ctx["filas"]})
    alto_seguro = max(400 + n_filas * 130 + n_secciones * 60, 1600)
    # Ancho: 1400 px del programa + 20 px de margen a cada lado
    ancho = 1440

    # Borrar la imagen anterior: si la captura falla no debe quedar la vieja como si fuera nueva
    OUTPUT_PNG.unlink(missing_ok=True)
    _capturar(TEMP_HTML, OUTPUT_PNG, (ancho, alto_seguro))

    _recortar_blanco(OUTPUT_PNG)
    print(f"[OK] Imagen generada: {OUTPUT_PNG}")

    return OUTPUT_PNG


# ─────────────────────────────────────────────────────────────────────────────
# Uso standalone: python renderer.py
# ─────────────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import json
    import sys

    from assignator import OUTPUT_JSON

    if not OUTPUT_JSON.exists():
        print(f"[ERROR] No se encontro {OUTPUT_JSON}. Ejecuta main.py primero.")
        sys.exit(1)
    renderizar(json.loads(OUTPUT_JSON.read_text(encoding="utf-8")))
