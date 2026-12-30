"""
assignator.py
Motor de asignación mensual para el programa de reuniones.

Consume:
  - guia.obtener_semanas_mes()  →  semanas del mes (descarga automática)
  - db (SQLite)                 →  personal + historial de meses anteriores

Devuelve un dict JSON-serializable con el programa completo del mes
y lo persiste en programa_mes.json.

Reglas principales
──────────────────
· Entre semana (ES) y fin de semana (FDS) son pools SEPARADOS, con su propio
  contador de carga. La carga del fin de semana (logística, liviana) no quita
  turnos entre semana, y en FDS se permite repetir a quien ya tiene parte ES.
· Reparto equitativo: primero quien tiene menos asignaciones en el mes; en
  empate, quien no tuvo ese mismo rol el mes anterior, luego quien tuvo menos
  asignaciones el mes anterior y por último quien lleva más tiempo sin
  participar (todo leído del historial en la base de datos).
· Dentro de una semana se asignan primero los roles con MENOS candidatos
  (ej. Presidente) para que no se queden sin gente y aparezcan huecos o
  repeticiones.
· Llenado garantizado (must-fill): si no hay nadie libre se relajan las reglas
  en orden; las ausencias y el estado Inactivo nunca se relajan.
· Semana de asamblea (config "semanas_asamblea"): no se asigna a nadie y no
  cuenta para el historial; la limpieza de esa semana pierde su turno.
· Semana de visita (config "semanas_visita"): la reunión de entre semana es el
  martes (`dia_visita`); las ausencias se comprueban con esa fecha.
"""

from __future__ import annotations

import json
import random
import re
import warnings
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Callable, Optional

import config
import db
import guia
import limpieza
import parser as weekly_parser
from paths import external_path

# ─────────────────────────────────────────────────────────────────────────────
# Constantes
# ─────────────────────────────────────────────────────────────────────────────

OUTPUT_JSON = external_path("programa_mes.json")

ES, FDS = db.ES, db.FDS

# Roles exentos de la regla de descanso semanal (logística de alta rotación)
ROLES_SIN_DESCANSO: frozenset = frozenset({"Camara", "Zoom", "Acomodador"})

# Roles que se asignan en cada reunión
ROLES_POR_REUNION: dict[str, frozenset] = {
    ES:  frozenset({"Presidente_ES", "Diamante_1", "Diamante_2", "Diamante_3", "Trigo",
                    "Ayudante", "Discurso_H", "Oveja", "Libro", "Lector_Libro",
                    "Camara", "Zoom", "Acomodador"}),
    FDS: frozenset({"Presidente_FDS", "Camara", "Zoom", "Acomodador"}),
}

# (clave, rol ES, rol FDS, cantidad)
LOGISTICA = [
    ("presidente",   "Presidente_ES", "Presidente_FDS", 1),
    ("camara",       "Camara",        "Camara",         2),
    ("zoom",         "Zoom",          "Zoom",           1),
    ("acomodadores", "Acomodador",    "Acomodador",     2),
]


# ─────────────────────────────────────────────────────────────────────────────
# Ausencias (parseo flexible)
# ─────────────────────────────────────────────────────────────────────────────

_PATRON_RANGO_AUS = re.compile(
    r"^(\d{1,2}[/-]\d{1,2}(?:[/-]\d{2,4})?|\d{4}-\d{1,2}-\d{1,2})"
    r"\s*(?:-|–|\ba\b)\s*"
    r"(\d{1,2}[/-]\d{1,2}(?:[/-]\d{2,4})?|\d{4}-\d{1,2}-\d{1,2})$",
    re.IGNORECASE,
)


def _parsear_fecha_token(texto: str, anio_ref: int) -> Optional[date]:
    """Parsea DD/MM, D/M, DD-MM, DD/MM/YY, DD/MM/YYYY o YYYY-MM-DD."""
    t = texto.strip()
    if not t:
        return None
    m = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", t)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    m = re.fullmatch(r"(\d{1,2})[/-](\d{1,2})(?:[/-](\d{2,4}))?", t)
    if m:
        dia, mes = int(m.group(1)), int(m.group(2))
        anio_raw = m.group(3)
        if anio_raw is None:
            anio = anio_ref
        elif len(anio_raw) == 2:
            anio = 2000 + int(anio_raw)
        else:
            anio = int(anio_raw)
        try:
            return date(anio, mes, dia)
        except ValueError:
            return None
    return None


def _coincide_ausencia_con_fechas(ausencias: set[str], fechas: list[date]) -> bool:
    """True si alguna entrada de ausencia cubre alguna de las fechas objetivo."""
    if not ausencias or not fechas:
        return False
    for entry in ausencias:
        token = entry.strip()
        if not token:
            continue
        m_rango = _PATRON_RANGO_AUS.fullmatch(token)
        if m_rango:
            t1, t2 = m_rango.group(1), m_rango.group(2)
            for f in fechas:
                d1 = _parsear_fecha_token(t1, f.year)
                d2 = _parsear_fecha_token(t2, f.year)
                if d1 and d2:
                    if d2 < d1:
                        # Cruce de año (ej. 28/12-03/01)
                        try:
                            d2_sig = date(d2.year + 1, d2.month, d2.day)
                        except ValueError:
                            d2_sig = d2
                        try:
                            d1_ant = date(d1.year - 1, d1.month, d1.day)
                        except ValueError:
                            d1_ant = d1
                        if d1 <= f <= d2_sig or d1_ant <= f <= d2:
                            return True
                    elif d1 <= f <= d2:
                        return True
            continue
        for f in fechas:
            d = _parsear_fecha_token(token, f.year)
            if d == f:
                return True
    return False


# ─────────────────────────────────────────────────────────────────────────────
# Modelo de datos
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class Persona:
    nombre:        str
    genero:        str            # "H" | "M"
    roles:         set            # set[str]
    matrimonio_id: Optional[int]
    foto_path:     str
    ausencias:     set            # set[str] de fechas/rangos bloqueados
    activo:        bool           # False → excluido de toda asignación (bloqueador absoluto)
    # Carga por reunión durante el mes que se genera
    mes:           Counter = field(default_factory=Counter)   # {ES: n, FDS: n} (total)
    mes_partes:    Counter = field(default_factory=Counter)   # {ES: n, FDS: n} (sin logística)
    mes_log:       Counter = field(default_factory=Counter)   # {ES: n, FDS: n} (solo logística)
    # Historial del mes anterior (leído de la base de datos)
    prev:          Counter = field(default_factory=Counter)   # {ES: n, FDS: n}
    prev_roles:    set     = field(default_factory=set)       # {(reunion, rol)}
    ultima:        dict    = field(default_factory=dict)      # {reunion: date}


def _titular_atalaya(personal: list[Persona]) -> str:
    """Devuelve el nombre de la primera persona activa con rol Conductor_Atalaya."""
    return next(
        (p.nombre for p in personal if p.activo and "Conductor_Atalaya" in p.roles),
        "",
    )


def _cargar_personal() -> list[Persona]:
    personas = db.listar_personas()
    if not personas:
        raise RuntimeError("No hay personal registrado. Agrega personas en el Catálogo.")
    return [
        Persona(
            nombre        = p["nombre"],
            genero        = p["genero"],
            roles         = set(p["roles"]),
            matrimonio_id = p["matrimonio_id"],
            foto_path     = p["foto_path"],
            ausencias     = {f.strip() for f in p["ausencias"].split(",") if f.strip()},
            activo        = p["activo"],
        )
        for p in personas
    ]


# ─────────────────────────────────────────────────────────────────────────────
# Motor de asignación
# ─────────────────────────────────────────────────────────────────────────────

class Assignator:
    """
    Procesa una lista de semanas y asigna personal a cada parte.
    `historial_previo` son filas de db.historial() anteriores al mes generado.
    """

    def __init__(
        self,
        personal: list[Persona],
        semanas: list[dict],
        historial_previo: Optional[list[dict]] = None,
        mes_anterior: Optional[str] = None,
    ):
        self.personal = personal
        self._por_nombre = {p.nombre: p for p in personal}
        self.semanas  = sorted(semanas, key=lambda s: s["fecha_reunion"] or date.max)

        # ── Estado de semana (reiniciado cada semana) ──
        # _usados: cualquier asignación (no repetir persona en la misma reunión).
        # _usos_semana: conteo de asignaciones en la reunión en curso (fallback Nivel 4).
        # _con_parte: solo partes que cuentan para el descanso (no logística).
        # _anterior: _con_parte de la semana pasada (regla de descanso).
        self._usados: dict[str, set[str]]          = {ES: set(), FDS: set()}
        self._usos_semana: dict[str, Counter[str]] = {ES: Counter(), FDS: Counter()}
        self._con_parte: dict[str, set[str]]       = {ES: set(), FDS: set()}
        self._anterior: dict[str, set[str]]        = {ES: set(), FDS: set()}
        self._fecha: dict[str, Optional[date]]     = {ES: None, FDS: None}
        self._semana_actual: Optional[dict]        = None
        self._semana_siguiente: Optional[dict]     = None
        self._avisos_locales: list[str]            = []
        self._penalidades_semana: dict[str, int]   = {"nivel4": 0, "nivel3": 0, "pareja_rep": 0}

        # ── Estado de mes ──
        self._excepcion_hombre_pendiente = True
        self._historial_parejas: dict[str, set[str]] = defaultdict(set)
        self._parejas_restantes_mes = sum(
            1 for s in self.semanas if not s.get("asamblea")
            for p in s["partes"].get("maestros", []) if p.get("tipo") == "Pareja"
        )

        # Tamaño del pool de cada rol (personas activas que pueden hacerlo).
        # Sirve para reservar a quienes cubren roles escasos (ej. Presidente).
        self._tam_pool: Counter = Counter()
        for persona in personal:
            if not persona.activo:
                continue
            for r in persona.roles & ROLES_POR_REUNION[ES]:
                self._tam_pool[(ES, r)] += 1
            if "Conductor_Atalaya" not in persona.roles:
                for r in persona.roles & ROLES_POR_REUNION[FDS]:
                    self._tam_pool[(FDS, r)] += 1

        self._aplicar_historial(historial_previo or [], mes_anterior)

    # =========================================================================
    # Historial
    # =========================================================================

    def _aplicar_historial(self, filas: list[dict], mes_anterior: Optional[str]) -> None:
        """
        · Mes anterior → contadores `prev` / `prev_roles` (evitar repetir).
        · Última semana registrada justo antes del mes → regla de descanso.
        · Fecha de última participación → desempate por antigüedad.
        """
        primera = self.semanas[0]["fecha_inicio"] if self.semanas else None
        semana_previa = (
            (db.lunes_de(primera) - timedelta(days=7)).isoformat()
            if primera else None
        )
        if mes_anterior is None and primera:
            mes_anterior = db.mes_anterior(db.mes_de(weekly_parser.calcular_dia_reunion(primera)))

        for f in filas:
            p = self._por_nombre.get(f["nombre"])
            if p is None:
                continue
            reunion, fecha = f["reunion"], date.fromisoformat(f["fecha"])
            if f["mes"] == mes_anterior:
                p.prev[reunion] += 1
                p.prev_roles.add((reunion, f["rol"]))
            if f["semana"] == semana_previa and f["rol"] not in ROLES_SIN_DESCANSO:
                self._anterior[reunion].add(p.nombre)
            if fecha > p.ultima.get(reunion, date.min):
                p.ultima[reunion] = fecha

    # =========================================================================
    # Entrada principal
    # =========================================================================

    def asignar_mes(self) -> dict:
        """Procesa todas las semanas y devuelve el programa mensual completo."""
        semanas_resultado = []

        for idx, semana in enumerate(self.semanas):
            sig = self.semanas[idx + 1] if idx + 1 < len(self.semanas) else None
            self._semana_siguiente = None if (sig and sig.get("asamblea")) else sig
            asignaciones = self._asignar_semana(semana)
            semanas_resultado.append({
                "rango_fechas":  semana["rango_fechas"],
                "fecha_inicio":  (semana["fecha_inicio"].isoformat()
                                  if semana.get("fecha_inicio") else None),
                "fecha_reunion": (semana["fecha_reunion"].isoformat()
                                  if semana["fecha_reunion"] else None),
                "fecha_exacta":  semana.get("fecha_exacta", ""),
                "asamblea":      bool(semana.get("asamblea")),
                "visita":        bool(semana.get("visita")),
                "asignaciones":  asignaciones,
            })
            # Las partes de esta semana pasan a ser "la semana anterior" (descanso).
            # La logística (Cámara, Zoom, Acomodador) es liviana: no cuenta.
            self._anterior     = self._con_parte
            self._usados       = {ES: set(), FDS: set()}
            self._usos_semana  = {ES: Counter(), FDS: Counter()}
            self._con_parte    = {ES: set(), FDS: set()}

        resumen = self._generar_resumen_carga()
        self._imprimir_resumen_carga(resumen)

        return {
            "generado": datetime.now().isoformat(timespec="seconds"),
            "semanas":  semanas_resultado,
            "resumen_carga": resumen,
        }

    # =========================================================================
    # Snapshot / rollback para reintento local por semana
    # =========================================================================

    def _tomar_snapshot(self) -> dict:
        return {
            "personas": {
                p.nombre: (dict(p.mes), dict(p.mes_partes), dict(p.mes_log), dict(p.ultima))
                for p in self.personal
            },
            "excepcion": self._excepcion_hombre_pendiente,
            "parejas_restantes": self._parejas_restantes_mes,
            "historial_parejas": {k: set(v) for k, v in self._historial_parejas.items()},
        }

    def _restaurar_snapshot(self, snap: dict) -> None:
        for p in self.personal:
            mes, mes_partes, mes_log, ultima = snap["personas"][p.nombre]
            p.mes = Counter(mes)
            p.mes_partes = Counter(mes_partes)
            p.mes_log = Counter(mes_log)
            p.ultima = dict(ultima)
        self._excepcion_hombre_pendiente = snap["excepcion"]
        self._parejas_restantes_mes = snap["parejas_restantes"]
        self._historial_parejas = defaultdict(
            set, {k: set(v) for k, v in snap["historial_parejas"].items()}
        )
        self._usados = {ES: set(), FDS: set()}
        self._usos_semana = {ES: Counter(), FDS: Counter()}
        self._con_parte = {ES: set(), FDS: set()}
        self._avisos_locales = []
        self._penalidades_semana = {"nivel4": 0, "nivel3": 0, "pareja_rep": 0}

    def _avisar(self, mensaje: str) -> None:
        self._avisos_locales.append(mensaje)

    # =========================================================================
    # Despacho por semana
    # =========================================================================

    def _asignar_semana(self, semana: dict) -> dict:
        self._semana_actual = semana
        fecha_es = semana.get("fecha_reunion")
        inicio   = semana.get("fecha_inicio")
        self._fecha = {
            ES:  fecha_es,
            FDS: weekly_parser.calcular_dia_fds(db.lunes_de(inicio)) if inicio else fecha_es,
        }

        if semana.get("asamblea"):
            return self._construir_resultado_vacio(semana, inicio)

        snap_base = self._tomar_snapshot()
        mejor: Optional[tuple] = None   # (score, resultado, snap_final, usados, usos, con_parte, avisos)

        max_intentos = 7
        for _ in range(max_intentos):
            self._restaurar_snapshot(snap_base)
            resultado = self._asignar_semana_intento(semana, inicio)
            score = (
                self._penalidades_semana["nivel4"],
                self._penalidades_semana["nivel3"],
                self._penalidades_semana["pareja_rep"],
            )
            if mejor is None or score < mejor[0]:
                mejor = (
                    score,
                    resultado,
                    self._tomar_snapshot(),
                    {r: set(v) for r, v in self._usados.items()},
                    {r: Counter(v) for r, v in self._usos_semana.items()},
                    {r: set(v) for r, v in self._con_parte.items()},
                    list(self._avisos_locales),
                )
            if score == (0, 0, 0):
                break

        assert mejor is not None
        _, resultado, snap_final, usados, usos, con_parte, avisos = mejor
        self._restaurar_snapshot(snap_final)
        self._usados = usados
        self._usos_semana = usos
        self._con_parte = con_parte
        for msg in avisos:
            warnings.warn(msg, stacklevel=2)
        return resultado

    def _construir_resultado_vacio(self, semana: dict, inicio: Optional[date]) -> dict:
        partes = semana["partes"]
        resultado: dict = {
            "tesoros": [
                {"rol": p.get("rol", ""), "titulo": p.get("titulo", ""), "asignado": None}
                for p in partes.get("tesoros", [])
            ],
            "maestros": [],
            "vida_cristiana": [
                (
                    {"rol": "Necesidades", "titulo": p.get("titulo", ""),
                     "tipo": "Necesidades", "duracion": p.get("duracion", "")}
                    if p.get("tipo") == "Necesidades"
                    else {"rol": p.get("rol", "Oveja"), "titulo": p.get("titulo", ""),
                          "tipo": p.get("tipo", p.get("rol", "Oveja")), "asignado": None}
                )
                for p in partes.get("vida_cristiana", [])
            ],
            "entre_semana":  {k: [None] * n for k, _, _, n in LOGISTICA},
            "fin_de_semana": {k: [None] * n for k, _, _, n in LOGISTICA},
            "limpieza":      limpieza.calcular(db.lunes_de(inicio) if inicio else None),
        }
        conductor_atalaya = str(
            semana.get("atalaya_conductor") or semana.get("atalaya_suplente") or ""
        ).strip()
        if conductor_atalaya and not semana.get("asamblea"):
            resultado["fin_de_semana"]["atalaya"] = [conductor_atalaya]
        for parte in partes.get("maestros", []):
            tipo = parte.get("tipo", "Individual")
            titulo = parte.get("titulo", "")
            if tipo == "Pareja":
                resultado["maestros"].append({"titulo": titulo, "tipo": tipo,
                                              "trigo": None, "ayudante": None})
            elif tipo == "Presidente":
                resultado["maestros"].append({"titulo": titulo, "tipo": "Presidente",
                                              "rol": "Presidente",
                                              "duracion": parte.get("duracion", "")})
            else:
                rol = parte.get("rol") or ("Discurso_H" if tipo == "Discurso_H" else "Trigo")
                resultado["maestros"].append({"titulo": titulo, "tipo": tipo,
                                              "rol": rol, "asignado": None})
        return resultado

    def _contar_disponibles_tarea(self, tarea: dict) -> int:
        rol = tarea["rol"]
        reunion = tarea["reunion"]
        exento = rol in ROLES_SIN_DESCANSO
        usados = self._usados[reunion]
        anterior = self._anterior[reunion]
        if tarea.get("es_pareja"):
            pool_m = [
                p for p in self.personal
                if p.activo
                and p.genero == "M"
                and not self._esta_ausente(p, reunion)
                and p.nombre not in usados
                and p.nombre not in anterior
                and ("Trigo" in p.roles or "Ayudante" in p.roles)
            ]
            trigos_m = sum(1 for p in pool_m if "Trigo" in p.roles)
            ayus_m = sum(1 for p in pool_m if "Ayudante" in p.roles)
            return min(trigos_m, ayus_m, len(pool_m) // 2)
        pool = self._pool(rol, reunion, tarea.get("solo_genero"))
        return sum(
            1 for p in pool
            if p.nombre not in usados and (exento or p.nombre not in anterior)
        )

    def _ejecutar_mrv(self, tareas: list[dict]) -> None:
        pendientes = list(tareas)
        while pendientes:
            demanda = Counter((t["reunion"], t["rol"]) for t in pendientes)

            def clave(t: dict) -> tuple:
                disp = self._contar_disponibles_tarea(t)
                rem = max(1, demanda[(t["reunion"], t["rol"])])
                return (disp / rem, disp, t.get("orden", 0))

            idx = min(range(len(pendientes)), key=lambda i: clave(pendientes[i]))
            tarea = pendientes.pop(idx)
            tarea["run"]()

    def _asignar_semana_intento(self, semana: dict, inicio: Optional[date]) -> dict:
        partes = semana["partes"]
        resultado = self._construir_resultado_vacio(semana, inicio)

        tareas_partes_es: list[dict] = []
        tareas_log_es: list[dict] = []
        tareas_partes_fds: list[dict] = []
        tareas_log_fds: list[dict] = []
        orden = 0

        def _next_orden() -> int:
            nonlocal orden
            val = orden
            orden += 1
            return val

        def _simple(destino: dict, rol: str, reunion: str, clave_destino: str = "asignado",
                    excluir_fn: Optional[Callable[[], set[str]]] = None, **kw):
            def run():
                excluir = excluir_fn() if excluir_fn else frozenset()
                p = self._elegir(rol, reunion, excluir_en_parte=excluir, **kw)
                destino[clave_destino] = p.nombre if p else None
            return run

        for parte in resultado["tesoros"]:
            tareas_partes_es.append({
                "rol": parte["rol"], "reunion": ES, "orden": _next_orden(),
                "run": _simple(parte, parte["rol"], ES),
            })

        # Detectar si esta semana conviene intentar la excepción mensual de pareja
        parejas_indices = [
            i for i, p in enumerate(partes.get("maestros", [])) if p.get("tipo") == "Pareja"
        ]
        idx_excepcion: Optional[int] = None
        if parejas_indices and self._excepcion_hombre_pendiente:
            ultima_sem_con_parejas = self._parejas_restantes_mes <= len(parejas_indices)
            prob_semana = 1.0 - (0.75 ** len(parejas_indices))
            if ultima_sem_con_parejas or random.random() < prob_semana:
                idx_excepcion = random.choice(parejas_indices)

        tarea_excepcion: Optional[dict] = None
        for i, parte in enumerate(partes.get("maestros", [])):
            tipo, titulo = parte.get("tipo", "Individual"), parte.get("titulo", "")
            if tipo == "Presidente":
                continue
            if tipo == "Pareja":
                intentar_exc = (i == idx_excepcion)

                def run(i=i, titulo=titulo, intentar_exc=intentar_exc):
                    resultado["maestros"][i] = self._asignar_pareja_trigo(
                        titulo, intentar_excepcion=intentar_exc
                    )

                t = {"rol": "Trigo", "reunion": ES, "es_pareja": True,
                     "orden": _next_orden(), "run": run}
                if intentar_exc:
                    tarea_excepcion = t
                else:
                    tareas_partes_es.append(t)
            else:
                destino = resultado["maestros"][i]
                rol_m = destino["rol"]
                solo_g = "H" if tipo == "Discurso_H" else None
                tareas_partes_es.append({
                    "rol": rol_m, "reunion": ES, "solo_genero": solo_g,
                    "orden": _next_orden(),
                    "run": _simple(destino, rol_m, ES, solo_genero=solo_g),
                })

        tiene_pool_lector = self._tam_pool[(ES, "Lector_Libro")] > 0
        for parte_in, parte in zip(partes.get("vida_cristiana", []), resultado["vida_cristiana"]):
            if parte.get("tipo") == "Necesidades":
                continue
            rol_vc = parte["rol"]
            tareas_partes_es.append({
                "rol": rol_vc, "reunion": ES, "orden": _next_orden(),
                "run": _simple(
                    parte, rol_vc, ES,
                    excluir_fn=lambda p=parte: {p["lector"]} if p.get("lector") else set(),
                ),
            })
            if parte.get("tipo") == "Libro" and parte_in.get("con_lector") and tiene_pool_lector:
                parte["lector"] = None
                tareas_partes_es.append({
                    "rol": "Lector_Libro", "reunion": ES, "orden": _next_orden(),
                    "run": _simple(
                        parte, "Lector_Libro", ES, clave_destino="lector",
                        excluir_fn=lambda p=parte: {p["asignado"]} if p.get("asignado") else set(),
                    ),
                })

        for clave, rol_es, rol_fds, n in LOGISTICA:
            for reunion, rol, sec in ((ES, rol_es, "entre_semana"), (FDS, rol_fds, "fin_de_semana")):
                for idx in range(n):
                    def run(sec=sec, clave=clave, idx=idx, rol=rol, reunion=reunion):
                        excluir = {x for x in resultado[sec][clave] if x}
                        p = self._elegir(rol, reunion, excluir_en_parte=excluir)
                        resultado[sec][clave][idx] = p.nombre if p else None

                    tarea = {"rol": rol, "reunion": reunion, "orden": _next_orden(), "run": run}
                    if rol in ROLES_SIN_DESCANSO:
                        (tareas_log_es if reunion == ES else tareas_log_fds).append(tarea)
                    else:
                        (tareas_partes_es if reunion == ES else tareas_partes_fds).append(tarea)

        # Fase 1 ES: roles más escasos primero; si hay excepción mensual de pareja,
        # se ejecuta justo después de roles de ancianos (antes de Lector/Diamante_3/Discurso_H)
        if tarea_excepcion is not None:
            escasos_primero = [
                t for t in tareas_partes_es
                if t["rol"] in ("Presidente_ES", "Oveja", "Libro", "Diamante_1", "Diamante_2")
            ]
            resto = [t for t in tareas_partes_es if t not in escasos_primero]
            self._ejecutar_mrv(escasos_primero)
            tarea_excepcion["run"]()
            self._ejecutar_mrv(resto)
        else:
            self._ejecutar_mrv(tareas_partes_es)

        # Fase 2 ES: logística
        self._ejecutar_mrv(tareas_log_es)

        # Excepción anual: suplente del Conductor de La Atalaya en FDS
        # (el titular sigue fuera de FDS; el suplente también queda excluido)
        suplente_atalaya = str(semana.get("atalaya_suplente") or "").strip()
        if suplente_atalaya:
            self._usados[FDS].add(suplente_atalaya)
            self._usos_semana[FDS][suplente_atalaya] += 1
            p_sup = self._por_nombre.get(suplente_atalaya)
            if p_sup is not None:
                p_sup.mes[FDS] += 1
                p_sup.mes_partes[FDS] += 1

        # Fase 1 y 2 FDS (pool independiente)
        self._ejecutar_mrv(tareas_partes_fds)
        self._ejecutar_mrv(tareas_log_fds)

        return resultado

    # =========================================================================
    # MOTOR DE TRIGOS
    # =========================================================================

    def _registrar_pareja(self, a: Persona, b: Persona) -> None:
        """Registra la pareja de forma simétrica para no repetirla en ningún orden."""
        self._historial_parejas[a.nombre].add(b.nombre)
        self._historial_parejas[b.nombre].add(a.nombre)

    def _intentar_par_mujeres(self, nivel: int) -> Optional[tuple[Persona, Persona]]:
        """
        Busca una pareja de mujeres (M + M) según el nivel:
          Nivel 1: ambas libres, descansadas y sin haber salido juntas este mes.
          Nivel 2: ambas libres y descansadas.
          Nivel 3: ambas libres en la reunión (ignora descanso).
        """
        usados = self._usados[ES]
        anterior = self._anterior[ES]
        candidatas = [
            p for p in self.personal
            if p.activo
            and p.genero == "M"
            and not self._esta_ausente(p, ES)
            and p.nombre not in usados
            and (nivel == 3 or p.nombre not in anterior)
        ]
        trigos = sorted(
            (p for p in candidatas if "Trigo" in p.roles),
            key=lambda p: self._puntaje(p, "Trigo", ES),
        )
        mejor: Optional[tuple[tuple, Persona, Persona]] = None
        for trigo in trigos:
            ayus = [
                p for p in candidatas
                if "Ayudante" in p.roles
                and p.nombre != trigo.nombre
                and (nivel != 1 or p.nombre not in self._historial_parejas[trigo.nombre])
            ]
            if not ayus:
                continue
            ayu = min(
                ayus,
                key=lambda p: (
                    p.nombre in self._historial_parejas[trigo.nombre],
                    self._puntaje(p, "Ayudante", ES),
                ),
            )
            rep = ayu.nombre in self._historial_parejas[trigo.nombre]
            desc_viol = int(trigo.nombre in anterior) + int(ayu.nombre in anterior)
            score = (
                rep,
                desc_viol,
                self._puntaje(trigo, "Trigo", ES),
                self._puntaje(ayu, "Ayudante", ES),
            )
            if mejor is None or score < mejor[0]:
                mejor = (score, trigo, ayu)
        return (mejor[1], mejor[2]) if mejor else None

    def _asignar_pareja_trigo(self, titulo: str, intentar_excepcion: bool = False) -> dict:
        """
        Asigna Trigo + Ayudante con las siguientes reglas (en orden):

        1. Excepción mensual (cuando corresponde): matrimonio o pareja de hombres.
        2. Asignación normal: pareja coherente de mujeres (M + M) evitando repetir
           compañera en el mes (en ambos sentidos).
        3. Respaldo si no hay 2 mujeres libres: matrimonio o pareja de hombres.
        4. Último recurso (Nivel 4 must-fill): evita misma persona y mezcla de género.
        """
        base = {"titulo": titulo, "tipo": "Pareja", "trigo": None, "ayudante": None}
        self._parejas_restantes_mes = max(0, self._parejas_restantes_mes - 1)

        # ── Regla 1: excepción mensual ──
        if intentar_excepcion and self._excepcion_hombre_pendiente:
            excepcion = self._intentar_excepcion_hombre()
            if excepcion:
                self._excepcion_hombre_pendiente = False
                return {**base, **excepcion, "nota": "excepcion_mensual"}

        # ── Regla 2: pareja de mujeres (niveles 1 → 2 → 3) ──
        for nivel in (1, 2, 3):
            par = self._intentar_par_mujeres(nivel)
            if par:
                trigo, ayudante = par
                if ayudante.nombre in self._historial_parejas[trigo.nombre]:
                    self._penalidades_semana["pareja_rep"] += 1
                if nivel == 3:
                    for p_sel, rol_sel in ((trigo, "Trigo"), (ayudante, "Ayudante")):
                        if p_sel.nombre in self._anterior[ES]:
                            self._penalidades_semana["nivel3"] += 1
                            self._avisar(
                                f"[entre semana {self._fecha[ES]}] Rol='{rol_sel}': "
                                f"no hay suficientes personas descansadas; '{p_sel.nombre}' "
                                f"repite semana seguida."
                            )
                self._confirmar(trigo, "Trigo", ES)
                self._confirmar(ayudante, "Ayudante", ES)
                self._registrar_pareja(trigo, ayudante)
                return {**base, "trigo": trigo.nombre, "ayudante": ayudante.nombre}

        # ── Regla 3: no hay 2 mujeres libres → intentar matrimonio o pareja de hombres ──
        excepcion = self._intentar_excepcion_hombre(permitir_sin_descanso=True)
        if excepcion:
            era_pendiente = self._excepcion_hombre_pendiente
            if era_pendiente:
                self._excepcion_hombre_pendiente = False
            else:
                self._avisar(
                    f"[entre semana {self._fecha[ES]}] Pareja '{titulo}': no había 2 hermanas "
                    f"disponibles; se asignó '{excepcion['trigo']}' y '{excepcion['ayudante']}'."
                )
            return {**base, **excepcion, "nota": "excepcion_mensual"}

        # ── Regla 4: must-fill extremo ──
        trigo = self._elegir("Trigo", ES)
        if not trigo:
            return base
        ayudante = self._elegir(
            "Ayudante", ES,
            preferir_genero=trigo.genero,
            evitar=self._historial_parejas[trigo.nombre],
            excluir_en_parte={trigo.nombre},
        )
        if ayudante:
            self._registrar_pareja(trigo, ayudante)
        return {
            **base,
            "trigo":    trigo.nombre,
            "ayudante": ayudante.nombre if ayudante else None,
        }

    def _intentar_excepcion_hombre(self, permitir_sin_descanso: bool = False) -> Optional[dict]:
        """
        Intenta construir la pareja especial:
          1ª opción: matrimonio disponible (H con Trigo + su esposa M con Ayudante)
          2ª opción: pareja de dos hombres (H Trigo + H Ayudante)

        Devuelve dict parcial {"trigo": ..., "ayudante": ...} o None.
        """
        def libre(p: Persona) -> bool:
            desc_ok = permitir_sin_descanso or (p.nombre not in self._anterior[ES])
            return (p.activo and not self._esta_ausente(p, ES)
                    and p.nombre not in self._usados[ES]
                    and desc_ok)

        disponibles = [p for p in self.personal if libre(p)]

        # ─ Buscar matrimonio ─
        por_id: dict[int, list[Persona]] = defaultdict(list)
        for p in disponibles:
            if p.matrimonio_id is not None:
                por_id[p.matrimonio_id].append(p)

        matrimonios: list[tuple[Persona, Persona]] = []
        for miembros in por_id.values():
            hombre = next((p for p in miembros if p.genero == "H" and "Trigo" in p.roles), None)
            mujer  = next((p for p in miembros if p.genero == "M" and "Ayudante" in p.roles), None)
            if hombre and mujer:
                matrimonios.append((hombre, mujer))

        hombre = mujer = None
        # Preferir matrimonio solo si la esposa no supera en carga (evita spread > 1)
        matrimonios_libres_carga = [
            (h, m) for h, m in matrimonios
            if m.mes_partes[ES] == 0 or not self._excepcion_hombre_pendiente
        ]
        if matrimonios_libres_carga:
            hombre, mujer = min(
                matrimonios_libres_carga,
                key=lambda t: (
                    int(t[0].nombre in self._anterior[ES]) + int(t[1].nombre in self._anterior[ES]),
                    t[1].nombre in self._historial_parejas[t[0].nombre],
                    self._puntaje(t[0], "Trigo", ES),
                    self._puntaje(t[1], "Ayudante", ES),
                ),
            )
        else:
            # ─ Buscar pareja de hombres ─
            hombres_trigo = sorted(
                (p for p in disponibles if p.genero == "H" and "Trigo" in p.roles),
                key=lambda p: (p.nombre in self._anterior[ES], self._puntaje(p, "Trigo", ES)),
            )
            for trigo_h in hombres_trigo:
                ayudantes_h = [p for p in disponibles
                               if p.genero == "H" and "Ayudante" in p.roles
                               and p.nombre != trigo_h.nombre]
                if ayudantes_h:
                    hombre = trigo_h
                    mujer = min(
                        ayudantes_h,
                        key=lambda p: (
                            p.nombre in self._anterior[ES],
                            p.nombre in self._historial_parejas[trigo_h.nombre],
                            self._puntaje(p, "Ayudante", ES),
                        ),
                    )
                    break
            if hombre is None and matrimonios:
                # Si no hubo pareja de hombres, aceptar cualquier matrimonio disponible
                hombre, mujer = min(
                    matrimonios,
                    key=lambda t: (
                        int(t[0].nombre in self._anterior[ES]) + int(t[1].nombre in self._anterior[ES]),
                        t[1].nombre in self._historial_parejas[t[0].nombre],
                        self._puntaje(t[1], "Ayudante", ES),
                        self._puntaje(t[0], "Trigo", ES),
                    ),
                )
            if hombre is None:
                return None  # no fue posible la excepción

        if mujer.nombre in self._historial_parejas[hombre.nombre]:
            self._penalidades_semana["pareja_rep"] += 1
        for p_sel, rol_sel in ((hombre, "Trigo"), (mujer, "Ayudante")):
            if p_sel.nombre in self._anterior[ES]:
                self._penalidades_semana["nivel3"] += 1
                self._avisar(
                    f"[entre semana {self._fecha[ES]}] Rol='{rol_sel}': "
                    f"no hay suficientes personas descansadas; '{p_sel.nombre}' repite semana seguida."
                )

        self._confirmar(hombre, "Trigo", ES)
        self._confirmar(mujer, "Ayudante", ES)
        self._registrar_pareja(hombre, mujer)
        return {"trigo": hombre.nombre, "ayudante": mujer.nombre}

    # =========================================================================
    # Selección genérica
    # =========================================================================

    def _fechas_semana(self, semana: dict, reunion: str) -> list[date]:
        fechas: list[date] = []
        fecha_es = semana.get("fecha_reunion")
        inicio = semana.get("fecha_inicio")
        lunes = db.lunes_de(inicio) if inicio else (db.lunes_de(fecha_es) if fecha_es else None)
        fecha_es_reg = weekly_parser.calcular_dia_reunion(lunes, visita=False) if lunes else None
        fecha_fds = weekly_parser.calcular_dia_fds(lunes) if lunes else fecha_es
        if reunion == ES:
            for f in (fecha_es, lunes, fecha_es_reg):
                if f and f not in fechas:
                    fechas.append(f)
        else:
            for f in (fecha_fds, fecha_es, lunes):
                if f and f not in fechas:
                    fechas.append(f)
        return fechas

    def _ausente_en_semana(self, persona: Persona, reunion: str, semana: Optional[dict]) -> bool:
        if not persona.ausencias or semana is None:
            return False
        return _coincide_ausencia_con_fechas(persona.ausencias, self._fechas_semana(semana, reunion))

    def _esta_ausente(self, persona: Persona, reunion: str) -> bool:
        """True si la persona marcó como ausencia la fecha de esa reunión (o su semana)."""
        if not persona.ausencias:
            return False
        if self._semana_actual is not None:
            return self._ausente_en_semana(persona, reunion, self._semana_actual)
        fechas = [f for f in (self._fecha[reunion], self._fecha[ES] if reunion == FDS else None) if f]
        return _coincide_ausencia_con_fechas(persona.ausencias, fechas)

    def _pool(self, rol: str, reunion: str, solo_genero: Optional[str] = None) -> list[Persona]:
        """Candidatos posibles: rol + activo + no ausente (bloqueadores permanentes)."""
        rol = db.normalizar_rol(rol)
        return [
            p for p in self.personal
            if rol in p.roles
            and p.activo
            and (solo_genero is None or p.genero == solo_genero)
            and not self._esta_ausente(p, reunion)
            # El conductor de La Atalaya ya tiene parte el fin de semana
            and not (reunion == FDS and "Conductor_Atalaya" in p.roles)
        ]

    def _escasez_otros_roles(self, p: Persona, rol: str, reunion: str) -> int:
        """
        Tamaño del pool más pequeño entre los OTROS roles (no logística) de la
        persona. Un número bajo = la persona hace falta en un rol escaso.
        """
        return min(
            (self._tam_pool[(reunion, r)] for r in p.roles & ROLES_POR_REUNION[reunion]
             if r != rol and r not in ROLES_SIN_DESCANSO),
            default=10_000,
        )

    def _puntaje(self, p: Persona, rol: str, reunion: str) -> tuple:
        """Menor = mejor candidato."""
        es_log = rol in ROLES_SIN_DESCANSO
        carga_tipo = p.mes_log[reunion] if es_log else p.mes_partes[reunion]
        ausente_prox = (
            (not es_log)
            and (self._semana_siguiente is not None)
            and self._ausente_en_semana(p, reunion, self._semana_siguiente)
        )
        tam_actual = self._tam_pool[(reunion, rol)] or 10_000
        min_otro = self._escasez_otros_roles(p, rol, reunion)
        reservar = 1 if (min_otro < tam_actual and (es_log or tam_actual - min_otro >= 4)) else 0
        return (
            carga_tipo,                              # menos asignaciones del mismo tipo este mes
            0 if ausente_prox else 1,                # aprovechar a quien estará ausente la próxima semana
            reservar,                                # reservar a quien cubre roles mucho más escasos
            p.mes[reunion],                          # menos asignaciones totales este mes en la reunión
            (reunion, rol) in p.prev_roles,          # no repetir el rol del mes anterior
            p.prev[reunion],                         # menos asignaciones el mes anterior
            p.ultima.get(reunion, date.min),         # más tiempo sin participar
            random.random(),                         # desempate aleatorio
        )

    def _elegir(
        self,
        rol: str,
        reunion: str = ES,
        solo_genero: Optional[str] = None,
        preferir_genero: Optional[str] = None,
        evitar: frozenset | set = frozenset(),
        excluir_en_parte: frozenset | set = frozenset(),
    ) -> Optional[Persona]:
        """
        Elige una persona con el rol dado aplicando niveles de relajación para
        garantizar llenado total (must-fill):

          Nivel 1: libre en esta reunión + descansó la semana pasada + no en `evitar`.
          Nivel 2: libre en esta reunión + descansó.
          Nivel 3: libre en esta reunión (ignora descanso, con aviso).
          Nivel 4: cualquiera con el rol (evita misma parte si hay ≥ 2, con aviso).

        Si hay `preferir_genero`, los niveles 1-3 se intentan primero solo con
        ese género. Ausencias e Inactivos NUNCA se relajan.
        """
        rol  = db.normalizar_rol(rol)
        pool = self._pool(rol, reunion, solo_genero)
        etiqueta = "entre semana" if reunion == ES else "fin de semana"

        if not pool:
            self._avisar(
                f"[{etiqueta}] Sin candidatos para rol='{rol}'"
                + (f", género='{solo_genero}'" if solo_genero else "")
                + ". Revisa los roles en el Catálogo."
            )
            return None

        usados   = self._usados[reunion]
        anterior = self._anterior[reunion]
        exento   = rol in ROLES_SIN_DESCANSO

        niveles: list[tuple[int, Callable[[Persona], bool]]] = [
            (1, lambda p: p.nombre not in usados and (exento or p.nombre not in anterior)
                          and p.nombre not in evitar and p.nombre not in excluir_en_parte),
            (2, lambda p: p.nombre not in usados and (exento or p.nombre not in anterior)
                          and p.nombre not in excluir_en_parte),
            (3, lambda p: p.nombre not in usados and p.nombre not in excluir_en_parte),
        ]
        filtros_genero = ([lambda p: p.genero == preferir_genero] if preferir_genero else []) \
                         + [lambda p: True]

        for por_genero in filtros_genero:
            for num_nivel, nivel in niveles:
                candidatos = [p for p in pool if por_genero(p) and nivel(p)]
                if candidatos:
                    elegido = min(candidatos, key=lambda p: self._puntaje(p, rol, reunion))
                    if num_nivel == 3 and not exento and elegido.nombre in anterior:
                        self._penalidades_semana["nivel3"] += 1
                        self._avisar(
                            f"[{etiqueta} {self._fecha[reunion]}] Rol='{rol}': "
                            f"no hay suficientes personas descansadas; '{elegido.nombre}' "
                            f"repite semana seguida."
                        )
                    self._confirmar(elegido, rol, reunion)
                    return elegido

        # Nivel 4: must-fill — evitar repetir en la misma parte si hay alternativa
        elegido = min(
            pool,
            key=lambda p: (
                p.nombre in excluir_en_parte,
                self._usos_semana[reunion][p.nombre],
                self._puntaje(p, rol, reunion),
            ),
        )
        self._penalidades_semana["nivel4"] += 1
        self._avisar(
            f"[{etiqueta} {self._fecha[reunion]}] Rol='{rol}': no hay suficientes personas "
            f"libres; '{elegido.nombre}' queda con más de una parte."
        )
        self._confirmar(elegido, rol, reunion)
        return elegido

    def _confirmar(self, persona: Persona, rol: str, reunion: str) -> None:
        """Suma carga del mes y marca como asignado en la reunión en curso."""
        persona.mes[reunion] += 1
        if rol in ROLES_SIN_DESCANSO:
            persona.mes_log[reunion] += 1
        else:
            persona.mes_partes[reunion] += 1
            self._con_parte[reunion].add(persona.nombre)
        self._usados[reunion].add(persona.nombre)
        self._usos_semana[reunion][persona.nombre] += 1
        if self._fecha[reunion]:
            persona.ultima[reunion] = self._fecha[reunion]

    # =========================================================================
    # Resumen de carga
    # =========================================================================

    def _generar_resumen_carga(self) -> dict:
        return {
            p.nombre: {
                "entre_semana":  p.mes[ES],
                "fin_de_semana": p.mes[FDS],
                "mes_anterior":  p.prev[ES] + p.prev[FDS],
            }
            for p in sorted(self.personal, key=lambda p: (-p.mes[ES], -p.mes[FDS], p.nombre))
        }

    def _imprimir_resumen_carga(self, resumen: dict) -> None:
        ancho = 60
        print(f"\n{'=' * ancho}")
        print("  RESUMEN DE CARGA DEL MES")
        print("=" * ancho)
        print(f"  {'Nombre':<26} {'Entre sem.':>10} {'Fin sem.':>9} {'Mes ant.':>9}")
        print("-" * ancho)
        for nombre, d in resumen.items():
            print(f"  {nombre:<26} {d['entre_semana']:>10} {d['fin_de_semana']:>9} "
                  f"{d['mes_anterior']:>9}")
        print("=" * ancho)


# ─────────────────────────────────────────────────────────────────────────────
# Historial: programa → filas de la base de datos
# ─────────────────────────────────────────────────────────────────────────────

def filas_historial(programa: dict) -> list[dict]:
    """Convierte un programa (ya editado) en filas para db.guardar_historial()."""
    mes = programa.get("mes")
    filas: list[dict] = []
    for semana in programa.get("semanas", []):
        if not semana.get("fecha_reunion") or semana.get("asamblea"):
            continue
        f_es  = date.fromisoformat(semana["fecha_reunion"])
        lunes = (date.fromisoformat(semana["fecha_inicio"]) if semana.get("fecha_inicio")
                 else db.lunes_de(f_es))
        f_fds = weekly_parser.calcular_dia_fds(lunes)
        base  = {"semana": lunes.isoformat(), "mes": mes or db.mes_de(f_es)}
        asig  = semana["asignaciones"]

        def add(reunion, fecha, seccion, rol, nombre):
            if nombre:
                filas.append({**base, "fecha": fecha.isoformat(), "reunion": reunion,
                              "seccion": seccion, "rol": rol, "nombre": nombre})

        for parte in asig.get("tesoros", []):
            add(ES, f_es, "tesoros", parte.get("rol", "Diamante"), parte.get("asignado"))
        for parte in asig.get("maestros", []):
            tipo = parte.get("tipo", "Individual")
            if tipo == "Presidente":
                continue
            if tipo == "Pareja":
                add(ES, f_es, "maestros", "Trigo", parte.get("trigo"))
                add(ES, f_es, "maestros", "Ayudante", parte.get("ayudante"))
            else:
                rol_m = parte.get("rol") or ("Discurso_H" if tipo == "Discurso_H" else "Trigo")
                add(ES, f_es, "maestros", rol_m, parte.get("asignado"))
            n = 0
            while f"extra_{n}" in parte:
                add(ES, f_es, "maestros", "Ayudante", parte[f"extra_{n}"])
                n += 1
        for parte in asig.get("vida_cristiana", []):
            if parte.get("tipo") == "Necesidades":
                continue
            add(ES, f_es, "vida_cristiana", parte.get("rol", "Oveja"), parte.get("asignado"))
            if parte.get("lector"):
                add(ES, f_es, "vida_cristiana", "Lector_Libro", parte["lector"])
            n = 0
            while f"extra_{n}" in parte:
                add(ES, f_es, "vida_cristiana", "Lector_Libro", parte[f"extra_{n}"])
                n += 1
        for clave, rol_es, rol_fds, _ in LOGISTICA:
            for nombre in asig.get("entre_semana", {}).get(clave, []):
                add(ES, f_es, "entre_semana", rol_es, nombre)
            for nombre in asig.get("fin_de_semana", {}).get(clave, []):
                add(FDS, f_fds, "fin_de_semana", rol_fds, nombre)
        for nombre in asig.get("fin_de_semana", {}).get("atalaya", []):
            add(FDS, f_fds, "fin_de_semana", "Conductor_Atalaya", nombre)
    return filas


# ─────────────────────────────────────────────────────────────────────────────
# Serialización JSON
# ─────────────────────────────────────────────────────────────────────────────

class _DateEncoder(json.JSONEncoder):
    def default(self, obj):
        if isinstance(obj, date):
            return obj.isoformat()
        return super().default(obj)


# ─────────────────────────────────────────────────────────────────────────────
# Entrada principal
# ─────────────────────────────────────────────────────────────────────────────

def mes_por_defecto(hoy: Optional[date] = None) -> str:
    """El mes siguiente (el programa se prepara normalmente con antelación)."""
    hoy = hoy or date.today()
    return f"{hoy.year + 1}-01" if hoy.month == 12 else f"{hoy.year}-{hoy.month + 1:02d}"


def generar_programa(mes: Optional[str] = None) -> dict:
    """
    Función principal del módulo.
    Orquesta la carga de datos, la obtención de la guía y la asignación.

    Args:
        mes: 'YYYY-MM'. Por defecto, el mes siguiente.

    Returns:
        dict con el programa mensual completo (JSON-serializable). Incluye
        'avisos' con los problemas detectados (semanas sin guía, roles sin
        candidatos, personas repetidas…).
    """
    mes = mes or mes_por_defecto()
    anio, m = (int(x) for x in mes.split("-"))

    print("[1/3] Cargando personal desde la base de datos...")
    personal = _cargar_personal()
    print(f"      {len(personal)} personas cargadas.")

    print(f"[2/3] Obteniendo la guía de actividades de {mes}...")
    semanas, avisos = guia.obtener_semanas_mes(anio, m)
    if not semanas:
        return {"mes": mes, "semanas": [], "avisos": avisos or ["No hay semanas para procesar."]}

    lunes_mes = tuple(db.lunes_de(s["fecha_inicio"]).isoformat()
                      for s in semanas if s.get("fecha_inicio"))
    cfg = config.leer()
    asambleas, visitas = set(cfg["semanas_asamblea"]), set(cfg["semanas_visita"])
    suplentes = cfg.get("atalaya_suplente") or {}
    for s in semanas:
        lunes = db.lunes_de(s["fecha_inicio"]) if s.get("fecha_inicio") else None
        s["asamblea"] = bool(lunes) and lunes.isoformat() in asambleas
        s["visita"]   = bool(lunes) and lunes.isoformat() in visitas
        s["atalaya_suplente"] = (
            "" if (not lunes or s["asamblea"])
            else str(suplentes.get(lunes.isoformat(), "")).strip()
        )
        if s["visita"]:
            # Visita del superintendente: la reunión de entre semana pasa al martes
            s["fecha_reunion"] = weekly_parser.calcular_dia_reunion(lunes, visita=True)
            s["fecha_exacta"]  = weekly_parser.formatear_fecha_exacta(s["fecha_reunion"])
    if any(s["atalaya_suplente"] for s in semanas):
        titular = _titular_atalaya(personal)
        for s in semanas:
            if s["asamblea"]:
                s["atalaya_conductor"] = ""
            else:
                s["atalaya_conductor"] = s["atalaya_suplente"] or titular
    previo = db.historial(antes_de=min(lunes_mes), excluir_semanas=lunes_mes) if lunes_mes else []

    print(f"[3/3] Asignando personal a {len(semanas)} semana(s)...")
    motor = Assignator(personal, semanas, previo, mes_anterior=db.mes_anterior(mes))

    with warnings.catch_warnings(record=True) as capturados:
        warnings.simplefilter("always")
        programa = motor.asignar_mes()

    # Agrupar avisos repetidos (ej. el mismo rol sin candidatos cada semana)
    conteo = Counter(str(w.message) for w in capturados)
    programa["mes"] = mes
    programa["banner_color"] = random.choice(config.PALETA_BANNER)
    programa["avisos"] = avisos + [f"{msg} (×{n})" if n > 1 else msg for msg, n in conteo.items()]
    if programa["avisos"]:
        print(f"\n  [!] {len(programa['avisos'])} advertencia(s) durante la asignacion:")
        for aviso in programa["avisos"]:
            print(f"     {aviso}")

    OUTPUT_JSON.write_text(
        json.dumps(programa, ensure_ascii=False, indent=2, cls=_DateEncoder),
        encoding="utf-8",
    )
    print(f"\n[OK] Programa guardado en: {OUTPUT_JSON}")
    return programa


if __name__ == "__main__":
    import sys

    db.inicializar()
    generar_programa(sys.argv[1] if len(sys.argv) > 1 else None)
