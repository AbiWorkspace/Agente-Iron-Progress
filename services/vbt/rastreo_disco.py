# -*- coding: utf-8 -*-
"""
services/vbt/rastreo_disco.py — Rastreador de disco olímpico con YOLO, ByteTrack y anclaje anti-switch.
"""
from __future__ import annotations

import logging
import math
import os
from collections import deque
from typing import Optional, Union

import numpy as np
from ultralytics import YOLO

from services.vbt.configuracion import ConfigVBT, CONFIG, logger, _kwargs_fp16, dispositivo_yolo
from services.vbt.modelos_datos import Deteccion
from services.vbt.utilidades_video import _obtener_modelo_yolo


class RastreadorDisco:
    """Encapsula la detección/tracking del disco y la calibración px->metros."""

    def __init__(self, ruta_o_modelo: Union[str, YOLO], cfg: ConfigVBT = CONFIG):
        self.cfg = cfg
        if isinstance(ruta_o_modelo, str):
            self.modelo = _obtener_modelo_yolo(ruta_o_modelo)
        else:
            self.modelo = ruta_o_modelo
        self.reset()

    def _resetear_tracker_ultralytics(self) -> None:
        """Limpia los filtros de Kalman e IDs de ByteTrack acumulados de videos previos
        cuando el modelo YOLO se obtiene desde la caché global en VRAM."""
        try:
            predictor = getattr(self.modelo, "predictor", None)
            if predictor is not None and getattr(predictor, "trackers", None):
                for tracker in predictor.trackers:
                    tracker.reset()
        except Exception as e:
            logger.debug(f"No se pudo resetear el tracker interno de Ultralytics: {e}")

    def reset(self) -> None:
        """Reinicia el estado interno del rastreador y limpia ByteTrack sin recargar en GPU."""
        self._resetear_tracker_ultralytics()
        self.id_fijado: Optional[int] = None
        self.alto_ema: Optional[float] = None
        self.ultima_pos: Optional[tuple[float, float]] = None
        self.vel_px: tuple[float, float] = (0.0, 0.0)
        self.frames_sin_deteccion: int = 0
        self._altos_semilla: deque = deque(maxlen=self.cfg.frames_semilla_escala)
        self._escala_sembrada: bool = False
        self.ancla_confirmada: bool = False
        self.x_ancla: Optional[float] = None
        self.salio_por_borde: bool = False
        self._fallos_yolo_seguidos: int = 0
        self._aviso_yolo_emitido: bool = False
        # Control anti-switch y consistencia multi-disco
        self.frames_seguidos_id: int = 0
        self.total_frames_trackeados: int = 0
        self.coexisting_ids: dict[int, int] = {}
        self.borde_salida: Optional[str] = None
        self.pos_salida: Optional[tuple[float, float]] = None
        self._frame_count: int = 0
        self._t_actual: Optional[float] = None
        self._t_ultima_deteccion: Optional[float] = None
        self._t_ultimo_frame: Optional[float] = None
        self._id_pendiente: Optional[int] = None
        self._confirmaciones_id = 0

    @property
    def escala_sembrada(self) -> bool:
        """Indica si la escala px->m ya fue fijada mediante la mediana inicial de frames semilla."""
        return self._escala_sembrada

    @property
    def m_por_px_estable(self) -> Optional[float]:
        """Factor de conversión estabilizado (metros por píxel)."""
        if self.alto_ema and self.alto_ema > 0:
            return float(self.cfg.diametro_disco_m / self.alto_ema)
        return None

    # --------------------------------------------------------------
    def _perder(self) -> None:
        """Registra un frame sin detección válida amortiguando la inercia proyectada."""
        self.frames_sin_deteccion += 1
        self.frames_seguidos_id = 0
        factor_freno = 0.50 if self.salio_por_borde else 0.80
        self.vel_px = (self.vel_px[0] * factor_freno, self.vel_px[1] * factor_freno)

    # --------------------------------------------------------------
    def _actualizar_escala(
        self, alto_detectado: float, en_borde: bool = False, demasiado_recortada: bool = False
    ) -> float:
        """Escala px->m estable. Congela actualizaciones si la caja está excesivamente recortada
        o si hay motion blur por velocidad alta."""
        if (en_borde or demasiado_recortada) and self.alto_ema is not None:
            return self.alto_ema

        if not math.isfinite(alto_detectado) or alto_detectado <= 0:
            raise ValueError("El diámetro detectado debe ser positivo y finito")
        if not self._escala_sembrada:
            self._altos_semilla.append(alto_detectado)
            self.alto_ema = float(np.median(self._altos_semilla))
            dispersion = float(np.median(np.abs(np.asarray(self._altos_semilla) - self.alto_ema)))
            if (len(self._altos_semilla) >= self.cfg.frames_semilla_escala
                    and 1.4826 * dispersion / self.alto_ema <= self.cfg.dispersion_max_escala):
                self._escala_sembrada = True
                self.ancla_confirmada = True
                logger.info(
                    f"Escala y ancla fijadas por mediana de {len(self._altos_semilla)} "
                    f"frames: {self.alto_ema:.1f}px = {self.cfg.diametro_disco_m}m"
                )
            return self.alto_ema

        # Una sola escala física por serie: el tamaño de la caja no es movimiento.
        return self.alto_ema

    # --------------------------------------------------------------
    def _compensar_caja_borde(
        self, caja: np.ndarray, ancho_img: int, alto_img: int
    ) -> tuple[float, float, float, bool, bool, Optional[str]]:
        """Reconstruye el centro real (cx, cy) y el diámetro estimado ANTES de evaluar
        el tracking cuando el disco se sale parcialmente por los bordes del encuadre."""
        x_min, y_min, x_max, y_max = map(float, caja)
        ancho_c = max(0.0, x_max - x_min)
        alto_c = max(0.0, y_max - y_min)
        cx = (x_min + x_max) / 2.0
        cy = (y_min + y_max) / 2.0

        m = self.cfg.margen_borde_px
        toca_arr = y_min <= m
        toca_aba = y_max >= (alto_img - m)
        toca_izq = x_min <= m
        toca_der = x_max >= (ancho_img - m)
        en_borde = toca_arr or toca_aba or toca_izq or toca_der

        lado_borde = None
        if toca_der:
            lado_borde = "der"
        elif toca_izq:
            lado_borde = "izq"
        elif toca_aba:
            lado_borde = "aba"
        elif toca_arr:
            lado_borde = "arr"

        if (toca_arr or toca_aba) and not (toca_izq or toca_der):
            tam_ef = ancho_c
        elif (toca_izq or toca_der) and not (toca_arr or toca_aba):
            tam_ef = alto_c
        else:
            tam_ef = max(ancho_c, alto_c)

        demasiado_recortada = False
        if self.alto_ema is not None and self.alto_ema > 0 and en_borde:
            radio = self.alto_ema / 2.0
            min_dim = min(ancho_c, alto_c)
            if min_dim < self.alto_ema * self.cfg.frac_min_visible_borde:
                demasiado_recortada = True

            if toca_arr and not toca_aba and alto_c < self.alto_ema * 0.94:
                cy = y_max - radio
            elif toca_aba and not toca_arr and alto_c < self.alto_ema * 0.94:
                cy = y_min + radio

            if toca_izq and not toca_der and ancho_c < self.alto_ema * 0.94:
                cx = x_max - radio
            elif toca_der and not toca_izq and ancho_c < self.alto_ema * 0.94:
                cx = x_min + radio

            tam_ef = max(tam_ef, self.alto_ema if not demasiado_recortada else tam_ef)

        return float(cx), float(cy), float(tam_ef), en_borde, demasiado_recortada, lado_borde

    # --------------------------------------------------------------
    def _es_candidato_fisicamente_valido(
        self, cx: float, cy: float, tam_ef: float, en_borde: bool, demasiado_recortada: bool,
        ancho_img: int = 1920, alto_img: int = 1080
    ) -> bool:
        """Verifica que la caja candidata no sea un salto a otro disco del gimnasio."""
        if not all(math.isfinite(z) for z in (cx, cy, tam_ef)) or demasiado_recortada or tam_ef <= 0:
            return False

        if self.x_ancla is not None:
            max_dx = (
                self.alto_ema * (self.cfg.max_desvio_x_frac * 1.40)
                if (self.alto_ema and self.alto_ema > 0)
                else max(70.0, ancho_img * 0.25)
            )
            if abs(cx - self.x_ancla) > max_dx:
                return False

        if self.ultima_pos is None or self.alto_ema is None or self.alto_ema <= 0:
            return True

        if self._t_actual is not None and self._t_ultima_deteccion is not None:
            dt = self._t_actual - self._t_ultima_deteccion
            escala = self.cfg.diametro_disco_m / self.alto_ema
            distancia_m = math.hypot(cx - self.ultima_pos[0], cy - self.ultima_pos[1]) * escala
            if dt <= 0 or distancia_m > self.cfg.vel_max_valida * dt + 2.0 * escala:
                return False

        err_tam = abs(tam_ef - self.alto_ema) / self.alto_ema
        if not en_borde and err_tam > self.cfg.salto_max_escala:
            return False

        dx_ult = abs(cx - self.ultima_pos[0])
        max_dx_ult = self.alto_ema * self.cfg.max_desvio_x_frac
        if dx_ult > max_dx_ult:
            return False

        if self.salio_por_borde and self.frames_sin_deteccion > 0:
            if self.borde_salida == "der" and cx < ancho_img * 0.50:
                return False
            if self.borde_salida == "izq" and cx > ancho_img * 0.50:
                return False
            if self.borde_salida == "arr" and cy > alto_img * 0.50:
                return False
            if self.borde_salida == "aba" and cy < alto_img * 0.50:
                return False

            ref_pos = self.pos_salida if self.pos_salida is not None else self.ultima_pos
            dy_borde = abs(cy - ref_pos[1])
            if dy_borde > self.alto_ema * 1.25:
                return False

        dt_frames = max(1, self.frames_sin_deteccion + 1)
        salto_max_px = self.alto_ema * self.cfg.max_salto_frame_frac * min(dt_frames, 4)
        if not self.salio_por_borde:
            dist_real = math.hypot(cx - self.ultima_pos[0], cy - self.ultima_pos[1])
            if dist_real > salto_max_px:
                return False

        return True

    # --------------------------------------------------------------
    def procesar(self, frame: np.ndarray, t: Optional[float] = None) -> Optional[Deteccion]:
        if t is not None:
            if not math.isfinite(t) or (self._t_ultimo_frame is not None and t <= self._t_ultimo_frame):
                return None
            self._t_ultimo_frame = float(t)
        self._t_actual = t
        alto_img, ancho_img = frame.shape[:2]
        self._frame_count += 1

        ruta_tracker = os.path.join(os.path.dirname(__file__), "vbt_bytetrack.yaml")
        if not os.path.exists(ruta_tracker):
            ruta_tracker = os.path.join(os.path.dirname(os.path.dirname(__file__)), "vbt_bytetrack.yaml")

        try:
            pred = self.modelo.track(
                frame,
                persist=True,
                tracker=ruta_tracker,
                **_kwargs_fp16(self.modelo.track),
                agnostic_nms=True,
                conf=self.cfg.conf_deteccion,
                iou=self.cfg.iou_nms,
                max_det=self.cfg.max_detecciones,
                imgsz=self.cfg.imgsz,
                device=dispositivo_yolo(),
                verbose=False,
            )
        except Exception as e:
            # La confirmación exige observaciones consecutivas, también cuando
            # hay fallos de inferencia entre dos candidatos con el mismo ID.
            self._id_pendiente = None
            self._confirmaciones_id = 0
            self._fallos_yolo_seguidos += 1
            if self._fallos_yolo_seguidos >= 15 and not self._aviso_yolo_emitido:
                self._aviso_yolo_emitido = True
                logger.error(
                    f"YOLO lleva {self._fallos_yolo_seguidos} frames fallando seguidos; "
                    f"no habrá análisis VBT. Último error: {e}"
                )
            else:
                logger.debug(f"YOLO track falló en este frame: {e}")
            self._perder()
            return None
        self._fallos_yolo_seguidos = 0

        if not pred or pred[0].boxes is None or pred[0].boxes.id is None:
            self._id_pendiente = None
            self._confirmaciones_id = 0
            self._perder()
            return None

        cajas = pred[0].boxes.xyxy.cpu().numpy()
        ids = pred[0].boxes.id.cpu().numpy()  # validar finitud antes de convertir a int

        seleccion = self._seleccionar_caja(cajas, ids, ancho_img, alto_img)
        if seleccion is None:
            self._perder()
            return None

        caja, cx, cy, alto_detectado, en_borde, rec_extremo, lado_borde = seleccion
        x_min, y_min, x_max, y_max = caja

        alto_estable = self._actualizar_escala(alto_detectado, en_borde=en_borde, demasiado_recortada=rec_extremo)
        m_por_px = self.cfg.diametro_disco_m / alto_estable

        self.frames_seguidos_id += 1
        self.total_frames_trackeados += 1
        if self.frames_seguidos_id >= 8 or self.total_frames_trackeados >= 12:
            if not self.ancla_confirmada:
                self.ancla_confirmada = True
                logger.info(
                    f"Ancla de serie confirmada tras {self.total_frames_trackeados} frames de tracking."
                )

        if self.ultima_pos is not None:
            dt_f = max(1, self.frames_sin_deteccion + 1)
            v_inst_px = ((cx - self.ultima_pos[0]) / dt_f, (cy - self.ultima_pos[1]) / dt_f)
            self.vel_px = (
                self.vel_px[0] * 0.4 + v_inst_px[0] * 0.6,
                self.vel_px[1] * 0.4 + v_inst_px[1] * 0.6,
            )
        else:
            self.vel_px = (0.0, 0.0)

        self.x_ancla = float(cx) if self.x_ancla is None else (self.x_ancla * 0.92 + cx * 0.08)
        self.ultima_pos = (cx, cy)
        self._t_ultima_deteccion = t
        self.salio_por_borde = en_borde
        if en_borde:
            self.borde_salida = lado_borde
            self.pos_salida = (cx, cy)
        else:
            self.borde_salida = None
            self.pos_salida = None

        self.frames_sin_deteccion = 0

        return Deteccion(
            float(cx), float(cy), float(x_min), float(y_min), float(x_max), float(y_max), alto_estable, m_por_px,
            valida_metricas=not en_borde, escala_calibrada=self.escala_sembrada,
        )

    # --------------------------------------------------------------
    def _seleccionar_caja(
        self, cajas: np.ndarray, ids: np.ndarray, ancho_img: int, alto_img: int
    ) -> Optional[tuple[np.ndarray, float, float, float, bool, bool, Optional[str]]]:
        if len(cajas) == 0:
            self._id_pendiente = None
            self._confirmaciones_id = 0
            return None

        candidatos = []
        for idx, (caja, id_c) in enumerate(zip(cajas, ids)):
            if (not np.all(np.isfinite(caja)) or caja[2] <= caja[0]
                    or caja[3] <= caja[1] or not np.isfinite(id_c)):
                continue
            cx, cy, tam_ef, en_borde, rec_extremo, lado_borde = self._compensar_caja_borde(
                caja, ancho_img, alto_img
            )
            candidatos.append((idx, int(id_c), caja, cx, cy, tam_ef, en_borde, rec_extremo, lado_borde))

        if self.id_fijado is not None and self.id_fijado in ids:
            for other_id in ids[np.isfinite(ids)]:
                if other_id != self.id_fijado:
                    self.coexisting_ids[int(other_id)] = self._frame_count

        # 1) ID fijado sigue presente
        if self.id_fijado is not None:
            for idx, id_c, caja, cx, cy, tam_ef, en_borde, rec_extremo, lado_borde in candidatos:
                if id_c == self.id_fijado:
                    if self._es_candidato_fisicamente_valido(
                        cx, cy, tam_ef, en_borde, rec_extremo, ancho_img, alto_img
                    ):
                        self._id_pendiente = None
                        self._confirmaciones_id = 0
                        return caja, cx, cy, tam_ef, en_borde, rec_extremo, lado_borde
                    else:
                        logger.debug(
                            f"Rechazado salto irracional en mismo ID {id_c} "
                            f"hacia ({cx}, {cy}) desde {self.ultima_pos}"
                        )
                    break

        # 2) Re-enganche cinemático dentro del pasillo vertical del disco
        if self.id_fijado is not None and self.ultima_pos is not None:
            if self.salio_por_borde:
                pos_predicha = (float(self.ultima_pos[0]), float(self.ultima_pos[1]))
            else:
                amort = 0.75 ** min(self.frames_sin_deteccion, 8)
                pos_predicha = (
                    self.ultima_pos[0] + self.vel_px[0] * min(self.frames_sin_deteccion + 1, 4) * amort,
                    self.ultima_pos[1] + self.vel_px[1] * min(self.frames_sin_deteccion + 1, 4) * amort,
                )

            base_r = (
                self.alto_ema * self.cfg.factor_reenganche
                if self.alto_ema
                else alto_img * 0.12
            )
            factor_crec = min(
                1.0 + self.frames_sin_deteccion * self.cfg.crecimiento_radio_por_frame,
                self.cfg.factor_radio_max_tope,
            )
            radio_max = base_r * factor_crec

            mejor_cand = None
            mejor_score = float("inf")
            segundo_score = float("inf")

            for idx, id_c, caja, cx, cy, tam_ef, en_borde, rec_extremo, lado_borde in candidatos:
                if not self._es_candidato_fisicamente_valido(
                    cx, cy, tam_ef, en_borde, rec_extremo, ancho_img, alto_img
                ):
                    continue

                if id_c != self.id_fijado:
                    if id_c in self.coexisting_ids:
                        continue

                dx = cx - pos_predicha[0]
                dy = cy - pos_predicha[1]
                dist_euclidea = math.hypot(dx, dy)
                dist_anisotropica = math.hypot(dx * 2.2, dy)

                if dist_euclidea <= radio_max:
                    if self.alto_ema and self.alto_ema > 0:
                        err_tam = abs(tam_ef - self.alto_ema) / self.alto_ema
                        dist_anisotropica *= (1.0 + 2.5 * err_tam)
                    if dist_anisotropica < mejor_score:
                        segundo_score = mejor_score
                        mejor_score = dist_anisotropica
                        mejor_cand = (id_c, caja, cx, cy, tam_ef, en_borde, rec_extremo, lado_borde, dist_euclidea)
                    else:
                        segundo_score = min(segundo_score, dist_anisotropica)

            if mejor_cand is not None:
                id_c, caja, cx, cy, tam_ef, en_borde, rec_extremo, lado_borde, dist_e = mejor_cand
                if id_c != self.id_fijado:
                    # No elegir arbitrariamente entre dos candidatos casi equivalentes.
                    if segundo_score - mejor_score < max(2.0, (self.alto_ema or 1.0) * 0.1):
                        self._id_pendiente = None
                        self._confirmaciones_id = 0
                        return None
                    self._confirmaciones_id = self._confirmaciones_id + 1 if self._id_pendiente == id_c else 1
                    self._id_pendiente = id_c
                    if self._confirmaciones_id < self.cfg.frames_confirmar_reenganche:
                        return None
                    if not self.escala_sembrada:
                        self._altos_semilla.clear()
                    logger.info(
                        f"Re-enganche cinemático seguro a ID {id_c} "
                        f"(dist {dist_e:.0f}px, radio máx {radio_max:.0f}px)"
                    )
                self.id_fijado = id_c
                self._id_pendiente = None
                self._confirmaciones_id = 0
                return caja, cx, cy, tam_ef, en_borde, rec_extremo, lado_borde

            self._id_pendiente = None
            self._confirmaciones_id = 0
            if self.ancla_confirmada or self.frames_sin_deteccion < self.cfg.frames_para_soltar_id:
                return None

            logger.info(
                f"Disco perdido {self.frames_sin_deteccion} frames durante setup inicial: "
                f"se libera el ID para re-fijar."
            )
            self.id_fijado = None
            self.ultima_pos = None
            self.vel_px = (0.0, 0.0)
            self.alto_ema = None
            self.x_ancla = None
            self._altos_semilla.clear()

        # 3) Fijación inicial por puntuación (setup)
        linea_suelo = alto_img * self.cfg.frac_linea_suelo
        mejor_tuple = None
        mejor_score = 0.0
        for idx, id_c, caja, cx, cy, tam_ef, en_borde, rec_extremo, lado_borde in candidatos:
            if rec_extremo or en_borde:
                continue

            if self.x_ancla is not None:
                max_dx = (
                    self.alto_ema * (self.cfg.max_desvio_x_frac * 1.5)
                    if (self.alto_ema and self.alto_ema > 0)
                    else ancho_img * 0.30
                )
                if abs(cx - self.x_ancla) > max_dx:
                    continue

            area = float((caja[2] - caja[0]) * (caja[3] - caja[1]))
            if area <= 0:
                continue
            score = area * (self.cfg.penalizacion_suelo if cy >= linea_suelo else 1.0)
            if en_borde:
                score *= 0.5
            if score > mejor_score:
                mejor_score = score
                mejor_tuple = (id_c, caja, cx, cy, tam_ef, en_borde, rec_extremo, lado_borde)

        if mejor_tuple is not None:
            id_c, caja, cx, cy, tam_ef, en_borde, rec_extremo, lado_borde = mejor_tuple
            self.id_fijado = id_c
            return caja, cx, cy, tam_ef, en_borde, rec_extremo, lado_borde
        return None
