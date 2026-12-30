"""
Pruebas del sistema completo (sin internet ni Chrome).

    python -m pytest tests -q
"""

from __future__ import annotations

import json
from collections import Counter
from datetime import date, timedelta

import pandas as pd
import pytest
from jinja2 import Environment, FileSystemLoader

import app as app_mod
import assignator
import config
import db
import guia
import limpieza
import renderer
from conftest import PAGINA_WOL, RAIZ, http_404, sembrar_personal


# ─────────────────────────────────────────────────────────────────────────────
# Utilidades
# ─────────────────────────────────────────────────────────────────────────────

def nombres_reunion(asig: dict, reunion: str) -> list[str]:
    """Todos los nombres asignados en una reunión ('ES' o 'FDS') de una semana."""
    if reunion == "FDS":
        return [n for lst in asig["fin_de_semana"].values() for n in lst]
    nombres = [n for lst in asig["entre_semana"].values() for n in lst]
    for sec in ("tesoros", "maestros", "vida_cristiana"):
        for parte in asig[sec]:
            nombres += [parte.get(k) for k in ("asignado", "lector", "trigo", "ayudante") if k in parte]
    return nombres


def generar_y_guardar(mes: str) -> dict:
    prog = assignator.generar_programa(mes)
    db.guardar_historial(assignator.filas_historial(prog))
    return prog


# ─────────────────────────────────────────────────────────────────────────────
# Base de datos
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("entrada, esperado", [
    ("Cámara", "Camara"), ("camara ", "Camara"), ("Diamante 1", "Diamante_1"),
    ("diamante-2", "Diamante_2"), ("PRESIDENTE", "Presidente_ES"), ("presidente fds", "Presidente_FDS"),
    ("Acomodadores", "Acomodador"), ("lector libro", "Lector_Libro"), ("RolNuevo", "RolNuevo"),
])
def test_normalizar_rol(entrada, esperado):
    assert db.normalizar_rol(entrada) == esperado


def test_crud_personas(entorno):
    db.crear_persona("Ana", "m", ["Trigo", "ayudante", "Trigo"], ausencias=" 04/11 ,, 11/11")
    db.crear_persona("Luis", "H", ["Camara"])
    ana = next(p for p in db.listar_personas() if p["nombre"] == "Ana")
    assert ana["genero"] == "M" and ana["roles"] == ["Trigo", "Ayudante"]
    assert ana["ausencias"] == "04/11, 11/11" and ana["activo"]

    assert db.actualizar_persona("Luis", "H", ["Zoom"], "")
    assert not db.actualizar_persona("Nadie", "H", [], "")

    db.asignar_matrimonio("Luis", "Ana")
    ids = {p["nombre"]: p["matrimonio_id"] for p in db.listar_personas()}
    assert ids["Luis"] == ids["Ana"] is not None
    db.asignar_matrimonio("Luis", "")
    assert all(p["matrimonio_id"] is None for p in db.listar_personas())

    assert db.alternar_activo("Ana") is False
    assert db.alternar_activo("Ana") is True
    assert db.alternar_activo("Nadie") is None


def test_migracion_desde_excel(entorno):
    pd.DataFrame([
        {"Nombre": "Juan", "Genero": "H", "Roles": "Presidente, Diamante 1, Cámara",
         "Matrimonio_ID": 1, "Foto_Path": "juan.jpg", "Carga_Acumulada": 5,
         "Ausencias": float("nan"), "Activo": "Sí"},
        {"Nombre": "Ana", "Genero": "M", "Roles": "Trigo", "Matrimonio_ID": 1,
         "Foto_Path": float("nan"), "Carga_Acumulada": float("nan"), "Ausencias": "04/11",
         "Activo": "No"},
    ]).to_excel(db.EXCEL_FILE, index=False, sheet_name="Personal")
    db.inicializar()
    personas = {p["nombre"]: p for p in db.listar_personas()}
    assert personas["Juan"]["roles"] == ["Presidente_ES", "Diamante_1", "Camara"]
    assert personas["Juan"]["foto_path"] == "juan.jpg"
    assert personas["Ana"]["activo"] is False and personas["Ana"]["ausencias"] == "04/11"
    # Segunda inicialización: no duplica
    db.inicializar()
    assert len(db.listar_personas()) == 2

    salida = entorno["dir"] / "export.xlsx"
    assert db.exportar_excel(salida) == 2
    assert set(pd.read_excel(salida)["Nombre"]) == {"Juan", "Ana"}


def test_historial_idempotente(entorno):
    sembrar_personal()
    prog = generar_y_guardar("2026-11")
    n = len(db.historial(mes="2026-11"))
    assert n > 0
    db.guardar_historial(assignator.filas_historial(prog))
    assert len(db.historial(mes="2026-11")) == n
    assert db.mes_anterior("2027-01") == "2026-12"


# ─────────────────────────────────────────────────────────────────────────────
# Guía de actividades
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("anio", [2026, 2027])
def test_lunes_del_mes_cubre_todas_las_reuniones(anio):
    for mes in range(1, 13):
        lunes = guia.lunes_del_mes(anio, mes)
        assert 4 <= len(lunes) <= 5
        assert all(l.weekday() == 0 for l in lunes)
        assert all(guia.weekly_parser.calcular_dia_reunion(l).month == mes for l in lunes)
        assert all(b - a == timedelta(days=7) for a, b in zip(lunes, lunes[1:]))


def test_rango_texto():
    assert guia.rango_texto(date(2027, 1, 4)) == "4 a 10 de enero de 2027"
    assert guia.rango_texto(date(2026, 11, 30)) == "30 de noviembre a 6 de diciembre de 2026"
    assert guia.rango_texto(date(2026, 12, 28)) == "28 de diciembre de 2026 a 3 de enero de 2027"


def test_extraer_guia_ignora_la_atalaya():
    secciones, _ = guia._extraer_guia(PAGINA_WOL, "https://wol.jw.org/x")
    assert len(secciones["tesoros"]) == 3
    assert len(secciones["maestros"]) == 3
    assert secciones["vida_cristiana"] == ["7. Necesidades de la congregación",
                                           "8. Estudio bíblico de la congregación"]


def test_obtener_semana_usa_cache(entorno):
    lunes = date(2026, 11, 2)
    semana = guia.obtener_semana(lunes)
    assert semana["fecha_reunion"] == date(2026, 11, 4)
    assert [p["tipo"] for p in semana["partes"]["maestros"]] == ["Pareja", "Pareja", "Discurso_H"]
    assert semana["partes"]["vida_cristiana"][-1]["rol"] == "Libro"
    n = len(entorno["pedidas"])
    guia.obtener_semana(lunes)
    assert len(entorno["pedidas"]) == n          # segunda vez: desde caché


def test_carpeta_bloqueada_no_pierde_la_guia(entorno, monkeypatch):
    """Windows (ransomware/OneDrive) bloquea escribir: la guía descargada se usa igual."""
    bloqueo = entorno["dir"] / "bloqueado"
    bloqueo.write_text("soy un archivo")               # mkdir/escritura dentro fallan
    monkeypatch.setattr(guia, "CACHE_DIR", bloqueo / "cache_guias")
    semana = guia.obtener_semana(date(2026, 11, 2))
    assert semana["fecha_reunion"] == date(2026, 11, 4)
    assert guia.disponibilidad_mes(2026, 12) == "disponible"


def test_verificar_escritura(entorno, monkeypatch):
    import paths
    monkeypatch.setattr(paths, "external_path",
                        lambda rel="": entorno["dir"] / rel if rel else entorno["dir"])
    (entorno["dir"] / "cache_guias").mkdir()
    assert paths.verificar_escritura() is None
    bloqueo = entorno["dir"] / "bloqueado"
    bloqueo.write_text("x")
    monkeypatch.setattr(paths, "external_path",
                        lambda rel="": bloqueo / rel if rel else bloqueo)
    mensaje = paths.verificar_escritura()
    assert mensaje and "ransomware" in mensaje and str(bloqueo) in mensaje


def test_base_inaccesible_da_mensaje_claro(entorno, monkeypatch):
    monkeypatch.setattr(db, "DB_FILE", entorno["dir"] / "no_existe" / "programa.db")
    with pytest.raises(RuntimeError, match="Windows está bloqueando"):
        db.listar_personas()


def test_respaldo_desde_jw_org(entorno, monkeypatch):
    lunes = date(2027, 3, 1)                     # wol simulado no la tiene
    indice = ('<a href="/es/biblioteca/guia-actividades-reunion-testigos-jehova/marzo-abril-2027-mwb/'
              'Vida-y-Ministerio-Cristianos-1-a-7-de-marzo-de-2027/">1-7 de marzo</a>')
    original = guia._descargar

    def descargar(url):
        if url.endswith("marzo-abril-2027-mwb/"):
            return indice
        if "1-a-7-de-marzo" in url:
            return PAGINA_WOL.replace("todayItem pub-mwb", "x")
        return original(url)

    monkeypatch.setattr(guia, "_descargar", descargar)
    semana = guia.obtener_semana(lunes)
    assert "jw.org" in guia.fuente_semana[lunes]
    assert len(semana["partes"]["tesoros"]) == 3


def test_disponibilidad(entorno, monkeypatch):
    assert guia.disponibilidad_mes(2026, 12) == "disponible"
    assert guia.disponibilidad_mes(2027, 6) == "no_disponible"

    import urllib.error
    monkeypatch.setattr(guia, "_consultas", {})

    def sin_red(url):
        raise urllib.error.URLError("sin red")

    monkeypatch.setattr(guia, "_descargar", sin_red)
    assert guia.disponibilidad_mes(2027, 7) == "sin_conexion"
    assert guia.disponibilidad_mes(2026, 12) == "disponible"   # ya en caché


def test_input_html_tiene_prioridad(entorno):
    entorno["dir"].joinpath("input_html").mkdir()
    html = PAGINA_WOL.replace("<h1>X</h1>", "").replace(
        "</body>", "<article><h3>Vida y Ministerio (2 a 8 de noviembre de 2026)</h3></article></body>")
    (entorno["dir"] / "input_html" / "semana.html").write_text(html, encoding="utf-8")
    semanas, avisos = guia.obtener_semanas_mes(2026, 11)
    assert semanas[0]["archivo"] == "semana.html" and not avisos


# ─────────────────────────────────────────────────────────────────────────────
# Motor de asignación
# ─────────────────────────────────────────────────────────────────────────────

def test_doce_meses_sin_huecos_ni_duplicados(entorno):
    sembrar_personal()
    db.actualizar_persona("Hermana 05", "M", ["Trigo", "Ayudante"], "04/11, 11/11")
    db.alternar_activo("Hermano 10")
    personas = {p["nombre"]: p for p in db.listar_personas()}

    meses = [f"2026-{m:02d}" for m in range(3, 13)] + ["2027-01", "2027-02"]
    anterior_es: set[str] = set()
    for mes in meses:
        prog = generar_y_guardar(mes)
        assert prog["avisos"] == [], (mes, prog["avisos"])
        for semana in prog["semanas"]:
            asig = semana["asignaciones"]
            es, fds = nombres_reunion(asig, "ES"), nombres_reunion(asig, "FDS")
            assert None not in es + fds, (mes, semana["fecha_exacta"])
            assert len(es) == len(set(es)), (mes, Counter(es).most_common(2))
            assert len(fds) == len(set(fds)), (mes, Counter(fds).most_common(2))
            assert "Hermano 10" not in es + fds                     # inactivo
            if semana["fecha_reunion"] in ("2026-11-04", "2026-11-11"):
                assert "Hermana 05" not in es + fds                 # ausente
            assert not any("Conductor_Atalaya" in personas[n]["roles"] for n in fds)
            for parte in asig["maestros"]:
                if parte["tipo"] == "Discurso_H":
                    assert personas[parte["asignado"]]["genero"] == "H"
            # Descanso: partes que no son logística no se repiten en semanas seguidas
            logistica = {n for k in ("camara", "zoom", "acomodadores")
                         for n in asig["entre_semana"][k]}
            assert not (set(es) - logistica) & anterior_es, (mes, semana["fecha_exacta"])
            anterior_es = set(es) - logistica


def test_reparto_equitativo_y_rotacion_mensual(entorno):
    sembrar_personal()
    generar_y_guardar("2026-10")
    prog = generar_y_guardar("2026-11")
    carga = Counter(f["nombre"] for f in db.historial(mes="2026-11") if f["reunion"] == "ES")
    hermanas = [carga.get(f"Hermana {i:02d}", 0) for i in range(1, 17)]
    assert max(hermanas) - min(hermanas) <= 1
    # Pocas repeticiones del mismo rol "de discurso" respecto al mes anterior
    def roles(mes):
        return {(f["nombre"], f["rol"]) for f in db.historial(mes=mes)
                if f["reunion"] == "ES" and f["rol"] not in ("Camara", "Zoom", "Acomodador")}
    repetidos = roles("2026-10") & roles("2026-11")
    assert len(repetidos) <= len(roles("2026-11")) * 0.25
    assert prog["banner_color"] in config.PALETA_BANNER


def test_personal_insuficiente_llena_y_avisa(entorno):
    db.crear_persona("Solo", "H", list(db.ROLES_OFICIALES))
    prog = assignator.generar_programa("2026-11")
    for semana in prog["semanas"]:
        assert "Solo" in nombres_reunion(semana["asignaciones"], "ES")
    assert any("más de una parte" in a for a in prog["avisos"])
    # Avisos agrupados: el mismo aviso no aparece repetido
    assert len(prog["avisos"]) == len(set(prog["avisos"]))


def test_semana_sin_guia_asigna_logistica(entorno):
    sembrar_personal()
    prog = assignator.generar_programa("2027-03")     # no publicada en la red simulada
    assert prog["semanas"] and all("No se pudo obtener" in a for a in prog["avisos"])
    asig = prog["semanas"][0]["asignaciones"]
    assert asig["tesoros"] == [] and None not in asig["entre_semana"]["presidente"]


# ─────────────────────────────────────────────────────────────────────────────
# Aplicación web
# ─────────────────────────────────────────────────────────────────────────────

@pytest.fixture
def cliente(entorno, monkeypatch):
    sembrar_personal()
    monkeypatch.setattr(renderer, "renderizar", lambda prog: renderer.OUTPUT_PNG)
    app_mod.app.config["TESTING"] = True
    return app_mod.app.test_client()


def test_editor_y_guardado(cliente, entorno):
    r = cliente.get("/editar?mes=2026-11")
    assert r.status_code == 200
    html = r.get_data(as_text=True)
    assert 'id="input-mes" value="2026-11"' in html and "Noviembre" not in html.split("<script")[0]

    r = cliente.post("/guardar", json={"cambios": {"0|entre_semana|zoom|0": "Hermana 01"},
                                       "banner_color": "#123456"})
    assert r.get_json()["ok"]
    borrador = json.loads(app_mod.BORRADOR_JSON.read_text(encoding="utf-8"))
    assert borrador["banner_color"] == "#123456"
    assert borrador["semanas"][0]["asignaciones"]["entre_semana"]["zoom"] == ["Hermana 01"]
    assert any(f["nombre"] == "Hermana 01" and f["rol"] == "Zoom"
               for f in db.historial(mes="2026-11"))

    # Mismo mes → borrador; otro mes → programa nuevo
    assert "borrador guardado" in cliente.get("/editar").get_data(as_text=True)
    assert "borrador guardado" not in cliente.get("/editar?mes=2026-12").get_data(as_text=True)


def test_selectores_del_editor_filtran_por_rol_real(cliente):
    cliente.get("/editar?mes=2026-11")
    personal = app_mod._cargar_personal_con_fotos()
    tabla = app_mod._construir_tabla_editable(app_mod._estado["programa"], personal)
    roles_oficiales = set(db.ROLES_OFICIALES)
    for fila in tabla["filas"]:
        if fila["es_limpieza"]:
            continue
        for celda in fila["celdas"]:
            for slot in celda:
                if slot.get("es_necesidades") or slot.get("es_fijo") or slot.get("sin_parte"):
                    continue
                assert slot["rol"] in roles_oficiales, (fila["seccion"], fila["etiqueta"], slot["rol"])


def test_borrador_y_descartar(cliente):
    cliente.get("/editar?mes=2026-11")
    assert cliente.post("/api/programa/guardar_borrador",
                        json={"cambios": {}, "banner_color": "#000000"}).get_json()["ok"]
    assert app_mod.BORRADOR_JSON.exists()
    assert cliente.post("/api/programa/descartar_borrador").get_json()["ok"]
    assert not app_mod.BORRADOR_JSON.exists()


def test_api_personal(cliente):
    r = cliente.post("/api/personal/nuevo", json={"nombre": "Nuevo", "genero": "H",
                                                  "roles": ["Camara", "RolFalso"]})
    assert r.get_json()["ok"]
    assert cliente.post("/api/personal/nuevo", json={"nombre": "Nuevo"}).status_code == 409
    assert cliente.post("/api/personal/nuevo", json={"nombre": " "}).status_code == 400
    nuevo = next(p for p in db.listar_personas() if p["nombre"] == "Nuevo")
    assert nuevo["roles"] == ["Camara"]
    assert cliente.post("/api/personal/actualizar",
                        json={"nombre": "Nadie", "roles": []}).status_code == 404
    assert cliente.post("/api/personal/toggle_activo",
                        json={"nombre": "Nuevo"}).get_json()["activo"] is False
    assert cliente.get("/catalogo").status_code == 200


def test_actualizar_y_cambiar_foto_catalogo(cliente, entorno):
    """Permite cambiar/actualizar fotos desde tarjeta y modal con validación de base64."""
    import base64

    html = cliente.get("/catalogo").get_data(as_text=True)
    for marcador in ("modal-foto", "foto-canvas", "foto-zoom",
                     "abrirEditorFotoTarjeta", "guardarFotoAjustada"):
        assert marcador in html

    # PNG válido mínimo (1x1 px)
    png_b64 = "data:image/png;base64," + base64.b64encode(
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
        b"\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
    ).decode("ascii")

    # Errores controlados
    assert cliente.post("/api/personal/foto", json={"nombre": " ", "foto_b64": png_b64}).status_code == 400
    assert cliente.post("/api/personal/foto", json={"nombre": "Nadie", "foto_b64": png_b64}).status_code == 404
    assert cliente.post("/api/personal/foto", json={"nombre": "Hermana 01", "foto_b64": ""}).status_code == 400
    assert cliente.post("/api/personal/foto", json={"nombre": "Hermana 01", "foto_b64": "data:image/png;base64,!!!"}).status_code == 400

    # Cambio directo desde tarjeta (/api/personal/foto)
    r = cliente.post("/api/personal/foto", json={"nombre": "Hermana 01", "foto_b64": png_b64})
    assert r.status_code == 200
    data = r.get_json()
    assert data["ok"] and data["foto_path"] == "Hermana 01.png" and data["foto"].startswith("data:image/png;base64,")
    assert (app_mod.FOTOS_DIR / "Hermana 01.png").exists()
    p = next(x for x in db.listar_personas() if x["nombre"] == "Hermana 01")
    assert p["foto_path"] == "Hermana 01.png"
    assert "data:image/png;base64," in cliente.get("/catalogo").get_data(as_text=True)

    # Actualización conjunta de datos + foto (/api/personal/actualizar)
    jpg_b64 = "data:image/jpeg;base64," + base64.b64encode(b"\xff\xd8\xff\xe0TEST").decode("ascii")
    r2 = cliente.post("/api/personal/actualizar", json={
        "nombre": "Hermana 01", "genero": "M", "roles": ["Trigo", "Ayudante"],
        "ausencias": "04/11", "foto_b64": jpg_b64,
    })
    assert r2.status_code == 200 and r2.get_json()["ok"]
    p2 = next(x for x in db.listar_personas() if x["nombre"] == "Hermana 01")
    assert p2["foto_path"] == "Hermana 01.jpg" and p2["ausencias"] == "04/11"
    assert (app_mod.FOTOS_DIR / "Hermana 01.jpg").exists()


def test_api_config_y_disponibilidad(cliente):
    assert config.leer()["mostrar_limpieza"] is True
    cliente.post("/api/config", json={"mostrar_limpieza": False})
    assert config.leer()["mostrar_limpieza"] is False
    assert config.leer()["dia_reunion"] == "Miércoles"
    r = cliente.get("/api/disponibilidad?anio=2026&mes=12").get_json()
    assert r["estado"] == "disponible"
    assert cliente.get("/api/disponibilidad?anio=x").status_code == 400


# ─────────────────────────────────────────────────────────────────────────────
# Imagen final
# ─────────────────────────────────────────────────────────────────────────────

def test_plantilla_de_impresion(entorno):
    sembrar_personal()
    prog = assignator.generar_programa("2026-11")
    prog["banner_color"] = "#abcdef"
    env = Environment(loader=FileSystemLoader(str(RAIZ / "templates")))

    ctx = renderer._normalizar(prog, {}, mostrar_limpieza=True)
    html = env.get_template("programa.html").render(**ctx)
    assert "#abcdef" in html and "NOVIEMBRE 2026" in html and "Norte" in html
    for fila in ctx["filas"]:
        if fila["seccion"] in ("tesoros", "maestros", "vida_cristiana"):
            assert fila["icono"] == "" and fila["numero"] > 0
    assert not any(c.get("vacio") for f in ctx["filas"] if not f["es_limpieza"]
                   for celda in f["celdas"] for c in celda)

    ctx = renderer._normalizar(prog, {}, mostrar_limpieza=False)
    assert not any(f["es_limpieza"] for f in ctx["filas"])


# ─────────────────────────────────────────────────────────────────────────────
# Limpieza y semanas de asamblea
# ─────────────────────────────────────────────────────────────────────────────

GRUPOS = {"orden": ["Norte", "Central", "Sur"], "inicio": "2026-11-02",
          "encargados": {"Norte": ["Norlan", "Chaves"], "Central": ["Alexander", "Andrés"],
                         "Sur": ["Montoya", "Javier"]}}


def test_rotacion_de_limpieza():
    def turno(lunes):
        r = limpieza.calcular(date.fromisoformat(lunes), GRUPOS)
        return r["es"]["grupo"], r["es"]["encargado"], r["fds"]["encargado"]

    # Igual que la tabla de la congregación: los encargados se turnan en cada vuelta
    assert turno("2026-11-02") == ("Norte", "Norlan", "Chaves")
    assert turno("2026-11-09") == ("Central", "Alexander", "Andrés")
    assert turno("2026-11-16") == ("Sur", "Montoya", "Javier")
    assert turno("2026-11-23") == ("Norte", "Chaves", "Norlan")
    assert turno("2026-12-02") == ("Central", "Andrés", "Alexander")   # cualquier día de la semana
    assert turno("2026-12-14") == ("Norte", "Norlan", "Chaves")
    assert turno("2026-10-26") == ("Sur", "Javier", "Montoya")        # antes del inicio también rota
    # Si en el editor se cambia el grupo, se proponen los encargados de esa vuelta
    por_grupo = limpieza.encargados_por_grupo(date(2026, 11, 23), GRUPOS)
    assert por_grupo["es"]["Central"] == "Andrés" and por_grupo["fds"]["Central"] == "Alexander"
    assert por_grupo["es"]["Norte"] == "Chaves"
    # Borradores antiguos (solo el nombre del grupo)
    assert limpieza.normalizar("Sur")["fds"] == {"grupo": "Sur", "encargado": "", "especial": ""}
    assert limpieza.normalizar(None) == limpieza.vacia()


def test_semana_de_asamblea(entorno):
    sembrar_personal()
    config.guardar(limpieza=GRUPOS, semanas_asamblea=["2026-12-14"])
    prog = assignator.generar_programa("2026-12")
    semanas = {s["fecha_inicio"]: s for s in prog["semanas"]}
    asamblea = semanas["2026-12-14"]
    assert asamblea["asamblea"]
    assert not any(n for r in ("ES", "FDS") for n in nombres_reunion(asamblea["asignaciones"], r))
    # Su turno de limpieza se pierde: la semana siguiente sigue la rotación
    assert asamblea["asignaciones"]["limpieza"]["es"]["grupo"] == "Norte"
    assert semanas["2026-12-21"]["asignaciones"]["limpieza"]["es"]["grupo"] == "Central"
    assert all(any(nombres_reunion(s["asignaciones"], "ES")) for s in prog["semanas"] if not s["asamblea"])
    filas = assignator.filas_historial(prog)
    assert filas and not any(f["semana"] == "2026-12-14" for f in filas)

    ctx = renderer._normalizar(prog, {}, mostrar_limpieza=True)
    html = Environment(loader=FileSystemLoader(str(RAIZ / "templates"))) \
        .get_template("programa.html").render(**ctx)
    assert html.count('class="asamblea-overlay"') == 1 and "ASAMBLEA" in html


def test_filas_de_limpieza_en_la_imagen(entorno):
    sembrar_personal()
    config.guardar(limpieza=GRUPOS)
    prog = assignator.generar_programa("2026-11")
    prog["semanas"][0]["asignaciones"]["limpieza"]["fds"]["especial"] = "Limpieza <anual>"
    ctx = renderer._normalizar(prog, {}, mostrar_limpieza=True)
    secciones = [f["seccion"] for f in ctx["filas"]]
    leve, profunda = [i for i, s in enumerate(secciones) if s == "limpieza"]
    # Leve entre Vida Cristiana y Fin de semana; profunda al final
    assert secciones[leve - 1] == "vida_cristiana" and secciones[leve + 1] == "fin_de_semana"
    assert profunda == len(secciones) - 1
    assert not any(f["mostrar_cabecera"] for f in ctx["filas"] if f["seccion"] == "limpieza")
    assert ctx["filas"][leve]["celdas"][0] == {"grupo": "Norte", "encargado": "Norlan", "especial": ""}
    html = Environment(loader=FileSystemLoader(str(RAIZ / "templates"))) \
        .get_template("programa.html").render(**ctx)
    assert "Limpieza &lt;anual&gt;" in html and "Chaves" in html


def test_editor_limpieza_y_asamblea(cliente):
    config.guardar(limpieza=GRUPOS)
    html = cliente.get("/editar?mes=2026-11").get_data(as_text=True)
    assert "Limpieza leve" in html and "Limpieza profunda" in html and "0|limpieza|fds|especial" in html

    cambios = {"0|limpieza|es|encargado": "Otro", "0|limpieza|fds|especial": "LIMPIEZA ANUAL",
               "1|semana|asamblea|valor": "1"}
    assert cliente.post("/api/programa/guardar_borrador", json={"cambios": cambios}).get_json()["ok"]
    prog = app_mod._estado["programa"]
    assert prog["semanas"][0]["asignaciones"]["limpieza"]["es"]["encargado"] == "Otro"
    assert prog["semanas"][1]["asamblea"] is True

    assert cliente.post("/api/asamblea", json={"semana": "2026-11-09", "activa": True}).get_json()["ok"]
    assert config.leer()["semanas_asamblea"] == ["2026-11-09"]
    cliente.post("/api/asamblea", json={"semana": "2026-11-09", "activa": False})
    assert config.leer()["semanas_asamblea"] == []
    assert cliente.post("/api/asamblea", json={"semana": "x"}).status_code == 400

    # Cambiar los grupos recalcula la rotación y conserva la limpieza especial
    nuevos = {"orden": ["Este", "Oeste"], "inicio": "2026-11-02",
              "encargados": {"Este": ["E1", "E2"], "Oeste": ["O1"]}}
    assert cliente.post("/api/limpieza", json=nuevos).get_json()["ok"]
    lp = [s["asignaciones"]["limpieza"] for s in app_mod._estado["programa"]["semanas"]]
    assert lp[0]["es"] == {"grupo": "Este", "encargado": "E1", "especial": ""}
    assert lp[0]["fds"]["especial"] == "LIMPIEZA ANUAL"
    assert lp[1]["fds"]["encargado"] == "O1"
    assert cliente.post("/api/limpieza", json={"orden": [], "inicio": "2026-11-02"}).status_code == 400


def test_borrador_antiguo_toma_la_limpieza_nueva(cliente):
    """Un borrador de antes del cambio (solo el grupo) no debe exportar el formato viejo."""
    config.guardar(limpieza=GRUPOS)
    cliente.get("/editar?mes=2026-11")
    viejo = app_mod._estado["programa"]
    for s in viejo["semanas"]:
        s["asignaciones"]["limpieza"] = "Sur"
    app_mod.BORRADOR_JSON.write_text(json.dumps(viejo), encoding="utf-8")

    html = cliente.get("/editar?mes=2026-11").get_data(as_text=True)
    assert "borrador guardado" in html
    lp = app_mod._estado["programa"]["semanas"][0]["asignaciones"]["limpieza"]
    assert lp["es"] == {"grupo": "Norte", "encargado": "Norlan", "especial": ""}
    assert lp["fds"]["encargado"] == "Chaves"


def test_captura_fallida_explica_el_motivo(entorno, monkeypatch):
    """Si el navegador no genera la imagen, el error dice qué respondió (antes quedaba la vieja)."""
    import sys
    monkeypatch.setattr(renderer, "_buscar_navegadores", lambda: [sys.executable])
    html = entorno["dir"] / "x.html"
    html.write_text("<p>x</p>", encoding="utf-8")
    with pytest.raises(RuntimeError, match="no generó la imagen") as err:
        renderer._capturar(html, entorno["dir"] / "x.png", (100, 100))
    assert "--headless=new" in str(err.value) and "--headless:" in str(err.value)
    monkeypatch.setattr(renderer, "_buscar_navegadores", lambda: [])
    with pytest.raises(RuntimeError, match="Chrome ni Microsoft Edge"):
        renderer._capturar(html, entorno["dir"] / "x.png", (100, 100))


def test_fecha_del_fin_de_semana_configurable(cliente):
    cliente.post("/api/config", json={"dia_fds": "Sábado"})
    html = cliente.get("/editar?mes=2026-11").get_data(as_text=True)
    assert "Sábado 07/11" in html and 'value="Sábado" selected' in html
    prog = app_mod._estado["programa"]
    ctx = renderer._normalizar(prog, {}, mostrar_limpieza=True)
    assert ctx["headers"][0]["fecha_fds"] == "Sábado 07/11"
    impresion = Environment(loader=FileSystemLoader(str(RAIZ / "templates"))) \
        .get_template("programa.html").render(**ctx)
    assert 'class="fecha-fds"' in impresion and "Sábado 07/11" in impresion
    assert {f["fecha"] for f in assignator.filas_historial(prog) if f["reunion"] == "FDS"} >= {"2026-11-07"}

    # Cambiar a domingo se aplica sin reiniciar; un valor inválido se ignora
    cliente.post("/api/config", json={"dia_fds": "Domingo"})
    cliente.post("/api/config", json={"dia_fds": "Lunes"})
    assert config.leer()["dia_fds"] == "Domingo"
    assert "Domingo 08/11" in cliente.get("/editar?mes=2026-11").get_data(as_text=True)


def test_semana_de_visita(entorno):
    sembrar_personal()
    # Ausente el martes de la visita (no el miércoles regular)
    # Todos los ancianos ausentes el martes de la visita (no el miércoles regular):
    # esa semana no puede salir ninguno entre semana
    for p in db.listar_personas():
        if p["nombre"].startswith("Anciano"):
            db.actualizar_persona(p["nombre"], "H", p["roles"], "03/11")
    config.guardar(semanas_visita=["2026-11-02"])
    prog = assignator.generar_programa("2026-11")
    visita, normal = prog["semanas"][0], prog["semanas"][1]
    assert visita["visita"] and visita["fecha_reunion"] == "2026-11-03"
    assert visita["fecha_exacta"] == "Martes-03-11-26"
    assert not normal["visita"] and normal["fecha_exacta"].startswith("Miércoles")
    assert not any(n and n.startswith("Anciano") for n in nombres_reunion(visita["asignaciones"], "ES"))
    assert any(n and n.startswith("Anciano") for n in nombres_reunion(normal["asignaciones"], "ES"))
    assert {f["fecha"] for f in assignator.filas_historial(prog)
            if f["semana"] == "2026-11-02" and f["reunion"] == "ES"} == {"2026-11-03"}

    ctx = renderer._normalizar(prog, {}, mostrar_limpieza=True)
    html = Environment(loader=FileSystemLoader(str(RAIZ / "templates"))) \
        .get_template("programa.html").render(**ctx)
    assert "VISITA" in html and html.count('style="background:#ffedd5"') >= len(ctx["filas"])


def test_editor_visita_y_dia_de_reunion(cliente):
    html = cliente.get("/editar?mes=2026-11").get_data(as_text=True)
    assert "toggleVisita" in html and 'value="Miércoles" selected' in html
    cliente.post("/api/programa/guardar_borrador", json={"cambios": {"1|semana|visita|valor": "1"}})
    semana = app_mod._estado["programa"]["semanas"][1]
    assert semana["visita"] and semana["fecha_exacta"] == "Martes-10-11-26"
    assert cliente.post("/api/visita", json={"semana": "2026-11-09", "activa": True}).get_json()["ok"]
    assert config.leer()["semanas_visita"] == ["2026-11-09"]

    # Cambiar el día regular recalcula el programa abierto (la visita sigue en martes)
    cliente.post("/api/config", json={"dia_reunion": "Jueves"})
    semanas = app_mod._estado["programa"]["semanas"]
    assert semanas[0]["fecha_exacta"] == "Jueves-05-11-26"
    assert semanas[1]["fecha_exacta"] == "Martes-10-11-26"
    cliente.post("/api/programa/guardar_borrador", json={"cambios": {"1|semana|visita|valor": ""}})
    assert app_mod._estado["programa"]["semanas"][1]["fecha_exacta"] == "Jueves-12-11-26"
    cliente.post("/api/config", json={"dia_reunion": "Domingo"})
    assert config.leer()["dia_reunion"] == "Jueves"


def test_imagen_sin_cache(cliente):
    renderer.OUTPUT_PNG.write_bytes(b"png")
    assert cliente.get("/imagen").headers["Cache-Control"] == "no-store"


def test_necesidades_omite_persona_y_muestra_duracion(cliente, entorno, monkeypatch):
    """Necesidades de la congregación no asigna persona y muestra 'Necesidades' + duración."""
    html_necesidades = PAGINA_WOL.replace(
        "<h3>7. Necesidades de la congregación</h3>",
        "<h3>7. Necesidades de la congregación</h3><div><p>(8 mins.)</p></div>",
    )
    monkeypatch.setattr(guia, "_descargar", lambda url: html_necesidades)
    prog = assignator.generar_programa("2026-11")
    parte = prog["semanas"][0]["asignaciones"]["vida_cristiana"][0]
    assert parte["tipo"] == "Necesidades"
    assert parte["duracion"] == "(8 mins.)"
    assert "asignado" not in parte
    assert not any(f["rol"] == "Necesidades" for f in assignator.filas_historial(prog))

    # Plantilla de impresión
    ctx = renderer._normalizar(prog, {}, mostrar_limpieza=True)
    impresion = Environment(loader=FileSystemLoader(str(RAIZ / "templates"))) \
        .get_template("programa.html").render(**ctx)
    assert "necesidades-box" in impresion and "Necesidades" in impresion and "(8 mins.)" in impresion

    # Editor web y edición manual de la duración
    app_mod.BORRADOR_JSON.unlink(missing_ok=True)
    html_ed = cliente.get("/editar?mes=2026-11").get_data(as_text=True)
    assert "0|vida_cristiana|0|duracion" in html_ed and "(8 mins.)" in html_ed
    r = cliente.post("/api/programa/guardar_borrador",
                     json={"cambios": {"0|vida_cristiana|0|duracion": "(15 mins.)"}})
    assert r.get_json()["ok"]
    assert app_mod._estado["programa"]["semanas"][0]["asignaciones"]["vida_cristiana"][0]["duracion"] == "(15 mins.)"


def test_clasificacion_maestros_y_estudio_biblico(entorno):
    """Clasifica Maestros por descripción y activa Lector_Libro solo en estudios no-LFB."""
    import parser as weekly_parser

    html = """<html><body><article>
      <h2>TESOROS DE LA BIBLIA</h2>
        <h3>1. T1</h3><div><p>(10 mins.)</p></div>
        <h3>2. T2</h3><div><p>(10 mins.)</p></div>
        <h3>3. T3</h3><div><p>(4 mins.)</p></div>
      <h2>SEAMOS MEJORES MAESTROS</h2>
        <h3>4. Explique sus creencias</h3><div><p>(5 mins.) Discurso. ijwbq 90.</p></div>
        <h3>5. Explique sus creencias</h3><div><p>(4 mins.) Escenificación. ijwbq 140.</p></div>
        <h3>6. ¿Qué dirías?</h3><div><p>(5 mins.) Análisis con el auditorio.</p></div>
        <h3>7. Hagamos discípulos</h3><div><p>(2 mins.) Discurso a cargo del presidente de la reunión.</p></div>
        <h3>8. Empiece conversaciones</h3><div><p>(3 mins.) PREDICACIÓN INFORMAL. Invite a un familiar al discurso especial.</p></div>
      <h2>NUESTRA VIDA CRISTIANA</h2>
        <h3>9. Parte VC</h3><div><p>(15 mins.)</p></div>
        <h3>10. Estudio bíblico de la congregación</h3><div><p>(30 mins.) wcg cap. 17.</p></div>
    </article></body></html>"""
    sem = weekly_parser.parsear_html(html, "2 a 8 de noviembre de 2026.html")
    mae = sem["partes"]["maestros"]
    assert [p["tipo"] for p in mae] == ["Discurso_H", "Pareja", "Analisis", "Presidente", "Pareja"]
    assert mae[2]["rol"] == "Oveja" and mae[3]["duracion"] == "(2 mins.)"
    vc = sem["partes"]["vida_cristiana"]
    assert vc[-1]["tipo"] == "Libro" and vc[-1]["con_lector"] is True

    # Estudio con LFB → 1 persona (sin lector)
    vc_lfb = weekly_parser.parsear_vida_cristiana(
        ["7. Estudio bíblico de la congregación"], ["(30 mins.) lfb lecciones 74, 75."]
    )
    assert vc_lfb[0]["con_lector"] is False

    # Motor: Presidente no asigna persona, Analisis usa Oveja, wcg asigna Libro + Lector_Libro
    sembrar_personal()
    motor = assignator.Assignator(assignator._cargar_personal(), [sem], [])
    prog = motor.asignar_mes()
    prog["mes"] = "2026-11"
    asig = prog["semanas"][0]["asignaciones"]
    assert "asignado" not in asig["maestros"][3] and asig["maestros"][3]["tipo"] == "Presidente"
    lib = asig["vida_cristiana"][-1]
    assert lib["asignado"] and lib["lector"] and lib["asignado"] != lib["lector"]
    filas = assignator.filas_historial(prog)
    assert any(f["rol"] == "Lector_Libro" and f["nombre"] == lib["lector"] for f in filas)
    assert not any(f["rol"] == "Presidente" and f["seccion"] == "maestros" for f in filas)


def test_necesidades_alineacion_variantes_y_migracion(cliente, entorno):
    """Alinea Libro al final en semanas mixtas, detecta variantes y migra borradores."""
    import parser as weekly_parser

    # Última/única parte siendo Necesidades no se clasifica como Libro
    vc_unica = weekly_parser.parsear_vida_cristiana(
        ["7. Necesidades locales"], ["(15 minutos)"]
    )
    assert vc_unica == [{
        "rol": "Necesidades", "titulo": "7. Necesidades locales",
        "tipo": "Necesidades", "duracion": "(15 minutos)", "seccion": "Vida Cristiana",
    }]

    # Semanas mixtas: [Oveja, Libro] vs [Oveja, Necesidades, Libro]
    s1 = weekly_parser.construir_semana("s1", "2 a 8 de noviembre de 2026", date(2026, 11, 2), {
        "tesoros": ["1. A", "2. B", "3. C"],
        "maestros": ["4. Empiece conversaciones"],
        "vida_cristiana": ["7. Parte", "8. Estudio bíblico de la congregación"],
    })
    s2 = weekly_parser.construir_semana("s2", "9 a 15 de noviembre de 2026", date(2026, 11, 9), {
        "tesoros": ["1. A", "2. B", "3. C"],
        "maestros": ["4. Empiece conversaciones"],
        "vida_cristiana": ["7. Parte", "8. Necesidades de la congregación (7 mins.)",
                           "9. Estudio bíblico de la congregación"],
    })
    prog = assignator.Assignator(assignator._cargar_personal(), [s1, s2], []).asignar_mes()
    personal = app_mod._cargar_personal_con_fotos()
    tabla = app_mod._construir_tabla_editable(prog, personal)
    vc_rows = [f for f in tabla["filas"] if f["seccion"] == "vida_cristiana"]
    assert len(vc_rows) == 3
    assert vc_rows[1]["celdas"][0][0].get("sin_parte") is True
    assert vc_rows[1]["celdas"][1][0].get("es_necesidades") is True
    assert "Estudio del libro" in vc_rows[2]["etiqueta"]
    assert vc_rows[2]["celdas"][0][0]["rol"] == "Libro"
    assert vc_rows[2]["celdas"][1][0]["rol"] == "Libro"

    # Renderer también alinea Libro en la última fila
    ctx = renderer._normalizar(prog, {}, mostrar_limpieza=True)
    vc_r = [f for f in ctx["filas"] if f["seccion"] == "vida_cristiana"]
    assert len(vc_r) == 3
    assert vc_r[1]["celdas"][0][0].get("sin_parte") is True
    assert vc_r[1]["celdas"][1][0].get("es_necesidades") is True

    # Migración automática de borrador antiguo
    viejo = {
        "mes": "2026-11",
        "semanas": [{
            "fecha_inicio": "2026-11-02", "fecha_reunion": "2026-11-04",
            "rango_fechas": "2 a 8 de noviembre de 2026",
            "asignaciones": {
                "tesoros": [], "maestros": [],
                "vida_cristiana": [{
                    "rol": "Oveja", "tipo": "Oveja",
                    "titulo": "7. Necesidades de la congregación (12 mins.)",
                    "asignado": "Alguien",
                }],
                "entre_semana": {}, "fin_de_semana": {}, "limpieza": "Norte",
            },
        }],
    }
    migrado = app_mod._migrar_borrador(viejo)
    p0 = migrado["semanas"][0]["asignaciones"]["vida_cristiana"][0]
    assert p0["tipo"] == "Necesidades" and p0["duracion"] == "(12 mins.)" and "asignado" not in p0


def test_parejas_simetricas_ausencias_flexibles_y_nivel4(entorno):
    """Parejas simétricas, sin parejas mixtas no casadas, ausencias flexibles y nivel 4."""
    # Ausencias flexibles (sin cero, guión, año, rango, lunes de semana)
    p_a = assignator.Persona("A", "M", {"Trigo", "Ayudante"}, None, "", {"4/11"}, True)
    p_b = assignator.Persona("B", "M", {"Trigo", "Ayudante"}, None, "", {"04-11"}, True)
    p_c = assignator.Persona("C", "M", {"Trigo", "Ayudante"}, None, "", {"04/11/2026"}, True)
    p_d = assignator.Persona("D", "M", {"Trigo", "Ayudante"}, None, "", {"02/11-08/11"}, True)
    p_e = assignator.Persona("E", "M", {"Trigo", "Ayudante"}, None, "", {"02/11"}, True)
    p_f = assignator.Persona("F", "M", {"Trigo", "Ayudante"}, None, "", {"31/02"}, True)  # inválida no explota
    sem = {
        "rango_fechas": "2 a 8 de noviembre de 2026",
        "fecha_inicio": date(2026, 11, 2),
        "fecha_reunion": date(2026, 11, 4),
        "fecha_exacta": "Miércoles-04-11-26",
        "partes": {"tesoros": [], "maestros": [], "vida_cristiana": []},
    }
    motor = assignator.Assignator([p_a, p_b, p_c, p_d, p_e, p_f], [sem], [])
    for p in (p_a, p_b, p_c, p_d, p_e):
        assert motor._ausente_en_semana(p, db.ES, sem) is True, p.nombre
    assert motor._ausente_en_semana(p_f, db.ES, sem) is False

    # Parejas simétricas: tras (A, B) en semana 1, semana 2 no puede ser (B, A)
    m_pool = [
        assignator.Persona("M1", "M", {"Trigo", "Ayudante"}, None, "", set(), True),
        assignator.Persona("M2", "M", {"Trigo", "Ayudante"}, None, "", set(), True),
        assignator.Persona("M3", "M", {"Trigo", "Ayudante"}, None, "", set(), True),
    ]
    motor2 = assignator.Assignator(m_pool, [sem], [])
    motor2._registrar_pareja(m_pool[0], m_pool[1])
    assert "M2" in motor2._historial_parejas["M1"]
    assert "M1" in motor2._historial_parejas["M2"]

    # Nivel 4 con 2 personas: nunca duplica la misma persona en los 2 slots de la misma parte
    dos = [
        assignator.Persona("H1", "H", {"Camara"}, None, "", set(), True),
        assignator.Persona("H2", "H", {"Camara"}, None, "", set(), True),
    ]
    sem_cam = {
        **sem,
        "partes": {"tesoros": [], "maestros": [], "vida_cristiana": []},
    }
    prog_cam = assignator.Assignator(dos, [sem_cam], []).asignar_mes()
    cams = prog_cam["semanas"][0]["asignaciones"]["entre_semana"]["camara"]
    assert set(cams) == {"H1", "H2"}


def test_asamblea_limpia_historial_y_audit_mejorado(entorno):
    """Guardar con semanas_a_limpiar borra historial al marcar asamblea; audit lo respeta."""
    import audit

    sembrar_personal()
    prog = generar_y_guardar("2026-11")
    lunes0 = prog["semanas"][0]["fecha_inicio"]
    assert len(db.historial(semana=lunes0)) > 0

    # Marcar semana 0 como asamblea y guardar con semanas_a_limpiar
    prog["semanas"][0]["asamblea"] = True
    for sec in ("entre_semana", "fin_de_semana"):
        for k in prog["semanas"][0]["asignaciones"][sec]:
            prog["semanas"][0]["asignaciones"][sec][k] = [None] * len(prog["semanas"][0]["asignaciones"][sec][k])
    semanas_prog = [s["fecha_inicio"] for s in prog["semanas"]]
    db.guardar_historial(assignator.filas_historial(prog), semanas_a_limpiar=semanas_prog)
    assert db.historial(semana=lunes0) == []

    # Auditoría omite la semana de asamblea y detecta pareja mixta no casada
    personal_aud = audit.cargar_personal()
    aud = audit.Auditoria(prog, personal_aud)
    aud.run()
    assert not aud.errores, aud.errores

    prog_mala = json.loads(json.dumps(prog))
    prog_mala["semanas"][1]["asignaciones"]["maestros"] = [{
        "titulo": "4. Empiece", "tipo": "Pareja", "trigo": "Hermano 05", "ayudante": "Hermana 05",
    }]
    aud2 = audit.Auditoria(prog_mala, personal_aud)
    aud2.run()
    assert any("Pareja mixta" in e["detalle"] for e in aud2.errores)


def test_limpieza_calcular_inicio_y_api_simplificada(cliente):
    """calcular_inicio() y /api/limpieza simplificado (≥ 2 grupos, 2 integrantes)."""
    # 2 grupos, normal e invertido
    orden2 = ["Norte", "Sur"]
    encs2 = {"Norte": ["N1", "N2"], "Sur": ["S1", "S2"]}
    ini_norm = limpieza.calcular_inicio(date(2026, 11, 2), orden2, "Sur", invertido=False)
    cfg_norm = {"orden": orden2, "encargados": encs2, "inicio": ini_norm}
    r0 = limpieza.calcular(date(2026, 11, 2), cfg_norm)
    assert (r0["es"]["grupo"], r0["es"]["encargado"], r0["fds"]["encargado"]) == ("Sur", "S1", "S2")
    r1 = limpieza.calcular(date(2026, 11, 9), cfg_norm)
    assert (r1["es"]["grupo"], r1["es"]["encargado"], r1["fds"]["encargado"]) == ("Norte", "N2", "N1")

    ini_inv = limpieza.calcular_inicio(date(2026, 11, 2), orden2, "Norte", invertido=True)
    cfg_inv = {"orden": orden2, "encargados": encs2, "inicio": ini_inv}
    ri0 = limpieza.calcular(date(2026, 11, 2), cfg_inv)
    assert (ri0["es"]["grupo"], ri0["es"]["encargado"], ri0["fds"]["encargado"]) == ("Norte", "N2", "N1")
    ri2 = limpieza.calcular(date(2026, 11, 16), cfg_inv)
    assert (ri2["es"]["grupo"], ri2["es"]["encargado"], ri2["fds"]["encargado"]) == ("Norte", "N1", "N2")

    # API: rechaza menos de 2 grupos
    cliente.get("/editar?mes=2026-11")
    assert cliente.post("/api/limpieza", json={
        "orden": ["Solo"], "encargados": {"Solo": ["A", "B"]},
        "primer_lunes": "2026-11-02", "grupo_inicial": "Solo",
    }).status_code == 400

    # Conserva limpieza especial al recalcular con grupo_inicial + invertido
    cliente.post("/api/programa/guardar_borrador",
                 json={"cambios": {"0|limpieza|fds|especial": "LIMPIEZA ANUAL"}})
    r = cliente.post("/api/limpieza", json={
        "orden": ["Norte", "Central", "Sur"],
        "encargados": {"Norte": ["N1", "N2", "Extra"], "Central": ["C1", "C2"], "Sur": ["S1", "S2"]},
        "primer_lunes": "2026-11-02",
        "grupo_inicial": "Central",
        "invertido": True,
    })
    assert r.get_json()["ok"]
    assert r.get_json()["config"]["encargados"]["Norte"] == ["N1", "N2"]
    lp0 = app_mod._estado["programa"]["semanas"][0]["asignaciones"]["limpieza"]
    assert lp0["es"] == {"grupo": "Central", "encargado": "C2", "especial": ""}
    assert lp0["fds"]["especial"] == "LIMPIEZA ANUAL"


def test_candado_excepciones_y_guardado_fuera_de_rol(cliente):
    """El editor expone el candado global/puntual y /guardar acepta excepciones fuera de rol."""
    html = cliente.get("/editar?mes=2026-11").get_data(as_text=True)
    assert 'id="btn-candado"' in html and "toggleCandadoGlobal" in html
    assert "toggleCandadoSelector" in html and "intercambiarLimpieza" in html
    assert "grupos-inicial" in html and "grupos-preview" in html

    # Asignar una hermana a un puesto de Zoom (excepción fuera de rol) se guarda y renderiza
    r = cliente.post("/guardar", json={"cambios": {"0|entre_semana|zoom|0": "Hermana 02"}})
    assert r.get_json()["ok"]
    assert app_mod._estado["programa"]["semanas"][0]["asignaciones"]["entre_semana"]["zoom"] == ["Hermana 02"]
    assert any(f["nombre"] == "Hermana 02" and f["rol"] == "Zoom"
               for f in db.historial(mes="2026-11"))
    ctx = renderer._normalizar(app_mod._estado["programa"], {}, mostrar_limpieza=True)
    impresion = Environment(loader=FileSystemLoader(str(RAIZ / "templates"))) \
        .get_template("programa.html").render(**ctx)
    assert "H2" in impresion or "PROGRAMA" in impresion


def test_atalaya_suplente_excepcion_anual(cliente, entorno):
    """La fila Conductor Atalaya solo aparece si hay suplente y excluye a titular y suplente en FDS."""
    import audit

    # Sin suplente: ni editor ni renderer muestran la fila
    html_sin = cliente.get("/editar?mes=2026-11").get_data(as_text=True)
    assert "modal-atalaya" in html_sin
    assert "Conductor Atalaya" not in html_sin.split("<script")[0]
    ctx_sin = renderer._normalizar(app_mod._estado["programa"], {}, mostrar_limpieza=True)
    assert not any(f["etiqueta"] == "Conductor Atalaya" for f in ctx_sin["filas"])

    # Validación de semana inválida
    assert cliente.post("/api/atalaya", json={"semana": "x", "nombre": "Anciano 05"}).status_code == 400

    # Configurar suplente para la semana 2 (2026-11-09)
    r = cliente.post("/api/atalaya", json={"semana": "2026-11-09", "nombre": "Anciano 05"})
    assert r.status_code == 200 and r.get_json()["ok"]
    assert config.leer()["atalaya_suplente"] == {"2026-11-09": "Anciano 05"}

    # Editor y plantilla de impresión muestran la fila solo con Anciano 05 en semana 2
    html_con = cliente.get("/editar?mes=2026-11").get_data(as_text=True)
    assert "Conductor Atalaya" in html_con
    prog = assignator.generar_programa("2026-11")
    sem2 = prog["semanas"][1]
    assert sem2["asignaciones"]["fin_de_semana"]["atalaya"] == ["Anciano 05"]
    fds_log_sem2 = [
        n for k in ("presidente", "camara", "zoom", "acomodadores")
        for n in sem2["asignaciones"]["fin_de_semana"][k]
    ]
    assert "Anciano 05" not in fds_log_sem2       # suplente fuera de logística FDS
    assert "Anciano 01" not in fds_log_sem2       # titular sigue fuera de logística FDS
    assert any(f["rol"] == "Conductor_Atalaya" and f["nombre"] == "Anciano 05"
               for f in assignator.filas_historial(prog))

    # Auditoría pasa con 0 errores
    aud = audit.Auditoria(prog, audit.cargar_personal())
    aud.run()
    assert not aud.errores, aud.errores

    ctx_con = renderer._normalizar(prog, {}, mostrar_limpieza=True)
    fila_at = next(f for f in ctx_con["filas"] if f["etiqueta"] == "Conductor Atalaya")
    assert fila_at["celdas"][0][0]["nombre"] == "Anciano 01"   # titular por defecto en otras semanas
    assert fila_at["celdas"][1][0]["nombre"] == "Anciano 05"   # suplente en semana 2
    assert fila_at["celdas"][2][0]["nombre"] == "Anciano 01"

    # En el editor todas las semanas de esa fila son editables
    personal = app_mod._cargar_personal_con_fotos()
    tabla = app_mod._construir_tabla_editable(prog, personal)
    fila_ed = next(f for f in tabla["filas"] if f["etiqueta"] == "Conductor Atalaya")
    assert fila_ed["celdas"][0][0]["nombre_actual"] == "Anciano 01"
    assert fila_ed["celdas"][0][0]["rol"] == "Libro"
    assert fila_ed["celdas"][1][0]["nombre_actual"] == "Anciano 05"

    # Cambiar manualmente otra semana funciona y queda en el borrador
    r_edit = cliente.post("/api/programa/guardar_borrador",
                          json={"cambios": {"2|fin_de_semana|atalaya|0": "Anciano 06"}})
    assert r_edit.get_json()["ok"]
    assert app_mod._estado["programa"]["semanas"][2]["asignaciones"]["fin_de_semana"]["atalaya"] == ["Anciano 06"]

    # Quitar el único suplente oculta la fila nuevamente
    r_off = cliente.post("/api/atalaya", json={"semana": "2026-11-09", "nombre": ""})
    assert r_off.status_code == 200 and config.leer()["atalaya_suplente"] == {}
    ctx_off = renderer._normalizar(app_mod._estado["programa"], {}, mostrar_limpieza=True)
    assert not any(f["etiqueta"] == "Conductor Atalaya" for f in ctx_off["filas"])

    # También se puede activar y luego ocultar explícitamente con accion='ocultar'
    cliente.post("/api/atalaya", json={"semana": "2026-11-09", "nombre": "Anciano 05"})
    r_hide = cliente.post("/api/atalaya", json={"accion": "ocultar"})
    assert r_hide.status_code == 200 and config.leer()["atalaya_suplente"] == {}


def test_side_view_guia_semanal(cliente, entorno):
    """El editor expone el Side View semanal servido localmente desde /guia/<lunes>."""
    html_ed = cliente.get("/editar?mes=2026-11").get_data(as_text=True)
    for marcador in ("panel-guia", "iframe-guia", "toggleSideGuia", "abrirGuiaSemana", "Ver guía"):
        assert marcador in html_ed

    assert cliente.get("/guia/fecha-mala").status_code == 400
    assert cliente.get("/guia/2026-99-99").status_code == 400

    r = cliente.get("/guia/2026-11-02")
    assert r.status_code == 200
    html_g = r.get_data(as_text=True)
    assert "TESOROS DE LA BIBLIA" in html_g
    assert "SEAMOS MEJORES MAESTROS" in html_g
    assert "NUESTRA VIDA CRISTIANA" in html_g
    assert "sec-tesoros" in html_g and "sec-maestros" in html_g and "sec-vida" in html_g
    assert "<script" not in html_g.lower()


def test_autoguardado_en_editor(cliente):
    """El editor incluye autoguardado automático con debounce, cola y sendBeacon."""
    html = cliente.get("/editar?mes=2026-11").get_data(as_text=True)
    for marcador in ("Guardado automático", "programarAutoguardado",
                     "autoguardarAhora", "cancelarAutoguardado", "sendBeacon"):
        assert marcador in html
    r = cliente.post("/api/programa/guardar_borrador",
                     json={"cambios": {"0|entre_semana|zoom|0": "Hermana 01"},
                           "banner_color": "#075985"})
    assert r.get_json()["ok"]
    assert app_mod.BORRADOR_JSON.exists()
    guardado = json.loads(app_mod.BORRADOR_JSON.read_text(encoding="utf-8"))
    assert guardado["banner_color"] == "#075985"
    assert guardado["semanas"][0]["asignaciones"]["entre_semana"]["zoom"] == ["Hermana 01"]


# ─────────────────────────────────────────────────────────────────────────────
# Estadísticas
# ─────────────────────────────────────────────────────────────────────────────

def _fila(mes, semana, reunion, rol, nombre, seccion="maestros"):
    return {"semana": semana, "fecha": semana, "mes": mes, "reunion": reunion,
            "seccion": seccion, "rol": rol, "nombre": nombre}


def _historial_conocido():
    db.guardar_historial([
        _fila("2026-09", "2026-09-07", "ES", "Discurso_H", "Anciano 01"),
        _fila("2026-10", "2026-10-05", "ES", "Discurso_H", "Anciano 01"),
        _fila("2026-10", "2026-10-05", "ES", "Presidente_ES", "Anciano 02", "entre_semana"),
        _fila("2026-10", "2026-10-05", "ES", "Trigo", "Hermana 01"),
        _fila("2026-10", "2026-10-05", "ES", "Ayudante", "Hermana 02"),
        _fila("2026-10", "2026-10-05", "ES", "Camara", "Hermano 01", "entre_semana"),
        _fila("2026-10", "2026-10-10", "FDS", "Camara", "Hermano 01", "fin_de_semana"),
        _fila("2026-10", "2026-10-10", "FDS", "Presidente_FDS", "Anciano 02", "fin_de_semana"),
        _fila("2026-10", "2026-10-05", "ES", "Trigo", "Fantasma"),
    ])


def test_estadisticas_aplica_y_conteos(entorno):
    sembrar_personal()
    _historial_conocido()
    e = db.estadisticas("2026-09", "2026-10")
    por = {p["nombre"]: p for p in e["personas"]}
    # Una hermana no tiene Discurso/Presidente/Diamantes: "no aplica", no 0
    m = por["Hermana 01"]
    for clave in ("discurso", "presidente", "diamantes", "camara"):
        assert m["aplica"][clave] is False
    assert m["aplica"]["trigo"] and m["conteo"]["trigo"] == 1 and m["partes_es"] == 1
    # Aplica pero sin partes: 0 real
    assert por["Hermana 03"]["aplica"]["trigo"] and por["Hermana 03"]["conteo"]["trigo"] == 0
    # Conteos y separación ES/FDS
    assert por["Anciano 01"]["conteo"]["discurso"] == 2
    assert por["Anciano 02"]["partes_es"] == 1 and por["Anciano 02"]["partes_fds"] == 1
    h = por["Hermano 01"]
    assert (h["log_es"], h["log_fds"], h["partes_es"], h["total"]) == (1, 1, 0, 2)
    assert h["ultima"] == "2026-10-10"
    # Nombre que ya no existe: todo aplica
    assert por["Fantasma"]["existe"] is False and all(por["Fantasma"]["aplica"].values())


def test_estadisticas_periodo_e_inactivos(entorno):
    sembrar_personal()
    _historial_conocido()
    e = db.estadisticas("2026-10", "2026-10")
    por = {p["nombre"]: p for p in e["personas"]}
    assert por["Anciano 01"]["conteo"]["discurso"] == 1
    assert e["meses_en_rango"] == ["2026-10"]
    # por defecto: últimos 3 meses con historial (aquí solo hay 2)
    assert db.estadisticas()["desde"] == "2026-09"
    # inactivo sin asignaciones no aparece; con asignaciones aparece
    db.alternar_activo("Hermana 05")
    db.alternar_activo("Hermana 01")
    nombres = {p["nombre"]: p for p in db.estadisticas("2026-10", "2026-10")["personas"]}
    assert "Hermana 05" not in nombres
    assert nombres["Hermana 01"]["activo"] is False


def test_pagina_estadisticas(cliente):
    r = cliente.get("/estadisticas")
    assert r.status_code == 200
    assert "Aún no hay historial" in r.get_data(as_text=True)
    generar_y_guardar("2026-11")
    r = cliente.get("/estadisticas")
    assert r.status_code == 200
    html = r.get_data(as_text=True)
    assert "Hermana 01" in html and "Aún no hay historial" not in html
    assert cliente.get("/estadisticas?desde=2026-11&hasta=2026-11").status_code == 200
    assert cliente.get("/estadisticas?desde=basura").status_code == 200
