# -*- coding: utf-8 -*-
"""
services/vbt/maquina_estados.py — Máquina de estados finitos para la segmentación y análisis de repeticiones VBT.
"""
from __future__ import annotations

import logging
import math
from collections import deque
from typing import Optional

import numpy as np
from scipy.signal import butter, filtfilt, find_peaks
from scipy.ndimage import median_filter
try:
    from scipy.integrate import trapezoid
except ImportError:
    try:
        from numpy import trapezoid  # type: ignore
    except ImportError:
        from numpy import trapz as trapezoid  # type: ignore

from services.vbt.configuracion import ConfigVBT, GRAVEDAD, logger
from services.vbt.modelos_datos import Repeticion


class MaquinaEstadosRep:
    """
    Estados: calibrando -> reposo -> excentrica <-> concentrica.
    Trabaja con la posición Y suavizada, la X cruda (para el bar path) y la
    velocidad con signo. Devuelve un objeto Repeticion cada vez que se cierra
    una rep válida.
    """

    def __init__(self, cfg: ConfigVBT, fps: float, ejercicio: str = "auto"):
        if ejercicio not in ("auto", "peso_muerto", "sentadilla", "press_banca"):
            raise ValueError("ejercicio debe ser auto, peso_muerto, sentadilla o press_banca")
        self.ejercicio = ejercicio
        self._permite_ascenso_inicial = ejercicio in ("auto", "peso_muerto")
        self._calibracion_completa = False
        self._semilla = deque(maxlen=max(3, int(fps * 2))) if math.isfinite(fps) and fps > 0 else deque()
        self._salidas_pendientes = deque()
        self.cfg = cfg
        if not math.isfinite(fps) or fps <= 0:
            raise ValueError("fps debe ser positivo y finito")
        self.fps = fps
        self.estado = "calibrando"
        self.reps = 0
        self.descartes: list[dict] = []
        self._ultimo_t: Optional[float] = None
        self._historial = deque(maxlen=max(3, int(fps * 5)))
        self._requiere_reposo = False
        self._inicio_quietud: Optional[float] = None
        self._fin_estable: Optional[tuple[float, float]] = None

        self.y_inicial: Optional[float] = None
        self.y_mas_bajo: Optional[float] = None
        self.y_tope: Optional[float] = None
        self.inicio_fase_y: Optional[float] = None

        self.frames_estables = 0             # solo para la calibración inicial
        self.frames_quietos = 0              # quietud global (fin de serie)
        self.buffer_arranque: list = []      # reposo: (t, v) previos al despegue
        self.buffer_subida: list = []        # excéntrica: (t, v>0) tras el fondo
        self.vels_concentrica: list = []     # (t, v) de la concéntrica actual
        self.t_inicio_concentrica = 0.0
        self.escala_fija_m_px = 0.005        # fallback conservador
        self.escala_fijada = False           # congelada tras el setup
        self._escala_observada = False      # distingue calibración de fallback numérico
        self._ultimo_alto_caja: Optional[float] = None

        # Cronometraje de fases
        self.t_inicio_rep = 0.0
        self.t_inicio_excentrica = 0.0
        self.t_fin_descenso = 0.0            # última vez que profundizó
        self.t_fin_ascenso = 0.0             # timestamp de máxima altura de empuje (acoplado a y_tope_empuje)
        self.t_en_tope_empuje: Optional[float] = None
        self.y_tope_empuje: Optional[float] = None
        self.y_ref_ganancia: Optional[float] = None
        self.t_ultima_ganancia = 0.0
        self.empuje_cerrado = False
        self._t_exc_pend = 0.0               # excéntrica de la rep en curso
        self._t_amort_pend: Optional[float] = None

        # Bar path
        self.x_suave: Optional[float] = None
        self.path_rep: list = []             # [(t, x, y)] desde inicio de rep

        # Telemetría / diagnóstico
        self.fase_maxima = "calibrando"
        self.max_descenso_px = 0.0
        self.vels_serie: list = []           # todas las velocidades concéntricas

    # --------------------------------------------------------------
    def _umbrales(self, alto_caja: Optional[float]) -> tuple:
        c = self.cfg
        if alto_caja and alto_caja > 0:
            return (max(alto_caja * c.frac_rom_minimo, c.rom_minimo_px_piso),
                    max(alto_caja * c.frac_reversa, c.reversa_px_piso),
                    max(alto_caja * c.frac_compromiso, c.compromiso_px_piso))
        return c.rom_minimo_px_piso + 5.0, c.reversa_px_piso + 2.0, c.compromiso_px_piso

    def _fijar_escala(self, alto_caja: Optional[float] = None, m_por_px: Optional[float] = None):
        if self.escala_fijada:
            return
        if m_por_px and math.isfinite(m_por_px) and m_por_px > 0:
            self._escala_observada = True
            self.escala_fija_m_px = float(m_por_px)
            self.escala_fijada = True
        elif alto_caja and math.isfinite(alto_caja) and alto_caja > 0:
            self._escala_observada = True
            self.escala_fija_m_px = float(self.cfg.diametro_disco_m / alto_caja)
            self.escala_fijada = True

    def sincronizar_escala(self, m_por_px: Optional[float], fijar: bool = False):
        """Sincroniza directamente el factor de escala m_por_px proveniente de RastreadorDisco."""
        if m_por_px and math.isfinite(m_por_px) and m_por_px > 0 and not self.escala_fijada:
            self._escala_observada = True
            self.escala_fija_m_px = float(m_por_px)
            if fijar:
                self.escala_fijada = True
                logger.info(
                    f"Escala unificada sincronizada y fijada desde rastreador: "
                    f"{self.escala_fija_m_px:.6f} m/px ({self.cfg.diametro_disco_m / self.escala_fija_m_px:.1f}px)"
                )

    def _reiniciar_a_reposo(self, y: float):
        self.estado = "reposo"
        self.y_inicial = self.inicio_fase_y = self.y_mas_bajo = self.y_tope = y
        self.buffer_arranque.clear()
        self.buffer_subida.clear()
        self.vels_concentrica.clear()
        self.path_rep.clear()
        self._t_exc_pend = 0.0
        self._t_amort_pend = None
        self.t_en_tope_empuje = None
        self._inicio_quietud = self._fin_estable = None
        self.frames_quietos = self.frames_estables = 0

    def _invalidar_segmento(self, t: float, y: float, motivo: str) -> None:
        if self.estado in ("concentrica", "excentrica"):
            self.descartes.append({"t_inicio_s": self.t_inicio_rep, "t_fin_s": t, "motivo": motivo})
        self._reiniciar_a_reposo(y)
        self.estado = "calibrando"
        self._requiere_reposo = True
        self.frames_estables = self.frames_quietos = 0
        self._historial.clear()
        self._semilla.clear()
        self.y_inicial = None  # una posición inválida nunca es referencia de recuperación
        self.x_suave = None

    def _recuperar_arranque(self) -> None:
        """Incluye el extremo previo al umbral de velocidad, sin inventar muestras."""
        if not self.buffer_arranque or not self._historial:
            return
        t_primero = self.buffer_arranque[0][0]
        previos = [p for p in self._historial if p[0] <= t_primero]
        if not previos:
            return
        cerca_inicio = [p for p in previos if p[4] >= self.y_inicial - .5]
        fondo = cerca_inicio[-1] if cerca_inicio else previos[-1]
        self.buffer_arranque = [(p[0], p[3], p[2], p[4])
                                for p in self._historial if p[0] >= fondo[0]]

    def _trayectoria_arranque(self) -> list:
        """Recupera la X de cada instante; repetir la X actual borraba la deriva."""
        por_t = {p[0]: p for p in self._historial}
        return [por_t[p[0]] for p in self.buffer_arranque if p[0] in por_t]

    def _entrar_excentrica(self, t: float, y: float, v: float = 0.0, y_raw: Optional[float] = None):
        if not self.escala_fijada and self._escala_observada:
            self.escala_fijada = True
            logger.info(
                f"Escala bloqueada al iniciar repetición: "
                f"{self.escala_fija_m_px:.6f} m/px ({self.cfg.diametro_disco_m / self.escala_fija_m_px:.1f}px)"
            )
        self.estado = self.fase_maxima = "excentrica"
        self.y_mas_bajo = y
        self.t_inicio_rep = self.t_inicio_excentrica = t
        self.t_fin_descenso = t
        self.buffer_subida.clear()
        y_r = float(y_raw if y_raw is not None else y)
        self.path_rep = [(t, float(self.x_suave) if self.x_suave is not None else 0.0, float(y), float(v), y_r)]
        if self._historial:
            recientes = [p for p in self._historial if p[0] >= t - .5]
            tope = min(reversed(recientes), key=lambda p: p[4])
            self.path_rep = [p for p in self._historial if p[0] >= tope[0]]
            self.t_inicio_rep = self.t_inicio_excentrica = tope[0]

    def _abrir_empuje(self, t: float, y: float):
        self._fin_estable = None
        if not self.escala_fijada and self._escala_observada:
            self.escala_fijada = True
            logger.info(
                f"Escala bloqueada al iniciar empuje: "
                f"{self.escala_fija_m_px:.6f} m/px ({self.cfg.diametro_disco_m / self.escala_fija_m_px:.1f}px)"
            )
        self.y_tope = self.y_tope_empuje = self.y_ref_ganancia = y
        self.t_ultima_ganancia = t
        self.t_fin_ascenso = t
        self.t_en_tope_empuje = t
        self.empuje_cerrado = False

    def _entrar_concentrica_desde_fondo(self, t: float, y: float):
        self.estado = self.fase_maxima = "concentrica"
        self._abrir_empuje(t, y)
        self._t_exc_pend = max(self.t_fin_descenso - self.t_inicio_excentrica, 0.0)

        # Extremos observados, no el cruce por cero retrasado del filtro causal.
        puntos = np.asarray(self.path_rep, dtype=float)
        ys = median_filter(puntos[:, 4], size=3, mode="nearest")
        fondo_i = int(np.argmax(ys))
        t_inicio_conc = t_fin_descenso = float(puntos[fondo_i, 0])
        y_inicio_conc = float(ys[fondo_i])
        # Una meseta prolongada separa bajada y subida. La pausa del fondo
        # no pertenece a la concéntrica; una pausa DURANTE la subida sí.
        cerca = np.flatnonzero(ys >= y_inicio_conc - .5)
        if cerca.size >= 3 and puntos[cerca[-1], 0] - puntos[cerca[0], 0] >= .20:
            t_fin_descenso = float(puntos[cerca[0], 0])
            t_inicio_conc = float(puntos[cerca[-1], 0])
            y_inicio_conc = float(ys[cerca[-1]])
        self.t_fin_descenso = t_fin_descenso
        self._t_exc_pend = max(t_fin_descenso - self.t_inicio_excentrica, 0.0)
        self.t_inicio_concentrica = t_inicio_conc
        self.inicio_fase_y = float(y_inicio_conc)
        self.t_fin_ascenso = t
        self.t_en_tope_empuje = t

        # Recuperar velocidades de la fase concéntrica desde t_inicio_concentrica
        vels_recuperadas = [
            (p[0], p[3]) for p in self.path_rep
            if p[0] >= (self.t_inicio_concentrica - 1e-5) and p[3] > 0
        ]
        if vels_recuperadas:
            self.vels_concentrica = vels_recuperadas
        elif self.buffer_subida:
            self.vels_concentrica = list(self.buffer_subida)
        else:
            self.vels_concentrica = []

        self.vels_serie.extend(v for _, v in self.vels_concentrica)
        self._t_amort_pend = max(self.t_inicio_concentrica - self.t_fin_descenso, 0.0)
        self.buffer_subida.clear()

    # --------------------------------------------------------------
    def actualizar(self, t: float, x: float, y: float, v: float,
                   alto_caja: Optional[float], m_por_px: Optional[float] = None,
                   y_raw: Optional[float] = None, muestra_valida: bool = True,
                   escala_calibrada: bool = True,
                   tiempo_valido: bool = True) -> Optional[Repeticion]:
        """Y crece hacia abajo; v positiva al subir. Escala en metros/píxel.

        Conserva hasta 2 s de posiciones iniciales observadas. Al calibrar,
        reprocesa esos puntos con velocidades recalculadas en la escala final.
        Seleccionar ejercicio evita interpretar el unrack ascendente como rep.
        ``auto`` conserva compatibilidad, pero no puede distinguirlo por sí solo.
        """
        numericos = (t, x, y, v) + (() if y_raw is None else (y_raw,))
        if (not all(math.isfinite(z) for z in numericos)
                or any(z is not None and (not math.isfinite(z) or z <= 0)
                       for z in (alto_caja, m_por_px))):
            # Romper la continuidad sin contaminar el reloj con NaN.
            self._invalidar_segmento(self._ultimo_t or 0., self.y_inicial or 0.,
                                     "muestra_no_finita")
            return None
        if self._ultimo_t is not None and t <= self._ultimo_t:
            self._invalidar_segmento(self._ultimo_t, y, "tiempo_no_monotono")
            return None
        limite_gap = max(2.5 / self.fps, self.cfg.gap_max_metricas_s)
        fallo = (not muestra_valida or not tiempo_valido
                 or (self._ultimo_t is not None and t - self._ultimo_t > limite_gap))
        if not self._calibracion_completa and not fallo:
            if not escala_calibrada:
                self._semilla.append((t, x, y, y_raw))
                self._ultimo_t = t
                return None
            # Una bandera sin escala numérica no habilita métricas con fallback.
            escala = m_por_px or (self.cfg.diametro_disco_m / alto_caja if alto_caja else None)
            if escala is None:
                self._semilla.append((t, x, y, y_raw))
                self._ultimo_t = t
                return None
            self._calibracion_completa = True
            semilla = list(self._semilla)
            self._semilla.clear()
            if semilla:
                semilla.append((t, x, y, y_raw))
                self._ultimo_t = None
                for i, (ti, xi, yi, raw) in enumerate(semilla):
                    vi = (-(yi - semilla[i-1][2]) * escala / (ti - semilla[i-1][0])
                          if i else 0.)
                    rep = self._procesar_muestra(ti, xi, yi, vi, alto_caja,
                                                escala, raw)
                    if rep is not None:
                        self._salidas_pendientes.append(rep)
                return self._salidas_pendientes.popleft() if self._salidas_pendientes else None
        rep = self._procesar_muestra(t, x, y, v, alto_caja, m_por_px, y_raw,
                                     muestra_valida, escala_calibrada, tiempo_valido)
        if rep is not None:
            self._salidas_pendientes.append(rep)
        return self._salidas_pendientes.popleft() if self._salidas_pendientes else None

    def _procesar_muestra(self, t: float, x: float, y: float, v: float,
                   alto_caja: Optional[float],
                   m_por_px: Optional[float] = None,
                   y_raw: Optional[float] = None,
                   muestra_valida: bool = True,
                   escala_calibrada: bool = True,
                   tiempo_valido: bool = True) -> Optional[Repeticion]:
        if not all(math.isfinite(z) for z in (t, x, y, v)):
            return None
        if y_raw is not None and not math.isfinite(y_raw):
            return None
        if any(z is not None and (not math.isfinite(z) or z <= 0) for z in (alto_caja, m_por_px)):
            return None
        if self._ultimo_t is not None and t <= self._ultimo_t:
            return None
        if (not muestra_valida or not escala_calibrada or not tiempo_valido
                or (self._ultimo_t is not None
                    and t - self._ultimo_t > max(2.5 / self.fps, self.cfg.gap_max_metricas_s))):
            motivo = "escala_no_calibrada" if not escala_calibrada else (
                "posicion_reconstruida" if not muestra_valida else "hueco_seguimiento")
            if not tiempo_valido:
                motivo = "tiempo_no_fiable"
            self._invalidar_segmento(t, y, motivo)
            self._ultimo_t = t
            return None
        self._ultimo_t = t
        self._ultimo_alto_caja = alto_caja
        y_r = float(y_raw if y_raw is not None else y)
        if m_por_px and math.isfinite(m_por_px) and m_por_px > 0:
            self._escala_observada = True
            if not self.escala_fijada:
                self.escala_fija_m_px = float(m_por_px)
        elif alto_caja and math.isfinite(alto_caja) and alto_caja > 0:
            self._escala_observada = True
            if not self.escala_fijada:
                self.escala_fija_m_px = float(self.cfg.diametro_disco_m / alto_caja)
        rom_min, reversa, compromiso = self._umbrales(alto_caja)

        self.x_suave = x if self.x_suave is None else (self.x_suave * 0.7 + x * 0.3)
        self._historial.append((t, float(self.x_suave), float(y), float(v), y_r))

        if self._requiere_reposo:
            # Sólo puntos posteriores al fallo. No recuperar una subida truncada:
            # esperar quietud o un descenso observado de ROM suficiente.
            if self.y_inicial is None:
                self.y_inicial = y
            self.y_inicial = min(self.y_inicial, y)
            self.frames_estables = self.frames_estables + 1 if abs(v) < self.cfg.vel_min_registro else 0
            if self.frames_estables >= max(3, self.fps * self.cfg.seg_estabilidad_setup):
                self._requiere_reposo = False
                self._fijar_escala(alto_caja, m_por_px)
                self._reiniciar_a_reposo(y)
                return None
            if y - self.y_inicial >= rom_min and v < -self.cfg.vel_min_registro:
                self._requiere_reposo = False
                self._fijar_escala(alto_caja, m_por_px)
                self.inicio_fase_y = self.y_tope = self.y_inicial
                self.t_inicio_rep = t
                self._entrar_excentrica(t, y, v, y_raw=y_r)
            return None

        if self.y_inicial is None:
            self.y_inicial = self.y_mas_bajo = self.y_tope = self.inicio_fase_y = y

        # En banca/sentadilla, seguir la altura del unrack sin abrir una rep.
        if (not self._permite_ascenso_inicial
                and self.estado in ("calibrando", "reposo")):
            self.y_inicial = min(self.y_inicial, y)

        self.frames_quietos = (self.frames_quietos + 1
                               if abs(v) < self.cfg.vel_min_registro else 0)
        if self.frames_quietos == 1:
            self._inicio_quietud = t
        elif self.frames_quietos == 0:
            self._inicio_quietud = None

        self.max_descenso_px = max(self.max_descenso_px, abs(y - self.y_inicial))

        if self.estado in ("excentrica", "concentrica"):
            self.path_rep.append((t, float(self.x_suave) if self.x_suave is not None else 0.0, float(y), float(v), y_r))
            tope_pts = int(self.fps * 30)
            if len(self.path_rep) > tope_pts:
                self.path_rep = self.path_rep[-tope_pts:]

        rep_cerrada: Optional[Repeticion] = None

        if self.estado == "calibrando":
            # Acumular muestras de arranque durante calibrando ante posible inicio concéntrico inmediato (peso muerto)
            if v > self.cfg.vel_min_registro:
                self.buffer_arranque.append((t, v, float(y), y_r))
                if len(self.buffer_arranque) > int(self.fps * 5):
                    self.buffer_arranque = self.buffer_arranque[-int(self.fps * 5):]
            else:
                self.buffer_arranque.clear()

            # Solo actualizar y_inicial si la barra no está en un ascenso concéntrico activo
            if y < self.y_inicial and v <= self.cfg.vel_min_registro:
                self.y_inicial = y

            self.frames_estables = (self.frames_estables + 1
                                    if abs(v) < self.cfg.vel_min_setup else 0)

            ascenso = self.y_inicial - y
            ascenso_sostenido = (ascenso > compromiso and len(self.buffer_arranque) >= 2 and v > self.cfg.vel_min_registro)

            if self.frames_estables > self.fps * self.cfg.seg_estabilidad_setup:
                logger.info(f"Setup por estabilización. ROM mínimo: {rom_min:.1f}px")
                self._fijar_escala(alto_caja, m_por_px=m_por_px)
                self._reiniciar_a_reposo(y)
            elif (y - self.y_inicial) > compromiso:
                logger.info("Setup forzado por descenso inmediato: repetición iniciada.")
                self._fijar_escala(alto_caja, m_por_px=m_por_px)
                self.inicio_fase_y = self.y_tope = self.y_inicial
                self.t_inicio_rep = t
                self._entrar_excentrica(t, y, v, y_raw=y_r)
            elif self._permite_ascenso_inicial and (ascenso >= rom_min or ascenso_sostenido):
                logger.info("Setup forzado por ascenso inmediato (peso muerto / concéntrico-primero): repetición iniciada.")
                self._fijar_escala(alto_caja, m_por_px=m_por_px)
                self.estado = self.fase_maxima = "concentrica"
                self._abrir_empuje(t, y)

                self._recuperar_arranque()
                t_arranque = self.buffer_arranque[0][0] if self.buffer_arranque else t
                y_arranque = self.buffer_arranque[0][2] if self.buffer_arranque else self.y_inicial

                self.inicio_fase_y = float(max(self.y_inicial, y_arranque))
                self.t_inicio_concentrica = t_arranque
                self.t_inicio_rep = t_arranque
                self.vels_concentrica = [(p[0], p[1]) for p in self.buffer_arranque] if self.buffer_arranque else [(t, v)]
                self.t_fin_ascenso = t
                self.t_en_tope_empuje = t
                self.vels_serie.extend(v_i for _, v_i in self.vels_concentrica)
                self._t_exc_pend = 0.0
                self._t_amort_pend = None

                if self.buffer_arranque:
                    self.path_rep = self._trayectoria_arranque()
                else:
                    self.path_rep = [(t, float(self.x_suave) if self.x_suave is not None else 0.0, float(y), float(v), y_r)]
                self.buffer_arranque.clear()

        elif self.estado == "reposo":
            if v > self.cfg.vel_min_registro:
                self.buffer_arranque.append((t, v, float(y), y_r))
                if len(self.buffer_arranque) > int(self.fps * 5):
                    self.buffer_arranque = self.buffer_arranque[-int(self.fps * 5):]
            else:
                self.buffer_arranque.clear()

            ascenso = self.y_inicial - y
            ascenso_sostenido = (ascenso > compromiso and len(self.buffer_arranque) >= 2 and v > self.cfg.vel_min_registro)

            if y > (self.y_inicial + compromiso):
                self.inicio_fase_y = self.y_inicial
                self.t_inicio_rep = t
                self._entrar_excentrica(t, y, v, y_raw=y_r)
            elif self._permite_ascenso_inicial and (ascenso >= rom_min or ascenso_sostenido):
                self.estado = self.fase_maxima = "concentrica"
                self._abrir_empuje(t, y)

                self._recuperar_arranque()
                t_arranque = self.buffer_arranque[0][0] if self.buffer_arranque else t
                y_arranque = self.buffer_arranque[0][2] if self.buffer_arranque else self.y_inicial

                self.inicio_fase_y = float(max(self.y_inicial, y_arranque))
                self.t_inicio_concentrica = t_arranque
                self.t_inicio_rep = self.t_inicio_concentrica
                self.vels_concentrica = [(p[0], p[1]) for p in self.buffer_arranque] if self.buffer_arranque else [(t, v)]
                self.t_fin_ascenso = self.t_inicio_concentrica
                self.t_en_tope_empuje = self.t_inicio_concentrica
                self.vels_serie.extend(v_i for _, v_i in self.vels_concentrica)
                self._t_exc_pend = 0.0
                self._t_amort_pend = None

                if self.buffer_arranque:
                    self.path_rep = self._trayectoria_arranque()
                else:
                    self.path_rep = [(t, float(self.x_suave) if self.x_suave is not None else 0.0, float(y), float(v), y_r)]
                self.buffer_arranque.clear()

        elif self.estado == "excentrica":
            if (self.buffer_subida
                    and (t - self.buffer_subida[-1][0]) > 2.5 / self.fps):
                self.buffer_subida.clear()

            if y > self.y_mas_bajo:
                self.y_mas_bajo = y
                self.t_fin_descenso = t
                self.buffer_subida.clear()
            elif v < -self.cfg.vel_min_registro:
                self.buffer_subida.clear()
            elif v > self.cfg.vel_min_registro:
                self.buffer_subida.append((t, v))

            if y < (self.y_mas_bajo - reversa):
                if abs(self.y_mas_bajo - self.inicio_fase_y) >= rom_min:
                    self._entrar_concentrica_desde_fondo(t, y)
                else:
                    self._reiniciar_a_reposo(y)

        elif self.estado == "concentrica":
            # Fijar el inicio de quietud en el extremo, sin cerrar todavía la rep.
            # El ruido de un lockout prolongado no debe prolongar la concéntrica.
            tolerancia_tope = max(1.0, .003 / self.escala_fija_m_px)
            if self._fin_estable is not None and y < self._fin_estable[1] - tolerancia_tope:
                self._fin_estable = None  # reanudó el ascenso tras una pausa interior
            if (self._fin_estable is None and self._inicio_quietud is not None
                    and t - self._inicio_quietud >= self.cfg.seg_estabilidad_setup
                    and self.y_tope_empuje is not None
                    and abs(y - self.y_tope_empuje) <= tolerancia_tope):
                self._fin_estable = (self._inicio_quietud, y)
            if v > 0 and not self.empuje_cerrado:
                self.vels_concentrica.append((t, v))
                self.vels_serie.append(v)

            if self.y_tope_empuje is None:
                self._abrir_empuje(t, y)

            if not self.empuje_cerrado:
                if y < self.y_tope_empuje and v > 0:
                    self.y_tope_empuje = y
                    self.t_en_tope_empuje = t
                    self.t_fin_ascenso = t

                rom_actual = abs(self.y_tope_empuje - self.inicio_fase_y)
                margen = max(rom_actual * self.cfg.frac_ganancia_util, 2.0)
                sube_de_verdad = (y < (self.y_ref_ganancia - margen)
                                  and v > self.cfg.vel_sticking)
                if sube_de_verdad:
                    self.y_ref_ganancia = y
                    self.t_ultima_ganancia = t
                # Una pausa intermedia no prueba lockout. Esperar inversión o
                # cierre explícito por inactividad/fin del video evita dividir un grind.

            if not rep_cerrada and y < self.y_tope:
                self.y_tope = y

            if not rep_cerrada and y > (self.y_tope + reversa):
                if abs(self.y_tope - self.inicio_fase_y) >= rom_min:
                    rep_cerrada = self._cerrar_repeticion(t)
                    self.inicio_fase_y = self.y_tope
                    self.t_inicio_rep = t
                    self._entrar_excentrica(t, y, v, y_raw=y_r)
                else:
                    self._reiniciar_a_reposo(y)

        return rep_cerrada

    # --------------------------------------------------------------
    def cerrar_por_inactividad(self, t: float) -> Optional[Repeticion]:
        """Cierra la última rep si la serie termina bloqueada arriba (lockout)."""
        if self._salidas_pendientes:
            return self._salidas_pendientes.popleft()
        if self.estado != "concentrica" or len(self.vels_concentrica) <= 3:
            return None
        if (self._ultimo_t is None
                or t - self._ultimo_t > max(2.5 / self.fps, self.cfg.gap_max_metricas_s)
                or self.frames_quietos < max(3, self.fps * self.cfg.seg_estabilidad_setup)):
            self.descartes.append({"t_inicio_s": self.t_inicio_rep, "t_fin_s": t,
                                  "motivo": "final_no_observado"})
            self.estado = "finalizado"
            return None
        rom_min, _, _ = self._umbrales(self._ultimo_alto_caja)
        tope = self.y_tope_empuje if self.y_tope_empuje is not None else self.y_tope
        if abs(tope - self.inicio_fase_y) < rom_min:
            return None
        t_fin_real = t
        rep = self._cerrar_repeticion(t_fin_real)
        self.estado = "finalizado"
        self.vels_concentrica = []
        return rep

    # --------------------------------------------------------------
    def _analizar_cinematica_fase_cero(
        self,
        t_inicio_conc: float,
        t_fin_empuje: float,
        rom_m: float,
        duracion: float,
    ) -> tuple[float, float, float, np.ndarray, np.ndarray]:
        """
        Nivel 2 (Filtro de Fase Cero Post-Repetición):
        Analiza la cinemática de la repetición aplicando:
        1. Extracción de posiciones subpixel crudas con margen temporal de frontera.
        2. Remuestreo uniforme respetando los tiempos de adquisición y su resolución.
        3. Filtro paso bajo Butterworth bidireccional (fase cero, 4to orden, fc = 5.0 Hz).
        4. Diferencias finitas sobre la posición filtrada para velocidad v(t).
        5. Extracción de v_peak = max(v(t)) en la fase concéntrica sin convoluciones.
        6. Fase propulsiva con debouncing temporal (a(t) < -GRAVEDAD sostenido >= 40 ms).
        7. Media concéntrica = desplazamiento / duración; integración temporal para MPV.
        """
        t_fin_eval = max(t_fin_empuje, t_inicio_conc + 1e-3)
        margin = 0.20  # Margen temporal de amortiguación para bordes de filtrado

        # Puntos candidatos en ventana extendida
        pts = [
            p for p in self.path_rep
            if (t_inicio_conc - margin) <= p[0] <= (t_fin_eval + margin)
        ]
        if len(pts) < 5:
            pts = [p for p in self.path_rep if t_inicio_conc <= p[0] <= t_fin_eval]

        if len(pts) < 5:
            v_fallback = float(rom_m / duracion) if (rom_m > 0 and duracion > 0) else 0.0
            return v_fallback, v_fallback, v_fallback, np.array([]), np.array([])

        pts_t = np.array([p[0] for p in pts], dtype=float)
        pts_y = np.array([p[4] if len(p) >= 5 else p[2] for p in pts], dtype=float)

        validos = np.isfinite(pts_t) & np.isfinite(pts_y)
        pts_t, pts_y = pts_t[validos], pts_y[validos]
        orden = np.argsort(pts_t, kind="stable")
        pts_t, pts_y = pts_t[orden], pts_y[orden]
        pts_t, indices = np.unique(pts_t, return_index=True)
        pts_y = pts_y[indices]
        if pts_t.size < 4:
            return 0.0, 0.0, 0.0, np.array([]), np.array([])

        # El margen del filtro también es señal: un salto justo antes/después
        # de la fase no debe propagarse hacia las métricas por filtfilt.
        gaps = np.diff(pts_t)
        saltos = np.abs(np.diff(pts_y)) * self.escala_fija_m_px / gaps
        cortes = np.flatnonzero((gaps > max(2.5 / self.fps, self.cfg.gap_max_metricas_s))
                               | (saltos > self.cfg.vel_max_valida * 1.15))
        izquierda, derecha = 0, len(pts_t)
        for i in cortes:
            if pts_t[i + 1] <= t_inicio_conc:
                izquierda = i + 1
            elif pts_t[i] >= t_fin_eval:
                derecha = min(derecha, i + 1)
            else:
                return 0.0, 0.0, 0.0, np.array([]), np.array([])
        pts_t, pts_y = pts_t[izquierda:derecha], pts_y[izquierda:derecha]
        if len(pts_t) < 5 or pts_t[0] > t_inicio_conc or pts_t[-1] < t_fin_eval:
            return 0.0, 0.0, 0.0, np.array([]), np.array([])

        # No crear resolución temporal artificial cuando faltan detecciones.
        fs = min(float(self.fps), 1.0 / float(np.median(np.diff(pts_t))))
        dt = 1.0 / fs
        t_min = float(pts_t[0])
        t_max = float(pts_t[-1])

        if (t_max - t_min) < 2.0 * dt or pts_t.size < 4:
            v_fallback = float(rom_m / duracion) if (rom_m > 0 and duracion > 0) else 0.0
            return v_fallback, v_fallback, v_fallback, pts_t, np.array([])

        # Remuestreo a grilla temporal uniforme constante
        t_grid = np.linspace(t_min, t_max, max(2, int(round((t_max - t_min) / dt)) + 1))
        dt = float(t_grid[1] - t_grid[0])
        fs = 1.0 / dt
        y_grid = np.interp(t_grid, pts_t, pts_y)

        # Filtro Butterworth paso bajo de fase cero (bidireccional)
        fc = min(self.cfg.filtro_corte_hz, 0.45 * fs)
        wn = fc / (0.5 * fs)
        order = 4 if len(y_grid) > 15 else (2 if len(y_grid) >= 7 else 1)

        if order >= 1:
            try:
                b, a = butter(order, wn, btype="low")
                padlen = min(3 * max(len(a), len(b)), len(y_grid) - 2)
                if padlen > 0:
                    y_filt = filtfilt(b, a, y_grid, padlen=padlen)
                else:
                    y_filt = y_grid
            except Exception as e:
                logger.warning(f"Filtro Butterworth falló ({e}); repetición sin métricas válidas.")
                return 0.0, 0.0, 0.0, np.array([]), np.array([])
        else:
            y_filt = y_grid

        # Diferencias finitas sobre la posición filtrada; no derivadas analíticas.
        scale = float(self.escala_fija_m_px)
        v_grid = -np.gradient(y_filt, dt) * scale

        # Incluir extremos exactos: no perder fracciones de frame al integrar.
        interior = t_grid[(t_grid > t_inicio_conc) & (t_grid < t_fin_eval)]
        t_conc = np.r_[t_inicio_conc, interior, t_fin_eval]
        v_conc = np.interp(t_conc, t_grid, v_grid)
        desplazamiento = float((np.interp(t_inicio_conc, t_grid, y_filt)
                                 - np.interp(t_fin_eval, t_grid, y_filt)) * scale)
        v_avg = desplazamiento / (t_fin_eval - t_inicio_conc)
        v_peak = float(np.max(v_conc))
        mpv = self._calcular_mpv(t_conc, v_conc, fallback=v_avg)

        return v_avg, v_peak, mpv, t_conc, v_conc

    def _refinar_fin_estable(self, t_fin: float, fallback: float) -> float:
        """Primer cruce de velocidad por cero cerca del extremo final observado.

        El umbral causal de quietud sólo habilita esta búsqueda. No recorta
        la fase cuando la barra todavía avanza lentamente hacia el lockout.
        """
        pts = np.asarray([p for p in self.path_rep
                          if self.t_inicio_concentrica - .2 <= p[0] <= t_fin], dtype=float)
        if len(pts) < 7 or not np.all(np.isfinite(pts)):
            return fallback
        dt = np.diff(pts[:, 0])
        if np.any(dt <= 0) or np.max(dt) > max(2.5 / self.fps, self.cfg.gap_max_metricas_s):
            return fallback
        grid = np.linspace(pts[0, 0], pts[-1, 0], max(7, int(round((pts[-1, 0] - pts[0, 0]) * self.fps)) + 1))
        fs = 1 / (grid[1] - grid[0])
        try:
            b, a = butter(2, min(self.cfg.filtro_corte_hz, .45 * fs) / (.5 * fs))
            yf = filtfilt(b, a, np.interp(grid, pts[:, 0], pts[:, 4]), padlen=min(9, len(grid) - 2))
        except Exception:
            return fallback
        v = -np.gradient(yf, grid)
        conc = grid >= self.t_inicio_concentrica
        tope = float(np.min(yf[conc]))
        for i in range(1, len(grid)):
            if (conc[i] and yf[i] <= tope + .75 and v[i - 1] > 0 >= v[i]):
                fraccion = v[i - 1] / (v[i - 1] - v[i])
                return float(grid[i - 1] + fraccion * (grid[i] - grid[i - 1]))
        return fallback

    # --------------------------------------------------------------
    def _cerrar_repeticion(self, t_fin: float) -> Optional[Repeticion]:
        if not self._escala_observada:
            self.descartes.append({"t_inicio_s": self.t_inicio_concentrica,
                                  "t_fin_s": t_fin, "motivo": "escala_no_calibrada"})
            return None
        tope = self.y_tope_empuje if self.y_tope_empuje is not None else self.y_tope
        recorrido_px = abs(tope - self.inicio_fase_y)
        rom_m = recorrido_px * self.escala_fija_m_px
        t_tope_ref = self.t_en_tope_empuje if self.t_en_tope_empuje is not None else self.t_fin_ascenso
        if self._fin_estable is not None:
            t_tope_ref = self._refinar_fin_estable(t_fin, t_tope_ref)
        t_fin_empuje = (min(t_tope_ref, t_fin)
                        if t_tope_ref > self.t_inicio_concentrica
                        else t_fin)
        duracion = max(t_fin_empuje - self.t_inicio_concentrica, 1e-3)

        # No convertir oclusiones largas o saltos crudos en métricas plausibles.
        pts = np.asarray([(p[0], p[4] if len(p) >= 5 else p[2])
                          for p in self.path_rep], dtype=float)
        motivo = None
        limite_gap = max(2.5 / self.fps, self.cfg.gap_max_metricas_s)
        cobertura = 0.0
        gap_max = 0.0
        n_conc = 0
        if len(pts) < 5 or not np.all(np.isfinite(pts)):
            motivo = "muestras_insuficientes"
        elif np.any(np.diff(pts[:, 0]) <= 0):
            motivo = "tiempo_no_monotono"
        else:
            ts = pts[:, 0]
            gaps = np.diff(ts)
            cruza = (ts[:-1] < t_fin_empuje) & (ts[1:] > self.t_inicio_concentrica)
            gap_max = float(np.max(gaps[cruza])) if np.any(cruza) else 0.0
            n_conc = int(np.sum((ts >= self.t_inicio_concentrica) & (ts <= t_fin_empuje)))
            intervalos = np.maximum(0.0, np.minimum(ts[1:], t_fin_empuje)
                                    - np.maximum(ts[:-1], self.t_inicio_concentrica))
            cobertura = float(np.sum(intervalos * np.minimum(1.0, (1.0 / self.fps) / gaps)) / duracion)
            velocidades = np.abs(np.diff(pts[:, 1])) * self.escala_fija_m_px / gaps
            if (ts[0] > self.t_inicio_concentrica + 1e-6
                    or ts[-1] < t_fin_empuje - 1e-6
                    or np.any(gaps[cruza] > limite_gap)):
                motivo = "hueco_seguimiento"
            elif np.any(velocidades[cruza] > self.cfg.vel_max_valida * 1.15):
                motivo = "salto_posicion"
            elif n_conc < 5 or cobertura < self.cfg.cobertura_min_rep:
                motivo = "cobertura_insuficiente"
        if motivo:
            self.descartes.append({"t_inicio_s": self.t_inicio_concentrica,
                                  "t_fin_s": t_fin_empuje, "motivo": motivo})
            return None

        # Nivel 2: Filtrado de Fase Cero Post-Repetición
        v_avg_f0, v_peak_f0, mpv_f0, ts_f0, vs_f0 = self._analizar_cinematica_fase_cero(
            t_inicio_conc=self.t_inicio_concentrica,
            t_fin_empuje=t_fin_empuje,
            rom_m=rom_m,
            duracion=duracion
        )

        ts_eval, vs_eval = ts_f0, vs_f0
        v_avg, v_peak, mpv = v_avg_f0, v_peak_f0, mpv_f0

        if (not all(math.isfinite(z) for z in (v_avg, v_peak, mpv))
                or v_avg <= 0 or mpv <= 0 or v_peak > self.cfg.vel_max_valida
                or ts_f0.size < 2 or vs_f0.size != ts_f0.size):
            self.descartes.append({"t_inicio_s": self.t_inicio_concentrica,
                                  "t_fin_s": t_fin_empuje, "motivo": "cinematica_no_valida"})
            return None
        rom_m = v_avg * duracion
        rom_min_px, _, _ = self._umbrales(self._ultimo_alto_caja)
        if rom_m < rom_min_px * self.escala_fija_m_px:
            self.descartes.append({"t_inicio_s": self.t_inicio_concentrica,
                                  "t_fin_s": t_fin_empuje, "motivo": "rom_insuficiente"})
            return None
        sticking_s = self._calcular_sticking(ts_eval, vs_eval, duracion, t_fin_empuje)
        region = self._calcular_region_estancamiento(ts_eval, vs_eval)
        desv_cm, eficiencia = self._metricas_trayectoria(t_fin_empuje)

        self.reps += 1
        rep = Repeticion(
            rep=self.reps,
            v_avg=round(v_avg, 3),
            v_peak=round(max(v_peak, v_avg), 3),
            mpv=round(mpv, 3),
            rom_cm=round(rom_m * 100.0, 1),
            tiempo_s=round(duracion, 3),
            t_excentrica_s=round(float(self._t_exc_pend), 2),
            t_amortiguacion_s=(round(float(self._t_amort_pend), 3)
                               if self._t_amort_pend is not None else None),
            desv_horizontal_cm=desv_cm,
            eficiencia_barra_pct=eficiencia,
            sticking_s=round(sticking_s, 2),
            sticking_inicio_s=self._sticking_inicio,
            sticking_rom_pct=self._sticking_rom_pct,
            t_inicio_s=round(float(self.t_inicio_rep), 3),
            t_fin_s=round(float(t_fin), 3),
            t_inicio_concentrica_s=round(self.t_inicio_concentrica, 4),
            t_fin_concentrica_s=round(t_fin_empuje, 4),
            cobertura_pct=round(min(cobertura, 1.0) * 100, 1),
            gap_max_s=round(gap_max, 4),
            muestras_concentrica=n_conc,
            **region,
        )
        self._t_exc_pend = 0.0
        self._t_amort_pend = None
        return rep

    # --------------------------------------------------------------
    def _calcular_sticking(self, ts: np.ndarray, vs: np.ndarray,
                           duracion: float, t_fin_empuje: float) -> float:
        self._sticking_inicio = None
        self._sticking_rom_pct = None
        if ts.size < 3 or ts.size != vs.size:
            return 0.0
        # Progreso por desplazamiento; excluir despegue y lockout (10–90% ROM).
        desplazamiento = np.r_[0.0, np.cumsum((vs[1:] + vs[:-1]) * 0.5 * np.diff(ts))]
        if desplazamiento[-1] <= 0:
            return 0.0
        progreso = desplazamiento / desplazamiento[-1]
        lento = (np.abs(vs) < self.cfg.vel_sticking) & (progreso > .1) & (progreso < .9)
        mejor = actual = 0.0
        inicio = 0
        for i in range(1, len(ts)):
            gap = ts[i] - ts[i - 1]
            if 0 < gap <= 2.5 / self.fps and lento[i] and lento[i - 1]:
                if actual == 0:
                    inicio = i - 1
                actual += gap
                if actual > mejor:
                    mejor = actual
                    self._sticking_inicio = round(float(ts[inicio]), 3)
                    self._sticking_rom_pct = round(float(progreso[inicio] * 100), 1)
            else:
                actual = 0.0
        if mejor < .10:
            self._sticking_inicio = self._sticking_rom_pct = None
            return 0.0
        return float(min(mejor, duracion))

    # --------------------------------------------------------------
    def _calcular_region_estancamiento(self, ts: np.ndarray, vs: np.ndarray) -> dict:
        """Pico → valle interior con caída y recuperación; evita confundir frenado final."""
        if ts.size < 5 or ts.size != vs.size:
            return {}
        desplazamiento = np.r_[0., np.cumsum((vs[1:] + vs[:-1]) * .5 * np.diff(ts))]
        if desplazamiento[-1] <= 0:
            return {}
        progreso = desplazamiento / desplazamiento[-1]
        prominencia = max(.05, float(np.max(vs)) * .15)
        picos, _ = find_peaks(vs, prominence=prominencia)
        valles, _ = find_peaks(-vs, prominence=prominencia)
        for valle in valles:
            previos = picos[picos < valle]
            if not previos.size or not .1 < progreso[valle] < .9:
                continue
            pico = int(previos[-1])
            if ts[valle] - ts[pico] < .10 or vs[pico] - vs[valle] < prominencia:
                continue
            return {"sticking_region_s": round(float(ts[valle] - ts[pico]), 3),
                    "sticking_punto_s": round(float(ts[valle]), 3),
                    "sticking_punto_rom_pct": round(float(progreso[valle] * 100), 1),
                    "sticking_velocidad_min": round(float(vs[valle]), 3)}
        return {}

    # --------------------------------------------------------------
    def _metricas_trayectoria(self, t_fin_conc: float) -> tuple:
        pts = [p for p in self.path_rep
               if self.t_inicio_concentrica - 1e-6 <= p[0] <= t_fin_conc + 1e-6]
        if len(pts) < 2:
            return 0.0, 100.0
        xs = np.array([p[1] for p in pts], dtype=float)
        ys = np.array([p[2] for p in pts], dtype=float)

        dx = xs[-1] - xs[0]
        dy = ys[-1] - ys[0]
        longitud_eje = math.hypot(dx, dy)

        if longitud_eje > 1e-4:
            distancias_perp = np.abs((xs - xs[0]) * dy - (ys - ys[0]) * dx) / longitud_eje
            desv_px = float(np.max(distancias_perp))
        else:
            desv_px = float(np.max(np.abs(xs - xs[0])))

        camino = float(np.sum(np.hypot(np.diff(xs), np.diff(ys))))
        vertical = float(abs(ys[-1] - ys[0]))
        eficiencia = (float(np.clip(vertical / camino * 100.0, 0.0, 100.0))
                      if camino > 1e-6 else 100.0)
        return (round(desv_px * self.escala_fija_m_px * 100.0, 1),
                round(eficiencia, 1))

    # --------------------------------------------------------------
    def _calcular_mpv(self, ts: np.ndarray, vs: np.ndarray,
                      fallback: float) -> float:
        if (vs.size < 3 or ts.size != vs.size or not np.all(np.isfinite(vs))
                or not np.all(np.isfinite(ts)) or np.any(np.diff(ts) <= 0)):
            return fallback
        acel = np.gradient(vs, ts)
        # Medir la duración bajo -g entre cruces interpolados, no entre centros
        # de muestras: contar sólo frames acortaba las frenadas a baja cadencia.
        inicio = None
        corte_t = float(ts[-1])
        for i in range(1, len(ts)):
            a0, a1 = acel[i - 1], acel[i]
            if a0 >= -GRAVEDAD and a1 >= -GRAVEDAD:
                inicio = None
                continue
            entrada, salida = float(ts[i - 1]), float(ts[i])
            if (a0 < -GRAVEDAD) != (a1 < -GRAVEDAD):
                cruce = float(ts[i - 1] + (-GRAVEDAD - a0) / (a1 - a0) * (ts[i] - ts[i - 1]))
                if a0 >= -GRAVEDAD:
                    entrada = cruce
                else:
                    salida = cruce
            if inicio is None:
                inicio = entrada
            if salida - inicio >= .040 - 1e-9:
                corte_t = inicio
                break
            if a1 >= -GRAVEDAD:
                inicio = None
        dentro = ts < corte_t
        tp = np.r_[ts[dentro], corte_t]
        vp = np.r_[vs[dentro], np.interp(corte_t, ts, vs)]
        # Las velocidades bajas y pausas pertenecen a la fase: no eliminarlas.
        return float(trapezoid(vp, tp) / (tp[-1] - tp[0])) if len(tp) >= 2 else fallback