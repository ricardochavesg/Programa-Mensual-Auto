"""
audit.py
Script de Auditoría de Calidad del Programa Mensual.

Lee programa_mes.json y la base de datos (programa.db) y valida que el motor de asignación
no violó ninguna regla de negocio.

Uso:
    python audit.py
"""

from __future__ import annotations

import io
import json
import sys
from collections import defaultdict

import db
from paths import external_path

# Forzar UTF-8 en stdout para que los emojis y caracteres especiales
# se muestren correctamente en Windows (solo cuando se ejecuta como script)
if __name__ == "__main__" and hasattr(sys.stdout, "buffer"):
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

PROGRAMA_JSON = external_path("programa_mes.json")

# Roles exentos de la regla de descanso
ROLES_SIN_DESCANSO: frozenset = frozenset({"Camara", "Zoom", "Acomodador"})


# ─────────────────────────────────────────────────────────────────────────────
# Carga de datos
# ─────────────────────────────────────────────────────────────────────────────

def cargar_personal() -> dict[str, dict]:
    """Devuelve {nombre: {genero, roles, activo, matrimonio_id, ausencias}} leyendo la BD."""
    return {
        p["nombre"]: {
            "genero":        p["genero"],
            "roles":         set(p["roles"]),
            "activo":        p["activo"],
            "matrimonio_id": p["matrimonio_id"],
            "ausencias":     p["ausencias"],
        }
        for p in db.listar_personas()
    }


def cargar_programa() -> dict:
    return json.loads(PROGRAMA_JSON.read_text(encoding="utf-8"))


# ─────────────────────────────────────────────────────────────────────────────
# Extractor de asignaciones por semana
# ─────────────────────────────────────────────────────────────────────────────

def extraer_semana(asignaciones: dict) -> dict:
    """
    Retorna:
      entre_semana  : list[(nombre, rol)]            — tesoros+maestros+vc+logística_ES
      fin_de_semana : list[(nombre, rol)]            — logística_FDS
      discurso_h    : list[nombre]                   — para R5a
      parejas       : list[(trigo, ayudante, nota)]  — para R5b
    """
    entre: list[tuple] = []
    fds: list[tuple] = []
    discurso_h: list[str] = []
    parejas: list[tuple] = []

    # Tesoros
    for t in asignaciones.get("tesoros", []):
        entre.append((t.get("asignado"), t.get("rol", "Tesoro")))

    # Maestros
    for m in asignaciones.get("maestros", []):
        tipo = m.get("tipo", "Individual")
        if tipo == "Presidente":
            continue
        if tipo == "Pareja":
            trigo = m.get("trigo")
            ayudante = m.get("ayudante")
            nota = m.get("nota", "")
            entre.append((trigo, "Trigo"))
            entre.append((ayudante, "Ayudante"))
            parejas.append((trigo, ayudante, nota))
        elif tipo == "Discurso_H":
            nombre = m.get("asignado")
            entre.append((nombre, "Discurso_H"))
            discurso_h.append(nombre)
        else:
            rol_m = m.get("rol") or "Trigo"
            entre.append((m.get("asignado"), rol_m))

    # Vida Cristiana
    for vc in asignaciones.get("vida_cristiana", []):
        if vc.get("tipo") == "Necesidades":
            continue
        entre.append((vc.get("asignado"), vc.get("rol", "Oveja")))
        if vc.get("lector"):
            entre.append((vc["lector"], "Lector_Libro"))

    # Logística entre semana
    for nombre in asignaciones.get("entre_semana", {}).get("camara", []):
        entre.append((nombre, "Camara"))
    for nombre in asignaciones.get("entre_semana", {}).get("zoom", []):
        entre.append((nombre, "Zoom"))
    for nombre in asignaciones.get("entre_semana", {}).get("acomodadores", []):
        entre.append((nombre, "Acomodador"))
    for nombre in asignaciones.get("entre_semana", {}).get("presidente", []):
        entre.append((nombre, "Presidente_ES"))

    # Logística fin de semana
    for nombre in asignaciones.get("fin_de_semana", {}).get("camara", []):
        fds.append((nombre, "Camara"))
    for nombre in asignaciones.get("fin_de_semana", {}).get("zoom", []):
        fds.append((nombre, "Zoom"))
    for nombre in asignaciones.get("fin_de_semana", {}).get("acomodadores", []):
        fds.append((nombre, "Acomodador"))
    for nombre in asignaciones.get("fin_de_semana", {}).get("presidente", []):
        fds.append((nombre, "Presidente_FDS"))
    for nombre in asignaciones.get("fin_de_semana", {}).get("atalaya", []):
        if nombre:
            fds.append((nombre, "Conductor_Atalaya"))

    return {
        "entre_semana": entre,
        "fin_de_semana": fds,
        "discurso_h": discurso_h,
        "parejas": parejas,
    }


# ─────────────────────────────────────────────────────────────────────────────
# Motor de auditoría
# ─────────────────────────────────────────────────────────────────────────────

class Auditoria:
    def __init__(self, programa: dict, personal: dict[str, dict]):
        self.programa = programa
        self.personal = personal
        self.errores: list[dict] = []
        self.oks: list[dict] = []

    # ─────────────────────────────────────────────────────────────────────────
    # Ejecución principal
    # ─────────────────────────────────────────────────────────────────────────

    def run(self) -> None:
        semanas = self.programa.get("semanas", [])

        # Estado para la regla de descanso (ES y FDS independientes).
        personas_es_anterior: set[str] = set()
        personas_fds_anterior: set[str] = set()

        for idx, semana in enumerate(semanas):
            rango = semana.get("rango_fechas", f"Semana {idx + 1}")
            if semana.get("asamblea"):
                self._ok(rango, "Asamblea", "Semana de asamblea omitida")
                personas_es_anterior = set()
                personas_fds_anterior = set()
                continue

            asignaciones = semana.get("asignaciones", {})
            ex = extraer_semana(asignaciones)

            es = ex["entre_semana"]    # list[(nombre, rol)]
            fd = ex["fin_de_semana"]   # list[(nombre, rol)]

            # R1 — Celdas vacías
            self._r1_vacios(rango, es + fd)

            # R2 — No-Duplicidad semanal
            self._r2_duplicados(rango, es, fd)

            # R3 — Regla de descanso entre semana
            if personas_es_anterior:
                self._r3_descanso(rango, es, personas_es_anterior, "R3-Regla Descanso")

            # R3b — Regla de descanso fin de semana (Presidente_FDS)
            if personas_fds_anterior:
                self._r3_descanso(rango, fd, personas_fds_anterior, "R3b-Regla Descanso FDS")

            # R4 — Conductor Atalaya no en fin de semana
            self._r4_conductor_atalaya(rango, fd)

            # R5a — Discurso_H solo hombres
            self._r5a_discurso_h(rango, ex["discurso_h"])

            # R5b — Parejas (género, matrimonio, no misma persona)
            self._r5b_parejas(rango, ex["parejas"])

            # R6 — Roles reales y estado activo
            self._r6_roles_y_estado(rango, es + fd)

            # Actualizar estado para siguiente iteración (Conductor_Atalaya no descansa en FDS)
            personas_es_anterior = {n for n, r in es if n and r not in ROLES_SIN_DESCANSO}
            personas_fds_anterior = {
                n for n, r in fd
                if n and r not in ROLES_SIN_DESCANSO and r != "Conductor_Atalaya"
            }

    # ─────────────────────────────────────────────────────────────────────────
    # R1 — Celdas vacías
    # ─────────────────────────────────────────────────────────────────────────

    def _r1_vacios(self, rango: str, asignaciones: list[tuple]) -> None:
        vacios = [
            (nombre, rol)
            for nombre, rol in asignaciones
            if nombre is None or str(nombre).strip() in ("", "None", "nan")
        ]
        if vacios:
            for nombre, rol in vacios:
                self._error(rango, str(nombre), "R1-Celdas Vacías",
                            f"Asignación vacía en rol='{rol}'")
        else:
            self._ok(rango, "R1-Celdas Vacías", "Todas las asignaciones tienen persona")

    # ─────────────────────────────────────────────────────────────────────────
    # R2 — No-Duplicidad semanal
    # ─────────────────────────────────────────────────────────────────────────

    def _r2_duplicados(self, rango: str, es: list[tuple], fd: list[tuple]) -> None:
        errores: list[tuple[str, str]] = []

        # Duplicados dentro del pool entre-semana
        conteo: dict[str, list[str]] = defaultdict(list)
        for nombre, rol in es:
            if nombre:
                conteo[nombre].append(rol)
        for nombre, roles in conteo.items():
            if len(roles) > 1:
                errores.append((nombre, f"aparece {len(roles)}× en entre-semana: {roles}"))

        # Duplicados dentro del pool fin-de-semana
        conteo_fd: dict[str, list[str]] = defaultdict(list)
        for nombre, rol in fd:
            if nombre:
                conteo_fd[nombre].append(rol)
        for nombre, roles in conteo_fd.items():
            if len(roles) > 1:
                errores.append((nombre, f"aparece {len(roles)}× en fin-de-semana: {roles}"))

        # Entre semana y fin de semana son reuniones independientes:
        # repetir persona entre ambas está permitido.

        if errores:
            for nombre, detalle in errores:
                self._error(rango, nombre, "R2-No-Duplicidad", detalle)
        else:
            self._ok(rango, "R2-No-Duplicidad", "Sin duplicados en la semana")

    # ─────────────────────────────────────────────────────────────────────────
    # R3 — Regla de descanso
    # ─────────────────────────────────────────────────────────────────────────

    def _r3_descanso(self, rango: str, asignaciones: list[tuple],
                     personas_anterior: set[str], regla: str = "R3-Regla Descanso") -> None:
        """
        Nadie de la semana N puede estar en la semana N+1,
        EXCEPTO si el rol actual es Camara, Zoom o Acomodador.
        """
        errores: list[tuple[str, str]] = []
        for nombre, rol in asignaciones:
            if not nombre or nombre not in personas_anterior:
                continue
            if rol in ROLES_SIN_DESCANSO or rol == "Conductor_Atalaya":
                continue   # Exento
            errores.append((nombre, rol))

        if errores:
            for nombre, rol in errores:
                self._error(rango, nombre, regla,
                            f"Asignado la semana anterior y de nuevo como '{rol}'")
        else:
            self._ok(rango, regla, "Todos descansaron correctamente")

    # ─────────────────────────────────────────────────────────────────────────
    # R4 — Conductor Atalaya no en fin de semana
    # ─────────────────────────────────────────────────────────────────────────

    def _r4_conductor_atalaya(self, rango: str, fd: list[tuple]) -> None:
        errores: list[tuple[str, str]] = []
        for nombre, rol in fd:
            if not nombre or rol == "Conductor_Atalaya":
                continue
            info = self.personal.get(nombre, {})
            if "Conductor_Atalaya" in info.get("roles", set()):
                errores.append((nombre, rol))

        if errores:
            for nombre, rol in errores:
                self._error(rango, nombre, "R4-Conductor Atalaya",
                            f"Tiene rol Conductor_Atalaya pero está en fin-de-semana como '{rol}'")
        else:
            self._ok(rango, "R4-Conductor Atalaya",
                     "Ningún Conductor_Atalaya en fin-de-semana")

    # ─────────────────────────────────────────────────────────────────────────
    # R5a — Discurso_H solo hombres
    # ─────────────────────────────────────────────────────────────────────────

    def _r5a_discurso_h(self, rango: str, nombres: list[str]) -> None:
        if not nombres:
            return
        errores: list[str] = []
        for nombre in nombres:
            if not nombre:
                continue
            info = self.personal.get(nombre)
            if info is None:
                self._error(rango, nombre, "R5a-Discurso_H Género",
                            f"'{nombre}' no se encontró en el catálogo")
                continue
            if info["genero"] != "H":
                errores.append(nombre)

        if errores:
            for nombre in errores:
                self._error(rango, nombre, "R5a-Discurso_H Género",
                            f"Género={self.personal.get(nombre,{}).get('genero','?')} "
                            f"pero asignado a Discurso_H (solo hombres)")
        else:
            self._ok(rango, "R5a-Discurso_H Género",
                     "Todos los Discurso_H son hombres")

    # ─────────────────────────────────────────────────────────────────────────
    # R5b — Parejas (género, matrimonio y no misma persona)
    # ─────────────────────────────────────────────────────────────────────────

    def _r5b_parejas(self, rango: str, parejas: list[tuple]) -> None:
        if not parejas:
            return
        errores: list[tuple[str, str]] = []
        for trigo, ayudante, nota in parejas:
            if trigo and ayudante and trigo == ayudante:
                errores.append((trigo, "Asignado como Trigo y Ayudante en la misma pareja"))
                continue
            info_t = self.personal.get(trigo) if trigo else None
            info_a = self.personal.get(ayudante) if ayudante else None
            if trigo and info_t is None:
                errores.append((trigo, f"'{trigo}' no se encontró en el catálogo"))
                continue
            if ayudante and info_a is None:
                errores.append((ayudante, f"'{ayudante}' no se encontró en el catálogo"))
                continue
            if info_t and info_a and info_t["genero"] != info_a["genero"]:
                mt, ma = info_t.get("matrimonio_id"), info_a.get("matrimonio_id")
                if mt is None or mt != ma:
                    errores.append((
                        f"{trigo} / {ayudante}",
                        f"Pareja mixta ({info_t['genero']}+{info_a['genero']}) sin ser matrimonio",
                    ))
            elif nota != "excepcion_mensual":
                if info_t and info_t["genero"] != "M":
                    errores.append((trigo, f"Género={info_t['genero']} en Trigo de Pareja (sin excepcion_mensual)"))
                if info_a and info_a["genero"] != "M":
                    errores.append((ayudante, f"Género={info_a['genero']} en Ayudante de Pareja (sin excepcion_mensual)"))

        if errores:
            for persona, detalle in errores:
                self._error(rango, persona, "R5b-Pareja Género", detalle)
        else:
            self._ok(rango, "R5b-Pareja Género",
                     "Todas las parejas cumplen las reglas de género y matrimonio")

    # ─────────────────────────────────────────────────────────────────────────
    # R6 — Roles válidos y estado activo
    # ─────────────────────────────────────────────────────────────────────────

    def _r6_roles_y_estado(self, rango: str, asignaciones: list[tuple]) -> None:
        errores: list[tuple[str, str]] = []
        for nombre, rol in asignaciones:
            if not nombre:
                continue
            info = self.personal.get(nombre)
            if info is None:
                errores.append((nombre, f"No existe en el catálogo (rol='{rol}')"))
                continue
            if not info.get("activo", True):
                errores.append((nombre, f"Está INACTIVO pero asignado a '{rol}'"))
            # Excepción anual: el suplente de Atalaya puede ser un anciano/hermano
            # activo que no tenga ese rol permanente en su catálogo.
            if rol and rol != "Conductor_Atalaya" and rol not in info.get("roles", set()):
                errores.append((nombre, f"No tiene el rol '{rol}' en su catálogo"))

        if errores:
            for nombre, detalle in errores:
                self._error(rango, nombre, "R6-Roles y Estado", detalle)
        else:
            self._ok(rango, "R6-Roles y Estado",
                     "Todas las asignaciones coinciden con roles activos del catálogo")

    # ─────────────────────────────────────────────────────────────────────────
    # Helpers de registro
    # ─────────────────────────────────────────────────────────────────────────

    def _error(self, semana: str, persona: str, regla: str, detalle: str) -> None:
        self.errores.append({
            "semana": semana, "persona": persona,
            "regla": regla, "detalle": detalle,
        })

    def _ok(self, semana: str, regla: str, detalle: str) -> None:
        self.oks.append({"semana": semana, "regla": regla, "detalle": detalle})


# ─────────────────────────────────────────────────────────────────────────────
# Reporte visual
# ─────────────────────────────────────────────────────────────────────────────

ANCHO = 72


def imprimir_reporte(auditoria: Auditoria) -> int:
    errores = auditoria.errores
    oks = auditoria.oks

    print("\n" + "═" * ANCHO)
    print("  AUDITORÍA DEL PROGRAMA MENSUAL")
    print("═" * ANCHO)

    semanas_programa = auditoria.programa.get("semanas", [])
    generado = auditoria.programa.get("generado", "—")
    print(f"  Generado : {generado}")
    print(f"  Semanas  : {len(semanas_programa)}")
    print(f"  Personal : {len(auditoria.personal)} personas")
    print("─" * ANCHO)

    if errores:
        # Agrupar errores por semana
        por_semana: dict[str, list[dict]] = defaultdict(list)
        for e in errores:
            por_semana[e["semana"]].append(e)

        print(f"\n  {'ERRORES DETECTADOS':^68}")
        for semana, lista in por_semana.items():
            print(f"\n  📅  {semana}")
            for e in lista:
                print(f"      ❌  [{e['regla']}]")
                print(f"           Persona : {e['persona']}")
                print(f"           Detalle : {e['detalle']}")
    else:
        print("\n  ✅  ¡Sin errores! El programa cumple todas las reglas de negocio.")

    # Resumen de checks OK agrupados por regla
    if oks:
        reglas_ok: dict[str, int] = defaultdict(int)
        for c in oks:
            reglas_ok[c["regla"]] += 1
        print(f"\n  {'─' * 68}")
        print("  VERIFICACIONES SUPERADAS:")
        for regla, count in sorted(reglas_ok.items()):
            print(f"  ✅  {regla:<42} {count} semana(s)")

    # Resultado final
    total_errores = len(errores)
    total_ok = len(oks)
    print(f"\n  {'═' * 68}")
    if total_errores == 0:
        estado = "✅  APROBADO"
    else:
        estado = f"❌  REPROBADO — {total_errores} error(es) encontrado(s)"
    print(f"  RESULTADO : {estado}")
    print(f"  Checks OK : {total_ok}   |   Errores : {total_errores}")
    print("═" * ANCHO + "\n")

    return total_errores


# ─────────────────────────────────────────────────────────────────────────────
# Entrada principal
# ─────────────────────────────────────────────────────────────────────────────

def main() -> None:
    print("[1/2] Cargando datos...")

    if not PROGRAMA_JSON.exists():
        print(f"❌  No se encontró '{PROGRAMA_JSON}'. Genera el programa primero (python main.py).")
        sys.exit(1)
    if not db.DB_FILE.exists():
        print(f"❌  No se encontró '{db.DB_FILE}'.")
        sys.exit(1)

    programa = cargar_programa()
    personal = cargar_personal()
    n_semanas = len(programa.get("semanas", []))
    print(f"      {n_semanas} semana(s) cargada(s) | {len(personal)} persona(s) en personal.")

    print("[2/2] Ejecutando auditoría...")
    auditoria = Auditoria(programa, personal)
    auditoria.run()

    total_errores = imprimir_reporte(auditoria)
    sys.exit(1 if total_errores > 0 else 0)


if __name__ == "__main__":
    main()
