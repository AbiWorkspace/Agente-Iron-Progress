# -*- coding: utf-8 -*-
"""
services/vbt/modelos_datos.py — Estructuras y clases de datos para detecciones y repeticiones VBT.
"""
from __future__ import annotations

from dataclasses import dataclass, asdict
from typing import Optional


@dataclass
class Deteccion:
    cx: float
    cy: float
    x_min: float
    y_min: float
    x_max: float
    y_max: float
    alto_caja: float          # ya suavizado con EMA
    m_por_px: float
    valida_metricas: bool = True   # False si el centro fue reconstruido en un borde
    escala_calibrada: bool = True


@dataclass
class Repeticion:
    rep: int
    v_avg: float                    # VCM: media de la fase concéntrica real
    v_peak: float                   # pico de la señal filtrada de fase cero
    mpv: float                      # Mean Propulsive Velocity (corte a < -g)
    rom_cm: float                   # desplazamiento vertical de la concéntrica
    tiempo_s: float                 # duración de la fase concéntrica
    # --- v3: análisis temporal de fases ---
    t_excentrica_s: float = 0.0     # duración de la bajada
    t_amortiguacion_s: Optional[float] = None  # transición isométrica (None si la rep arrancó desde abajo, sin fondo)
    # --- v3: bar path ---
    desv_horizontal_cm: float = 0.0     # deriva lateral máx. en la concéntrica
    eficiencia_barra_pct: float = 100.0  # recorrido vertical / camino real
    # --- v3: ventana temporal de la rep (para cortar clips / cruzar con pose)
    t_inicio_s: float = 0.0
    t_fin_s: float = 0.0
    vl_pct: Optional[float] = 0.0   # pérdida vs mejor rep comparable observada hasta aquí
    sticking_s: float = 0.0         # mayor intervalo continuo con la barra casi parada a media subida (grind real, no ruido)
    sticking_inicio_s: Optional[float] = None
    sticking_rom_pct: Optional[float] = None
    # --- v3: cinemática articular (solo si hay modelo de pose) ---
    angulo_rodilla_min: Optional[float] = None      # grados (profundidad)
    angulo_cadera_min: Optional[float] = None       # grados
    vel_angular_rodilla_max: Optional[float] = None  # grados/s en la subida
    t_inicio_concentrica_s: Optional[float] = None
    t_fin_concentrica_s: Optional[float] = None
    cobertura_pct: float = 100.0
    gap_max_s: float = 0.0
    muestras_concentrica: int = 0
    comparable_vl: bool = True
    # Región de desaceleración pico-valle; distinta de una pausa casi inmóvil.
    sticking_region_s: float = 0.0
    sticking_punto_s: Optional[float] = None
    sticking_punto_rom_pct: Optional[float] = None
    sticking_velocidad_min: Optional[float] = None

    def a_dict(self) -> dict:
        return asdict(self)
