"""
app.py
Servidor Flask para edición interactiva del programa de reuniones.

Rutas:
  GET  /          → redirige a /editar
  GET  /catalogo  → cuadrícula de todo el personal
  GET  /editar    → genera propuesta y muestra tabla editable (?mes=YYYY-MM)
  POST /guardar   → aplica cambios, genera Programa_Mes.png y guarda el historial
  GET  /imagen    → sirve Programa_Mes.png generado
"""

from __future__ import annotations

import copy
import json
import re
from datetime import date
from pathlib import Path
from typing import Optional

from flask import Flask, jsonify, redirect, render_template, request, send_file

import assignator as engine
import config
import db
import guia
import limpieza
import parser as weekly_parser
import renderer
from paths import external_path, internal_path

FOTOS_DIR    = external_path("fotos")
BORRADOR_JSON = external_path("borrador_programa.json")
app = Flask(__name__, template_folder=str(internal_path("templates")))

# Estado de sesión (app local de usuario único)
_estado: dict = {"programa": None}

# Lista maestra de roles internos
ROLES_OFICIALES = db.ROLES_OFICIALES


# ─────────────────────────────────────────────────────────────────────────────
# Helpers de datos
# ─────────────────────────────────────────────────────────────────────────────

def _cargar_personal_con_fotos() -> list[dict]:
    """Lee el personal de la base de datos y adjunta foto base64, iniciales y color."""
    carga = db.carga_reciente()
    result = []
    for p in db.listar_personas():
        nombre = p["nombre"]
        result.append({
            "nombre":        nombre,
            "foto":          renderer._foto_a_b64(p["foto_path"] or nombre),
            "iniciales":     renderer._iniciales(nombre),
            "color":         renderer._color_avatar(nombre),
            "roles":         p["roles"],
            "carga":         carga.get(nombre, 0),   # asignaciones en los últimos 3 meses
            "genero":        p["genero"],
            "matrimonio_id": p["matrimonio_id"],
            "ausencias":     p["ausencias"],
            "activo":        p["activo"],
        })
    return result


def _mk_slot(
    si: int,
    sec: str,
    key: str,
    campo: str,
    nombre: Optional[str],
    personal_map: dict,
    rol: str = "",
    extra: bool = False,
) -> dict:
    """Construye el dict de un slot editable."""
    p = personal_map.get(nombre) if nombre else None
    return {
        "field_id":         f"{si}|{sec}|{key}|{campo}",
        "nombre_actual":    nombre or "",
        "foto_actual":      p["foto"]      if p else None,
        "iniciales_actual": renderer._iniciales(nombre) if nombre else "—",
        "color_actual":     renderer._color_avatar(nombre) if nombre else "#cbd5e1",
        "vacio":            not nombre,
        "rol":              rol,
        "extra":            extra,   # True → slot añadido dinámicamente (mostrará botón ×)
    }


def _extra_slots(
    si: int, sec: str, key: str,
    parte: dict, personal_map: dict, rol: str,
) -> list:
    """Genera slots para los campos extra_0, extra_1, … de una parte (si los hay)."""
    slots = []
    n = 0
    while f"extra_{n}" in parte:
        v = parte[f"extra_{n}"] or None
        if v is not None:   # no mostrar slots de extras ya eliminados
            slots.append(_mk_slot(si, sec, key, f"extra_{n}", v, personal_map, rol, extra=True))
        n += 1
    return slots


def _titular_atalaya(personal: list[dict]) -> str:
    """Devuelve el nombre de la primera persona activa con rol Conductor_Atalaya."""
    return next(
        (p["nombre"] for p in personal if p["activo"] and "Conductor_Atalaya" in p["roles"]),
        "",
    )


def _construir_tabla_editable(programa: dict, personal: list[dict]) -> dict:
    """
    Devuelve la estructura de filas consumida por editar.html,
    paralela a renderer._normalizar pero con slots editables.
    """
    semanas      = programa.get("semanas", [])
    personal_map = {p["nombre"]: p for p in personal}

    headers = [
        {"rango": s["rango_fechas"], "fecha": s.get("fecha_exacta", ""),
         "asamblea": bool(s.get("asamblea")),
         "field_asamblea": f"{si}|semana|asamblea|valor",
         "visita": bool(s.get("visita")),
         "field_visita": f"{si}|semana|visita|valor",
         "fecha_fds": weekly_parser.fecha_reunion_texto(s, "fds"),
         "lunes": _lunes_semana(s)}
        for si, s in enumerate(semanas)
    ]

    filas: list[dict] = []

    def add(seccion, icono, numero, etiqueta, celdas, es_limpieza=False):
        filas.append({
            "seccion":          seccion,
            "mostrar_cabecera": False,
            "icono":            icono,
            "numero":           numero,
            "etiqueta":         etiqueta,
            "celdas":           celdas,
            "es_limpieza":      es_limpieza,
        })

    # (clave, emoji, etiqueta, rol entre semana, rol fin de semana, cantidad)
    LOGISTICA = [
        ("presidente",   "🎤", "Presidente",   "Presidente_ES", "Presidente_FDS", 1),
        ("camara",       "🎥", "Cámara/PC 💻", "Camara",        "Camara",         2),
        ("zoom",         "💻", "Zoom",         "Zoom",          "Zoom",           1),
        ("acomodadores", "🪑", "Acomodadores", "Acomodador",    "Acomodador",     2),
    ]

    # ── Entre semana ──────────────────────────────────────────────────────────
    for key, emo, lbl, rol_es, _, n in LOGISTICA:
        celdas = []
        for si, s in enumerate(semanas):
            lst = s["asignaciones"]["entre_semana"].get(key, [None] * n)
            celdas.append([
                _mk_slot(si, "entre_semana", key, str(i),
                         lst[i] if i < len(lst) else None,
                         personal_map, rol_es)
                for i in range(n)
            ])
        add("entre_semana", emo, 0, lbl, celdas)

    # ── Tesoros ───────────────────────────────────────────────────────────────
    for i in range(3):
        celdas = []
        for si, s in enumerate(semanas):
            partes = s["asignaciones"]["tesoros"]
            nombre = partes[i].get("asignado") if i < len(partes) else None
            celdas.append([_mk_slot(si, "tesoros", str(i), "asignado",
                                    nombre, personal_map, f"Diamante_{i + 1}")])
        add("tesoros", "💎", i + 1, f"Diamante {i + 1}", celdas)

    # ── Maestros ──────────────────────────────────────────────────────────────
    max_m   = max((len(s["asignaciones"]["maestros"]) for s in semanas), default=0)
    trigo_n = 4
    for i in range(max_m):
        celdas = []
        for si, s in enumerate(semanas):
            partes = s["asignaciones"]["maestros"]
            if i < len(partes):
                parte = partes[i]
                tipo  = parte.get("tipo", "Individual")
                if tipo == "Presidente":
                    celdas.append([{
                        "es_fijo":  True,
                        "texto":    "Presidente",
                        "field_id": f"{si}|maestros|{i}|duracion",
                        "duracion": parte.get("duracion") or "",
                        "rol":      "",
                    }])
                elif tipo == "Pareja":
                    base = [
                        _mk_slot(si, "maestros", str(i), "trigo",
                                 parte.get("trigo"),    personal_map, "Trigo"),
                        _mk_slot(si, "maestros", str(i), "ayudante",
                                 parte.get("ayudante"), personal_map, "Ayudante"),
                    ]
                    celdas.append(base + _extra_slots(si, "maestros", str(i), parte, personal_map, "Ayudante"))
                else:
                    rol_m = parte.get("rol") or ("Discurso_H" if tipo == "Discurso_H" else "Trigo")
                    base  = [_mk_slot(si, "maestros", str(i), "asignado",
                                      parte.get("asignado"), personal_map, rol_m)]
                    celdas.append(base + _extra_slots(si, "maestros", str(i), parte, personal_map, rol_m))
            else:
                celdas.append([{"sin_parte": True, "rol": ""}])
        add("maestros", "🌾", trigo_n, f"Trigo {trigo_n}", celdas)
        trigo_n += 1

    # ── Vida Cristiana ────────────────────────────────────────────────────────
    # Alinear siempre Estudio del libro en la última fila de la sección, aunque
    # unas semanas tengan más partes (Oveja / Necesidades) que otras.
    prevs_por_sem = [
        [(idx, p) for idx, p in enumerate(s["asignaciones"]["vida_cristiana"])
         if p.get("tipo") != "Libro"]
        for s in semanas
    ]
    libs_por_sem = [
        [(idx, p) for idx, p in enumerate(s["asignaciones"]["vida_cristiana"])
         if p.get("tipo") == "Libro"]
        for s in semanas
    ]
    max_prev = max((len(p) for p in prevs_por_sem), default=0)
    max_lib  = max((len(l) for l in libs_por_sem), default=0)
    oveja_n  = 1

    for k in range(max_prev):
        celdas = []
        tipos_fila = []
        for si in range(len(semanas)):
            if k < len(prevs_por_sem[si]):
                idx_real, parte = prevs_por_sem[si][k]
                tipo = parte.get("tipo", "Oveja")
                tipos_fila.append(tipo)
                if tipo == "Necesidades":
                    celdas.append([{
                        "es_necesidades": True,
                        "field_id":       f"{si}|vida_cristiana|{idx_real}|duracion",
                        "duracion":       parte.get("duracion") or "",
                        "rol":            "",
                    }])
                else:
                    rol_vc = parte.get("rol", "Oveja")
                    base   = [_mk_slot(si, "vida_cristiana", str(idx_real), "asignado",
                                       parte.get("asignado"), personal_map, rol_vc)]
                    celdas.append(base + _extra_slots(si, "vida_cristiana", str(idx_real),
                                                      parte, personal_map, rol_vc))
            else:
                celdas.append([{"sin_parte": True, "rol": ""}])
        if tipos_fila and all(t == "Necesidades" for t in tipos_fila):
            emo, lbl = "📋", "Necesidades"
        else:
            emo, lbl = "🐑", f"Oveja {oveja_n}"
        add("vida_cristiana", emo, oveja_n, lbl, celdas)
        oveja_n += 1

    for k in range(max_lib):
        celdas = []
        for si in range(len(semanas)):
            if k < len(libs_por_sem[si]):
                idx_real, parte = libs_por_sem[si][k]
                rol_vc = parte.get("rol", "Libro")
                base = [_mk_slot(si, "vida_cristiana", str(idx_real), "asignado",
                                 parte.get("asignado"), personal_map, rol_vc)]
                if "lector" in parte:
                    base.append(_mk_slot(si, "vida_cristiana", str(idx_real), "lector",
                                         parte.get("lector"), personal_map, "Lector_Libro"))
                celdas.append(base + _extra_slots(si, "vida_cristiana", str(idx_real),
                                                  parte, personal_map, "Lector_Libro"))
            else:
                celdas.append([{"sin_parte": True, "rol": ""}])
        add("vida_cristiana", "📖", oveja_n, f"{oveja_n}. Estudio del libro", celdas)
        oveja_n += 1

    # ── Limpieza (leve: entre semana; profunda: fin de semana) ───────────────
    def add_limpieza(reunion: str, etiqueta: str) -> None:
        celdas = []
        for si, s in enumerate(semanas):
            datos = limpieza.normalizar(s["asignaciones"].get("limpieza"))[reunion]
            lunes = _lunes_semana(s)
            por_grupo = limpieza.encargados_por_grupo(date.fromisoformat(lunes) if lunes else None)
            celdas.append({**datos, "field_base": f"{si}|limpieza|{reunion}",
                           "fecha": weekly_parser.fecha_reunion_texto(s, reunion),
                           "por_grupo": por_grupo[reunion]})
        add("limpieza", "🧹", 0, etiqueta, celdas, es_limpieza=True)

    add_limpieza("es", "Limpieza leve")

    # ── Fin de semana ─────────────────────────────────────────────────────────
    hay_atalaya = any(
        bool((s["asignaciones"].get("fin_de_semana", {}).get("atalaya") or [None])[0])
        for s in semanas
    )
    for key, emo, lbl, _, rol_fds, n in LOGISTICA:
        celdas = []
        for si, s in enumerate(semanas):
            lst = s["asignaciones"]["fin_de_semana"].get(key, [None] * n)
            celdas.append([
                _mk_slot(si, "fin_de_semana", key, str(i),
                         lst[i] if i < len(lst) else None,
                         personal_map, rol_fds)
                for i in range(n)
            ])
        add("fin_de_semana", emo, 0, lbl, celdas)
        if key == "presidente" and hay_atalaya:
            titular_at = _titular_atalaya(personal)
            celdas_at = []
            for si, s in enumerate(semanas):
                lst_at = s["asignaciones"].get("fin_de_semana", {}).get("atalaya") or []
                nombre_at = (lst_at[0] if lst_at else None) or (
                    None if s.get("asamblea") else (titular_at or None)
                )
                celdas_at.append([_mk_slot(si, "fin_de_semana", "atalaya", "0",
                                           nombre_at, personal_map, "Libro")])
            add("fin_de_semana", "📖", 0, "Conductor Atalaya", celdas_at)

    add_limpieza("fds", "Limpieza profunda")

    # Marcar primera fila de cada sección (las filas de limpieza no llevan)
    seen: set[str] = {"limpieza"}
    for fila in filas:
        if fila["seccion"] not in seen:
            fila["mostrar_cabecera"] = True
            seen.add(fila["seccion"])

    return {
        "headers":     headers,
        "filas":       filas,
        "seccion_cfg": renderer.SECCION_CFG,
    }


def _lunes_semana(semana: dict) -> str:
    fecha = semana.get("fecha_inicio") or semana.get("fecha_reunion")
    return db.lunes_de(date.fromisoformat(fecha)).isoformat() if fecha else ""


def _migrar_limpieza(programa: dict) -> dict:
    """
    Borradores guardados antes de la limpieza leve/profunda solo tenían el
    nombre del grupo: se recalcula la rotación actual (grupo + encargados).
    """
    for semana in programa.get("semanas", []):
        asig = semana.get("asignaciones", {})
        if not isinstance(asig.get("limpieza"), dict):
            lunes = _lunes_semana(semana)
            asig["limpieza"] = limpieza.calcular(date.fromisoformat(lunes) if lunes else None)
    return programa


def _migrar_borrador(programa: dict) -> dict:
    """
    Migra borradores antiguos:
      · limpieza en formato string → formato actual leve/profunda;
      · partes de Necesidades que aún tenían selector de persona → tipo Necesidades.
    """
    _migrar_limpieza(programa)
    for semana in programa.get("semanas", []):
        asig = semana.get("asignaciones", {})
        for parte in asig.get("vida_cristiana", []):
            if not isinstance(parte, dict):
                continue
            titulo = parte.get("titulo", "")
            if parte.get("tipo") != "Necesidades" and weekly_parser._NECESIDADES_PATTERN.search(titulo):
                m = weekly_parser._DURACION_PATTERN.search(titulo)
                parte["tipo"] = "Necesidades"
                parte["rol"] = "Necesidades"
                parte.setdefault("duracion", m.group(0) if m else "")
                parte.pop("asignado", None)
                parte.pop("lector", None)
    return programa


def _limpiar_nulos(programa: dict) -> dict:
    """
    Elimina de cada parte (maestros, tesoros, vida_cristiana) las claves
    de persona (trigo, asignado, lector, ayudante, extra_N) cuyo valor sea None o vacío.
    Así el renderer no genera círculos vacíos para slots eliminados.
    """
    for semana in programa.get("semanas", []):
        asig = semana.get("asignaciones", {})
        for sec in ("tesoros", "maestros", "vida_cristiana"):
            for parte in asig.get(sec, []):
                if not isinstance(parte, dict):
                    continue
                claves_nulas = [
                    k for k, v in parte.items()
                    if (v is None or v == "")
                    and (k in ("trigo", "asignado", "lector", "ayudante") or k.startswith("extra_"))
                ]
                for k in claves_nulas:
                    del parte[k]
        fds = asig.get("fin_de_semana", {})
        if "atalaya" in fds and not any(fds["atalaya"]):
            del fds["atalaya"]
    return programa


def _aplicar_cambios(programa: dict, cambios: dict) -> dict:
    """
    Aplica el mapa {field_id: nombre_nuevo} sobre una copia profunda del programa.
    field_id formato: '{si}|{sec}|{key}|{campo}'
    """
    prog = copy.deepcopy(programa)
    for field_id, nombre_nuevo in cambios.items():
        partes = field_id.split("|")
        if len(partes) != 4:
            continue
        si_str, sec, key, campo = partes
        try:
            si = int(si_str)
        except ValueError:
            continue
        if si >= len(prog["semanas"]):
            continue

        asig = prog["semanas"][si]["asignaciones"]
        val  = nombre_nuevo if nombre_nuevo else None

        if sec == "semana" and key == "asamblea":
            prog["semanas"][si]["asamblea"] = bool(val)
            continue
        if sec == "semana" and key == "visita":
            if bool(val) != bool(prog["semanas"][si].get("visita")):
                weekly_parser.aplicar_visita(prog["semanas"][si], bool(val))
            continue

        if sec in ("tesoros", "maestros", "vida_cristiana"):
            try:
                idx = int(key)
            except ValueError:
                continue
            if idx < len(asig[sec]):
                asig[sec][idx][campo] = val

        elif sec in ("entre_semana", "fin_de_semana"):
            try:
                idx = int(campo)
            except ValueError:
                continue
            lst = asig[sec].setdefault(key, [])
            while len(lst) <= idx:
                lst.append(None)
            lst[idx] = val

        elif sec == "limpieza":
            if key in limpieza.REUNIONES and campo in limpieza.CAMPOS:
                datos = limpieza.normalizar(asig.get("limpieza"))
                datos[key][campo] = (val or "").strip()
                asig["limpieza"] = datos

    return prog


# ─────────────────────────────────────────────────────────────────────────────
# Rutas Flask
# ─────────────────────────────────────────────────────────────────────────────

@app.route("/")
def index():
    return redirect("/editar")


@app.route("/catalogo")
def catalogo():
    personal = _cargar_personal_con_fotos()
    return render_template("catalogo.html", personal=personal,
                           roles_oficiales=ROLES_OFICIALES)


@app.route("/estadisticas")
def estadisticas():
    meses = db.meses_con_historial()
    desde = request.args.get("desde", "").strip()
    hasta = request.args.get("hasta", "").strip()
    formato = re.compile(r"\d{4}-(0[1-9]|1[0-2])")
    if (desde and not formato.fullmatch(desde)) or (hasta and not formato.fullmatch(hasta)):
        desde = hasta = ""
    if desde and hasta and desde > hasta:
        desde, hasta = hasta, desde
    datos = db.estadisticas(desde or None, hasta or None)
    presets = [(etq, meses[-n] if len(meses) >= n else (meses[0] if meses else ""))
               for etq, n in (("Último mes", 1), ("Últimos 3 meses", 3), ("Últimos 6 meses", 6))]
    presets.append(("Todo", meses[0] if meses else ""))
    return render_template("estadisticas.html", d=datos, presets=presets,
                           ultimo_mes=meses[-1] if meses else "")


@app.route("/editar")
def editar():
    mes_pedido = request.args.get("mes", "").strip() or None
    desde_borrador = False
    programa = None

    if BORRADOR_JSON.exists():
        try:
            borrador = json.loads(BORRADOR_JSON.read_text(encoding="utf-8"))
            if mes_pedido is None or borrador.get("mes") == mes_pedido:
                programa = _migrar_borrador(borrador)
                desde_borrador = True
                print("\n[Web /editar] Borrador cargado desde borrador_programa.json")
        except Exception as exc:
            print(f"[WARN] No se pudo leer el borrador: {exc}. Generando desde cero.")
            BORRADOR_JSON.unlink(missing_ok=True)

    if not desde_borrador:
        print("\n[Web /editar] Generando propuesta con el assignator...")
        try:
            programa = engine.generar_programa(mes_pedido)
        except Exception as exc:
            programa = {"mes": mes_pedido or engine.mes_por_defecto(), "semanas": [],
                        "avisos": [f"Error al generar el programa: {exc}"]}

    _estado["programa"] = programa
    personal = _cargar_personal_con_fotos()
    tabla    = _construir_tabla_editable(programa, personal)
    personal_json = json.dumps(
        [{k: v for k, v in p.items()} for p in personal],
        ensure_ascii=False,
    )
    return render_template(
        "editar.html",
        tabla=tabla,
        personal_json=personal_json,
        desde_borrador=desde_borrador,
        mes=programa.get("mes") or engine.mes_por_defecto(),
        avisos=programa.get("avisos", []),
        historial_guardado=bool(programa.get("historial_guardado")),
        banner_color=programa.get("banner_color") or config.PALETA_BANNER[0],
        paleta_banner=config.PALETA_BANNER,
        mostrar_limpieza=config.leer()["mostrar_limpieza"],
        cfg_limpieza=config.leer()["limpieza"],
        primer_lunes=tabla["headers"][0]["lunes"] if tabla["headers"] else "",
        semanas_limpieza=[
            {"fecha": h["fecha"], "lunes": h["lunes"], "asamblea": h["asamblea"]}
            for h in tabla["headers"]
        ],
        atalaya_semanas=[
            {
                "lunes": h["lunes"],
                "fecha_fds": h["fecha_fds"],
                "suplente": (s["asignaciones"].get("fin_de_semana", {}).get("atalaya") or [""])[0] or "",
            }
            for h, s in zip(tabla["headers"], programa.get("semanas", []))
        ],
        titular_atalaya=_titular_atalaya(personal),
        hay_atalaya=any(
            bool((s["asignaciones"].get("fin_de_semana", {}).get("atalaya") or [None])[0])
            for s in programa.get("semanas", [])
        ),
        guia_semanas=[
            {
                "lunes": h["lunes"],
                "fecha": h["fecha"],
                "rango": h["rango"],
                "url_wol": guia.url_semana(date.fromisoformat(h["lunes"])),
                "url_jw": guia.urls_cuadernillo_jw(date.fromisoformat(h["lunes"]))[0],
            }
            for h in tabla["headers"] if h["lunes"]
        ],
        dia_fds=config.leer()["dia_fds"],
        dia_reunion=config.leer()["dia_reunion"],
        dias_reunion=list(weekly_parser.DIAS_SEMANA),
        texto_especial=limpieza.TEXTO_ESPECIAL,
    )


@app.route("/guardar", methods=["POST"])
def guardar():
    data    = request.get_json(force=True)
    cambios = data.get("cambios", {})

    prog_base = _estado.get("programa")
    if not prog_base:
        return jsonify({"ok": False,
                        "error": "Sin programa en memoria. Abre /editar primero."}), 400

    programa_final   = _aplicar_cambios(prog_base, cambios)
    programa_final   = _limpiar_nulos(programa_final)
    if data.get("banner_color"):
        programa_final["banner_color"] = data["banner_color"]
    _estado["programa"] = programa_final

    try:
        png = renderer.renderizar(programa_final)
        # Registrar las asignaciones finales en el historial (reemplaza las de
        # esas mismas semanas si el mes se vuelve a generar)
        db.respaldar()
        semanas_prog = [_lunes_semana(s) for s in programa_final.get("semanas", []) if _lunes_semana(s)]
        n = db.guardar_historial(engine.filas_historial(programa_final),
                                 semanas_a_limpiar=semanas_prog)
        programa_final["historial_guardado"] = True
        print(f"[OK] {n} asignación(es) guardadas en el historial ({db.DB_FILE.name})")
        # Auto-guardar borrador para que la última versión generada quede disponible
        BORRADOR_JSON.write_text(
            json.dumps(programa_final, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return jsonify({"ok": True, "path": str(png)})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


@app.route("/api/programa/guardar_borrador", methods=["POST"])
def api_guardar_borrador():
    """Aplica los cambios actuales al programa en memoria y lo guarda como borrador."""
    prog_base = _estado.get("programa")
    if not prog_base:
        return jsonify({"ok": False, "error": "Sin programa en memoria. Abre /editar primero."}), 400

    data    = request.get_json(force=True)
    cambios = data.get("cambios", {})
    programa_guardado = _aplicar_cambios(prog_base, cambios)
    programa_guardado = _limpiar_nulos(programa_guardado)
    if data.get("banner_color"):
        programa_guardado["banner_color"] = data["banner_color"]
    _estado["programa"] = programa_guardado

    try:
        BORRADOR_JSON.write_text(
            json.dumps(programa_guardado, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return jsonify({"ok": True})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


@app.route("/api/programa/descartar_borrador", methods=["POST"])
def api_descartar_borrador():
    """Elimina el borrador guardado para forzar una nueva asignación automática."""
    try:
        BORRADOR_JSON.unlink(missing_ok=True)
        return jsonify({"ok": True})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


@app.route("/api/disponibilidad")
def api_disponibilidad():
    """Si la guía de un mes está publicada en wol.jw.org (o ya en caché)."""
    try:
        anio, mes = int(request.args.get("anio", "")), int(request.args.get("mes", ""))
    except ValueError:
        return jsonify({"ok": False, "error": "Año o mes inválido"}), 400
    return jsonify({"ok": True, "anio": anio, "mes": mes,
                    "estado": guia.disponibilidad_mes(anio, mes)})


@app.route("/api/config", methods=["POST"])
def api_config():
    """Guarda preferencias que el programa recuerda (ej. mostrar la fila de limpieza)."""
    data = request.get_json(force=True)
    cambios = {}
    if "mostrar_limpieza" in data:
        cambios["mostrar_limpieza"] = bool(data["mostrar_limpieza"])
    if data.get("dia_fds") in ("Sábado", "Domingo"):
        cambios["dia_fds"] = data["dia_fds"]
    if data.get("dia_reunion") in weekly_parser.DIAS_SEMANA:
        cambios["dia_reunion"] = data["dia_reunion"]
    nueva = config.guardar(**cambios)

    # Otro día de reunión: recalcular las fechas del programa abierto
    programa = _estado.get("programa")
    if "dia_reunion" in cambios and programa:
        for semana in programa.get("semanas", []):
            weekly_parser.aplicar_visita(semana, bool(semana.get("visita")))
        try:
            BORRADOR_JSON.write_text(json.dumps(programa, ensure_ascii=False, indent=2),
                                     encoding="utf-8")
        except OSError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 500
    return jsonify({"ok": True, "config": nueva})


def _marcar_semana(clave: str):
    """Agrega o quita el lunes de una semana de la lista `clave` de config.json."""
    data  = request.get_json(force=True)
    lunes = str(data.get("semana", "")).strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", lunes):
        return jsonify({"ok": False, "error": "Semana inválida"}), 400
    semanas = [s for s in config.leer()[clave] if s != lunes]
    if data.get("activa"):
        semanas.append(lunes)
    config.guardar(**{clave: sorted(semanas)})
    return jsonify({"ok": True})


@app.route("/api/asamblea", methods=["POST"])
def api_asamblea():
    """
    Marca o desmarca una semana de asamblea. Se recuerda en config.json para
    que, al volver a generar el mes, esa semana no reciba asignaciones.
    """
    return _marcar_semana("semanas_asamblea")


@app.route("/api/visita", methods=["POST"])
def api_visita():
    """Marca o desmarca la semana de la visita del superintendente (reunión el martes)."""
    return _marcar_semana("semanas_visita")


@app.route("/guia/<lunes_iso>")
def ver_guia(lunes_iso: str):
    """Sirve la guía semanal sanitizada para el Side View del editor."""
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", lunes_iso):
        return "Fecha inválida", 400
    try:
        lunes = date.fromisoformat(lunes_iso)
    except ValueError:
        return "Fecha inválida", 400

    try:
        datos = guia.obtener_html_semana(lunes)
        return render_template(
            "guia_panel.html",
            rango=datos["rango"],
            fuente=datos["fuente"],
            contenido=datos["html"],
            url_wol=datos["url_wol"],
            url_jw=datos["url_jw"],
            error=None,
        )
    except RuntimeError as exc:
        return render_template(
            "guia_panel.html",
            rango=guia.rango_texto(lunes),
            fuente="",
            contenido="",
            url_wol=guia.url_semana(lunes),
            url_jw=guia.urls_cuadernillo_jw(lunes)[0],
            error=str(exc),
        )


@app.route("/api/atalaya", methods=["POST"])
def api_atalaya():
    """
    Configura, cambia u oculta la fila anual 'Conductor Atalaya'.
    Al activar un suplente en una semana, las demás semanas no-asamblea reciben
    por defecto al titular (rol Conductor_Atalaya) para no quedar vacías.
    """
    data   = request.get_json(force=True)
    accion = str(data.get("accion", "")).strip()
    programa = _estado.get("programa")
    personal = db.listar_personas()
    titular = _titular_atalaya(personal)
    suplentes = dict(config.leer().get("atalaya_suplente") or {})

    if accion == "ocultar":
        semanas_limpiar = [str(s).strip() for s in data.get("semanas", []) if str(s).strip()]
        if not semanas_limpiar and programa:
            semanas_limpiar = [_lunes_semana(s) for s in programa.get("semanas", []) if _lunes_semana(s)]
        for l_iso in semanas_limpiar:
            suplentes.pop(l_iso, None)
        nueva_cfg = config.guardar(atalaya_suplente=suplentes)
        if programa:
            for semana in programa.get("semanas", []):
                if _lunes_semana(semana) in semanas_limpiar:
                    semana["asignaciones"].get("fin_de_semana", {}).pop("atalaya", None)
            try:
                BORRADOR_JSON.write_text(json.dumps(programa, ensure_ascii=False, indent=2),
                                         encoding="utf-8")
            except OSError as exc:
                return jsonify({"ok": False, "error": str(exc)}), 500
        return jsonify({"ok": True, "atalaya_suplente": nueva_cfg["atalaya_suplente"]})

    lunes  = str(data.get("semana", "")).strip()
    nombre = str(data.get("nombre", "")).strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", lunes):
        return jsonify({"ok": False, "error": "Semana inválida"}), 400

    if nombre and nombre != titular:
        suplentes[lunes] = nombre
    else:
        suplentes.pop(lunes, None)

    if programa:
        semanas_prog = programa.get("semanas", [])
        if nombre:
            for semana in semanas_prog:
                fds = semana["asignaciones"].setdefault("fin_de_semana", {})
                if _lunes_semana(semana) == lunes:
                    fds["atalaya"] = [nombre]
                elif not semana.get("asamblea") and not (fds.get("atalaya") or [None])[0]:
                    if titular:
                        fds["atalaya"] = [titular]
        else:
            # Verificar si alguna otra semana del mes sigue teniendo excepción
            otras_con_sup = [
                _lunes_semana(s) for s in semanas_prog
                if _lunes_semana(s) != lunes
                and _lunes_semana(s) in suplentes
            ]
            for semana in semanas_prog:
                fds = semana["asignaciones"].setdefault("fin_de_semana", {})
                if _lunes_semana(semana) == lunes:
                    if otras_con_sup and titular:
                        fds["atalaya"] = [titular]
                    else:
                        fds.pop("atalaya", None)
            if not otras_con_sup:
                for semana in semanas_prog:
                    semana["asignaciones"].get("fin_de_semana", {}).pop("atalaya", None)
        try:
            BORRADOR_JSON.write_text(json.dumps(programa, ensure_ascii=False, indent=2),
                                     encoding="utf-8")
        except OSError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 500

    nueva_cfg = config.guardar(atalaya_suplente=suplentes)
    return jsonify({"ok": True, "atalaya_suplente": nueva_cfg["atalaya_suplente"]})


@app.route("/api/limpieza", methods=["POST"])
def api_limpieza():
    """
    Guarda los grupos de limpieza (orden, encargados, semana de inicio) y
    recalcula la rotación del programa abierto, conservando las limpiezas
    especiales. Los demás cambios se guardan antes con el borrador.
    """
    data = request.get_json(force=True)
    orden = [str(g).strip() for g in data.get("orden", []) if str(g).strip()]
    if len(orden) < 2:
        return jsonify({"ok": False, "error": "Indica al menos 2 grupos"}), 400
    primer_lunes = str(data.get("primer_lunes", "")).strip()
    grupo_inicial = str(data.get("grupo_inicial", "")).strip()
    if primer_lunes and grupo_inicial:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", primer_lunes):
            return jsonify({"ok": False, "error": "Fecha de referencia inválida"}), 400
        inicio = limpieza.calcular_inicio(
            date.fromisoformat(primer_lunes),
            orden,
            grupo_inicial,
            bool(data.get("invertido")),
        )
    else:
        inicio = str(data.get("inicio", "")).strip()
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", inicio):
            return jsonify({"ok": False, "error": "Fecha de inicio inválida"}), 400
    encargados = {
        g: [str(n).strip() for n in data.get("encargados", {}).get(g, []) if str(n).strip()][:2]
        for g in orden
    }
    cfg = config.guardar(limpieza={"orden": orden, "encargados": encargados, "inicio": inicio})

    programa = _estado.get("programa")
    if programa:
        for semana in programa.get("semanas", []):
            lunes = _lunes_semana(semana)
            nueva = limpieza.calcular(date.fromisoformat(lunes) if lunes else None, cfg["limpieza"])
            anterior = limpieza.normalizar(semana["asignaciones"].get("limpieza"))
            for r in limpieza.REUNIONES:
                nueva[r]["especial"] = anterior[r]["especial"]
            semana["asignaciones"]["limpieza"] = nueva
        try:
            BORRADOR_JSON.write_text(json.dumps(programa, ensure_ascii=False, indent=2),
                                     encoding="utf-8")
        except OSError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 500
    return jsonify({"ok": True, "config": cfg["limpieza"]})


@app.route("/imagen")
def imagen():
    png = renderer.OUTPUT_PNG
    if not png.exists():
        return "Imagen no generada aún", 404
    resp = send_file(str(png), mimetype="image/png", max_age=0, etag=False)
    resp.headers["Cache-Control"] = "no-store"   # nunca mostrar/descargar una imagen anterior
    return resp


# ─────────────────────────────────────────────────────────────────────────────
# API de gestión de personal
# ─────────────────────────────────────────────────────────────────────────────

def _guardar_foto_b64(nombre: str, foto_b64: str) -> str:
    """Valida un data URI / base64 de imagen, lo guarda en fotos/ y devuelve el nombre."""
    import base64 as _b64
    import binascii

    if not foto_b64 or not isinstance(foto_b64, str):
        raise ValueError("Imagen vacía o inválida")
    if "," in foto_b64:
        header, _, encoded = foto_b64.partition(",")
    else:
        header, encoded = "", foto_b64
    header_l = header.lower()
    ext = "jpg" if ("jpeg" in header_l or "jpg" in header_l) else \
          "webp" if "webp" in header_l else "png"
    try:
        raw = _b64.b64decode(encoded.strip(), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("Formato base64 de imagen inválido") from exc
    if not raw:
        raise ValueError("Imagen vacía")
    # Nombre de archivo seguro: sin separadores de carpeta ni caracteres inválidos
    seguro = "".join(c for c in nombre if c not in '\\/:*?"<>|').strip(" .") or "foto"
    foto_nombre = f"{seguro}.{ext}"
    FOTOS_DIR.mkdir(parents=True, exist_ok=True)
    (FOTOS_DIR / foto_nombre).write_bytes(raw)
    return foto_nombre


@app.route("/api/personal/actualizar", methods=["POST"])
def api_actualizar():
    """Actualiza Roles, Género, Ausencias, cónyuge y (opcional) foto de una persona."""
    try:
        data   = request.get_json(force=True)
        nombre = data.get("nombre", "").strip()
        if not nombre:
            return jsonify({"ok": False, "error": "Nombre requerido"}), 400

        roles_validos = [r for r in data.get("roles", []) if r in ROLES_OFICIALES]
        if not db.actualizar_persona(nombre, data.get("genero", "H"), roles_validos,
                                     data.get("ausencias", "")):
            return jsonify({"ok": False, "error": f"'{nombre}' no encontrado"}), 404

        foto_b64 = data.get("foto_b64", "")
        if foto_b64:
            try:
                foto_nombre = _guardar_foto_b64(nombre, foto_b64)
            except ValueError as exc:
                return jsonify({"ok": False, "error": str(exc)}), 400
            db.actualizar_foto(nombre, foto_nombre)

        db.asignar_matrimonio(nombre, data.get("conyuge", "").strip())
        return jsonify({"ok": True})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


@app.route("/api/personal/foto", methods=["POST"])
def api_foto():
    """Cambia o actualiza únicamente la foto de una persona existente."""
    try:
        data   = request.get_json(force=True)
        nombre = data.get("nombre", "").strip()
        if not nombre:
            return jsonify({"ok": False, "error": "Nombre requerido"}), 400
        if not db.existe_persona(nombre):
            return jsonify({"ok": False, "error": f"'{nombre}' no encontrado"}), 404

        foto_b64 = data.get("foto_b64", "")
        try:
            foto_nombre = _guardar_foto_b64(nombre, foto_b64)
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400

        db.actualizar_foto(nombre, foto_nombre)
        return jsonify({
            "ok": True,
            "foto_path": foto_nombre,
            "foto": renderer._foto_a_b64(foto_nombre),
        })
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


@app.route("/api/personal/nuevo", methods=["POST"])
def api_nuevo():
    """Agrega una nueva persona a la base de datos, guardando la foto si viene."""
    try:
        data   = request.get_json(force=True)
        nombre = data.get("nombre", "").strip()
        if not nombre:
            return jsonify({"ok": False, "error": "Nombre requerido"}), 400

        if db.existe_persona(nombre):
            return jsonify({"ok": False, "error": f"'{nombre}' ya existe en el catálogo"}), 409

        # Guardar foto si viene como data URI base64
        foto_path = ""
        foto_b64  = data.get("foto_b64", "")
        if foto_b64:
            try:
                foto_path = _guardar_foto_b64(nombre, foto_b64)
            except ValueError as exc:
                return jsonify({"ok": False, "error": str(exc)}), 400

        roles_validos = [r for r in data.get("roles", []) if r in ROLES_OFICIALES]
        db.crear_persona(
            nombre,
            genero    = data.get("genero", "H"),
            roles     = roles_validos,
            foto_path = foto_path,
            ausencias = data.get("ausencias", ""),
        )

        # Vincular cónyuge si se indicó
        conyuge = data.get("conyuge", "").strip()
        if conyuge:
            db.asignar_matrimonio(nombre, conyuge)
        return jsonify({"ok": True})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


@app.route("/api/personal/toggle_activo", methods=["POST"])
def api_toggle_activo():
    """Cambia el estado Activo de una persona."""
    try:
        data   = request.get_json(force=True)
        nombre = data.get("nombre", "").strip()
        if not nombre:
            return jsonify({"ok": False, "error": "Nombre requerido"}), 400

        nuevo = db.alternar_activo(nombre)
        if nuevo is None:
            return jsonify({"ok": False, "error": f"'{nombre}' no encontrado"}), 404
        return jsonify({"ok": True, "activo": nuevo})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


# ─────────────────────────────────────────────────────────────────────────────
# Punto de entrada standalone
# ─────────────────────────────────────────────────────────────────────────────

def run(port: int = 5000, open_browser: bool = True) -> None:
    import threading
    import time
    import webbrowser

    if open_browser:
        def _abrir():
            time.sleep(1.2)
            webbrowser.open_new_tab(f"http://127.0.0.1:{port}/editar")
        threading.Thread(target=_abrir, daemon=True).start()

    print(f"\n  Servidor iniciado → http://127.0.0.1:{port}/editar\n")
    app.run(host="127.0.0.1", port=port, debug=False, use_reloader=False)


if __name__ == "__main__":
    run()
