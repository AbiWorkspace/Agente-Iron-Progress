"""Pruebas CPU de señales conocidas y cajas falsas; no descargan pesos ni abren videos.

El paquete público carga OpenCV/Torch al importarse. Este cargador aislado evita
esa fachada; se ejecutan los módulos reales y sólo se simula el adaptador YOLO.
"""
import importlib.util
import sys
import types
from pathlib import Path
from dataclasses import replace

import numpy as np
import pytest
from scipy.integrate import trapezoid


def cargar_modulos():
    ruta = Path(__file__).resolve().parents[1] / "services" / "vbt"
    paquete = types.ModuleType("services.vbt")
    paquete.__path__ = [str(ruta)]
    yolo = types.ModuleType("ultralytics")
    yolo.YOLO = type("YOLO", (), {})
    util = types.ModuleType("services.vbt.utilidades_video")
    util._obtener_modelo_yolo = lambda _: None
    modulos = {}
    nombres = ("configuracion", "modelos_datos", "perfiles_biomecanicos",
               "rastreo_disco", "cinematica_pose", "maquina_estados", "analisis_reportes")
    sustitutos = {"services.vbt": paquete, "ultralytics": yolo,
                  "services.vbt.utilidades_video": util}
    claves = list(sustitutos) + ["services.vbt." + n for n in nombres]
    originales = {k: sys.modules.get(k) for k in claves}
    sys.modules.update(sustitutos)
    try:
        for nombre in ("configuracion", "modelos_datos", "perfiles_biomecanicos",
                       "rastreo_disco", "cinematica_pose", "maquina_estados", "analisis_reportes"):
            clave = "services.vbt." + nombre
            spec = importlib.util.spec_from_file_location(clave, ruta / (nombre + ".py"))
            modulo = importlib.util.module_from_spec(spec)
            sys.modules[clave] = modulo
            spec.loader.exec_module(modulo)
            modulos[nombre] = modulo
    finally:
        for clave, original in originales.items():
            if original is None:
                sys.modules.pop(clave, None)
            else:
                sys.modules[clave] = original
    return modulos


M = cargar_modulos()
CFG = M["configuracion"].CONFIG
Maquina = M["maquina_estados"].MaquinaEstadosRep
Estimador = M["cinematica_pose"].EstimadorCinematica
Tracker = M["rastreo_disco"].RastreadorDisco
Rep = M["modelos_datos"].Repeticion
perfiles = M["perfiles_biomecanicos"]


def trayectoria(fps=60, duracion=1.0, ruido=0.0, irregular=False):
    """Subida de 45 cm con velocidad senoidal; reposo antes y después."""
    rng = np.random.default_rng(39)
    ts = np.arange(0, duracion + 1 + .1 / fps, 1 / fps)
    if irregular:
        ts[1:-1] += rng.uniform(-.15 / fps, .15 / fps, len(ts) - 2)
    u = np.clip((ts - .5) / duracion, 0, 1)
    ys = 500 - 50 * (1 - np.cos(np.pi * u))
    vs = .45 * np.pi / (2 * duracion) * np.sin(np.pi * u)
    return ts, ys + rng.normal(0, ruido, len(ts)), vs


def maquina_con_path(fps=60, ruido=0.0, irregular=False, duracion=1.):
    ts, ys, vs = trayectoria(fps, duracion, ruido, irregular)
    m = Maquina(CFG, fps)
    m.sincronizar_escala(.0045, fijar=True)
    m.t_inicio_concentrica = m.t_inicio_rep = .5
    m.t_en_tope_empuje = .5 + duracion
    m.inicio_fase_y = 500.
    m.y_tope = m.y_tope_empuje = 400.
    m._ultimo_alto_caja = 100.
    m.path_rep = [(t, 200., y, v, y) for t, y, v in zip(ts, ys, vs)]
    return m


@pytest.mark.parametrize("fps", [24, 30, 60, 120])
@pytest.mark.parametrize("ruido,irregular", [(0., False), (.35, True)])
def test_metricas_con_verdad_analitica(fps, ruido, irregular):
    m = maquina_con_path(fps, ruido, irregular)
    rep = m._cerrar_repeticion(1.8)
    assert rep is not None, m.descartes
    assert rep.v_avg == pytest.approx(.45, abs=.015)
    assert rep.v_peak == pytest.approx(.45 * np.pi / 2, abs=.05)
    assert rep.mpv == pytest.approx(rep.v_avg, abs=.01)
    assert rep.rom_cm == pytest.approx(45., abs=1.5)
    assert rep.rom_cm / 100 / rep.tiempo_s == pytest.approx(rep.v_avg, abs=.0015)


@pytest.mark.parametrize("fallo", ["hueco", "dispersa", "salto", "tiempo"])
def test_descarta_senal_no_observable(fallo):
    m = maquina_con_path()
    if fallo == "hueco":
        m.path_rep = [p for p in m.path_rep if not .8 < p[0] < 1.1]
    elif fallo == "dispersa":
        m.path_rep = m.path_rep[::2]
    elif fallo == "salto":
        p = list(m.path_rep[50]); p[4] += 40
        m.path_rep[50] = tuple(p)
    else:
        m.path_rep[40] = m.path_rep[39]
    assert m._cerrar_repeticion(1.8) is None
    assert m.reps == 0
    assert m.descartes


def test_pausa_no_divide_repeticion():
    m = Maquina(CFG, 60)
    # Subida, pausa interior de 1.8 s, segunda subida, lockout, descenso.
    ts = np.arange(0, 6, 1 / 60)
    ys = np.interp(ts, [0, .5, 1.5, 3.3, 4.3, 5., 5.6], [500, 500, 450, 450, 400, 400, 500])
    vs = -np.gradient(ys, ts) * .0045
    reps = []
    for t, y, v in zip(ts, ys, vs):
        r = m.actualizar(t, 200, y, v, 100, .0045, y_raw=y)
        if r:
            reps.append(r)
        if 1.7 < t < 3.2:
            assert m.reps == 0
    assert len(reps) == 1, m.descartes
    assert reps[0].tiempo_s == pytest.approx(3.8, abs=.1)
    assert reps[0].sticking_s > 1.5
    assert reps[0].v_avg < .14


def test_fin_video_en_movimiento_no_es_rep_completa():
    m = Maquina(CFG, 60)
    ts, ys, vs = trayectoria()
    for t, y, v in zip(ts, ys, vs):
        if t > 1.1:
            break
        m.actualizar(t, 200., y, v, 100., .0045, y_raw=y)
    assert m.cerrar_por_inactividad(1.1) is None
    assert m.descartes[-1]["motivo"] == "final_no_observado"


def test_hueco_requiere_nuevo_reposo():
    m = Maquina(CFG, 60)
    for t in np.arange(0, 1., 1 / 60):
        y = 500 - max(0, t - .3) * 100
        m.actualizar(t, 200., y, .45 if t > .3 else 0., 100., .0045)
    m.actualizar(1.5, 200., 380., .45, 100., .0045)
    assert m.estado == "calibrando"
    assert m._requiere_reposo
    assert m.descartes[-1]["motivo"] == "hueco_seguimiento"


def test_estimador_tiempos_irregulares_y_rechazo():
    e = Estimador(CFG, 60)
    rng = np.random.default_rng(7)
    ts = np.cumsum(rng.uniform(.014, .019, 80))
    for t in ts:
        _, y, v = e.actualizar(t, 500 - 100 * t, .0045)
    assert v == pytest.approx(.45, abs=1e-6)
    assert y == pytest.approx(500 - 100 * ts[-1], abs=1e-6)
    e.actualizar(ts[-1] + .016, y - 200, .0045)
    assert not e.muestra_aceptada
    e.actualizar(ts[-1], y, .0045)
    assert not e.muestra_aceptada
    e.actualizar(ts[-1] + .032, 500 - 100 * (ts[-1] + .032), .0045)
    assert e.muestra_aceptada


def test_mpv_frenado_y_media_con_pausas():
    m = Maquina(CFG, 100)
    ts = np.arange(0, .611, .01)
    vs = np.interp(ts, [0, .1, .3, .36, .61], [0, 1, 1, 0, 0])
    media = float(trapezoid(vs, ts) / ts[-1])
    mpv = m._calcular_mpv(ts, vs, media)
    assert .80 < mpv < .86
    assert mpv > media
    assert m._calcular_mpv(np.array([0., 1., 2., 3.]), np.array([1., 0., 0., 1.]), 99.) == pytest.approx(1 / 3)


def test_region_estancamiento_excluye_frenado_final():
    m = Maquina(CFG, 60)
    ts = np.linspace(0, 2, 121)
    vs = np.interp(ts, [0, .3, .8, 1.4, 2], [0, .6, .15, .7, 0])
    region = m._calcular_region_estancamiento(ts, vs)
    assert region["sticking_punto_s"] == pytest.approx(.8)
    assert region["sticking_region_s"] == pytest.approx(.5)
    assert not m._calcular_region_estancamiento(ts, np.sin(np.pi * ts / 2))


def test_escala_inmutable_y_semilla_dispersa():
    tracker = Tracker(object())
    for tam in [100, 140] * 6:
        tracker._actualizar_escala(tam)
    assert not tracker.escala_sembrada
    for tam in [100.] * 12:
        tracker._actualizar_escala(tam)
    assert tracker.escala_sembrada
    antes = tracker.m_por_px_estable
    for _ in range(50):
        tracker._actualizar_escala(110.)
    assert tracker.m_por_px_estable == antes


def tracker_fijado():
    r = Tracker(object())
    r.id_fijado = 1
    r.alto_ema = 100.
    r.ultima_pos = (300., 400.)
    r.x_ancla = 300.
    r.ancla_confirmada = True
    return r


def test_reenganche_confirmado_y_ambiguo():
    r = tracker_fijado()
    caja = np.array([[250., 350., 350., 450.]])
    for _ in range(CFG.frames_confirmar_reenganche - 1):
        assert r._seleccionar_caja(caja, np.array([2]), 1000, 1000) is None
    assert r.id_fijado == 1
    assert r._seleccionar_caja(caja, np.array([2]), 1000, 1000) is not None
    assert r.id_fijado == 2
    r = tracker_fijado()
    for _ in range(5):
        assert r._seleccionar_caja(np.vstack([caja, caja + [1, 0, 1, 0]]), np.array([2, 3]), 1000, 1000) is None
    assert r.id_fijado == 1


def test_coexistencia_y_mismo_id_no_anulan_fisica():
    r = tracker_fijado()
    r.coexisting_ids[2] = 1
    r._frame_count = 500
    assert r._seleccionar_caja(np.array([[250., 350., 350., 450.]]), np.array([2]), 1000, 1000) is None
    r._t_actual, r._t_ultima_deteccion = 1.01, 1.
    assert not r._es_candidato_fisicamente_valido(300., 450., 100., False, False)


def rep(i, v, rom=45):
    return Rep(i, v, v * 1.4, v, rom, rom / 100 / v)


def test_vl_causal_rom_y_volumen():
    registro = [rep(1, .5), rep(2, .8), rep(3, .64), rep(4, 1.0, 20), rep(5, .56)]
    perfiles._recalcular_vl_por_rep(registro[:2])
    assert registro[0].vl_pct == 0
    perfiles._recalcular_vl_por_rep(registro)
    assert [r.vl_pct for r in registro] == [0., 0., 20., None, 30.]
    assert perfiles.calcular_velocity_loss(registro) == 30.
    assert perfiles.calcular_velocity_loss(registro[:4]) is None
    control = perfiles.resumir_control_intraserie(registro, 100)
    assert control["rep_umbral"] == 3
    assert control["reps_despues_umbral"] == 2
    assert control["tonelaje_kg"] == 500
    assert control["reps_comparables"] == 4
    alterno = perfiles.resumir_control_intraserie(registro, cfg=replace(CFG, umbral_vl_control_pct=25))
    assert alterno["rep_umbral"] == 5


def test_reportes_admiten_vl_no_comparable():
    registro = [rep(1, .5), rep(2, .8, 20)]
    a = M["analisis_reportes"]
    perfil = perfiles.obtener_perfil_ejercicio("Sentadilla")
    resultado = a.analizar_serie(registro, perfil)
    assert resultado["vl_pct"] is None
    assert resultado["cortes_vl"]["vl20"] is None
    assert a._construir_reporte_whatsapp("Sentadilla", registro, resultado, None)
    assert a._construir_reporte_tecnico("Sentadilla", registro, resultado, None)


@pytest.mark.parametrize("fps", [24, 30, 60, 120])
def test_pipeline_estimador_y_segmentacion(fps):
    e, m = Estimador(CFG, fps), Maquina(CFG, fps)
    ts = np.arange(0., 6.5, 1 / fps)
    # Dos ciclos completos desde arriba con fondo y subida sinusoidal.
    u = np.clip(ts - .5, 0., 4.)
    ys = 400 + 50 * (1 - np.cos(np.pi * u))
    rng = np.random.default_rng(17)
    ys += rng.normal(0., .15, len(ts))
    reps = []
    for t, y in zip(ts, ys):
        t_eval, y_suave, v = e.actualizar(t, y, .0045)
        if e.muestra_aceptada:
            r = m.actualizar(t_eval, 200., y_suave, v, 100., .0045, y_raw=y)
            if r:
                reps.append(r)
    ultima = m.cerrar_por_inactividad(ts[-1])
    if ultima:
        reps.append(ultima)
    assert len(reps) == 2, m.descartes
    for r in reps:
        assert r.rom_cm == pytest.approx(45., abs=2.)
        assert r.tiempo_s == pytest.approx(1., abs=.12)
        assert r.v_avg == pytest.approx(.45, abs=.05)
        assert r.v_peak == pytest.approx(.707, abs=.06)


def test_tracking_cajas_invalidas_y_borde():
    r = tracker_fijado()
    assert r._seleccionar_caja(np.array([[0., 0., float("nan"), 100.]]), np.array([1]), 1000, 1000) is None
    assert r._seleccionar_caja(np.array([[250., 350., 350., 450.]]), np.array([float("nan")]), 1000, 1000) is None
    _, cy, _, borde, extremo, _ = r._compensar_caja_borde(np.array([250., 0., 350., 60.]), 1000, 1000)
    assert cy == 10.
    assert borde and not extremo


def test_escala_incompleta_y_posicion_reconstruida_invalidan():
    for campo in ("escala_calibrada", "muestra_valida"):
        m = Maquina(CFG, 60)
        ts, ys, vs = trayectoria()
        for t, y, v in zip(ts, ys, vs):
            if t > 1.1:
                break
            m.actualizar(t, 200., y, v, 100., .0045)
        m.actualizar(1.12, 200., 450., .5, 100., .0045, **{campo: False})
        assert m._requiere_reposo
        assert m.descartes


def test_vl_entrada_no_finita_y_baja_cobertura():
    registro = [rep(1, float("nan")), rep(2, .8), rep(3, 1.2), rep(4, .64)]
    registro[2].cobertura_pct = 40.
    perfiles._recalcular_vl_por_rep(registro)
    assert [r.vl_pct for r in registro] == [None, 0., None, 20.]


@pytest.mark.parametrize("pausa", [0., 1.0])
def test_fondo_con_pausa_separa_concentrica(pausa):
    e, m = Estimador(CFG, 60), Maquina(CFG, 60)
    ts = np.arange(0, 4.5 + pausa, 1 / 60)
    u_baja = np.clip(ts - .5, 0., 1.)
    u_sube = np.clip(ts - 1.5 - pausa, 0., 1.)
    ys = 400 + 50 * (1 - np.cos(np.pi * u_baja)) - 50 * (1 - np.cos(np.pi * u_sube))
    ys += np.random.default_rng(18).normal(0., .15, len(ts))
    for t, y in zip(ts, ys):
        t_eval, suave, v = e.actualizar(t, y, .0045)
        m.actualizar(t_eval, 200., suave, v, 100., .0045, y_raw=y)
    rep_final = m.cerrar_por_inactividad(ts[-1])
    assert rep_final is not None, m.descartes
    assert rep_final.tiempo_s == pytest.approx(1., abs=.12)
    if pausa:
        assert rep_final.t_amortiguacion_s == pytest.approx(pausa, abs=.15)


def test_fallo_filtro_no_publica_pico_crudo(monkeypatch):
    def fallar(*args, **kwargs):
        raise ValueError("filtro no disponible")
    monkeypatch.setattr(M["maquina_estados"], "filtfilt", fallar)
    m = maquina_con_path()
    assert m._cerrar_repeticion(1.8) is None
    assert m.descartes[-1]["motivo"] == "cinematica_no_valida"


@pytest.mark.parametrize("valor", [float("nan"), float("inf"), -1., 0.])
def test_rechaza_escala_invalida(valor):
    m = Maquina(CFG, 60)
    m.actualizar(0., 200., 400., 0., 100., valor)
    assert m._ultimo_t is None


def test_tracker_procesar_propaga_calidad_y_tiempo():
    class Tensor:
        def __init__(self, datos):
            self.datos = np.array(datos)
        def cpu(self):
            return self
        def numpy(self):
            return self.datos
    class Modelo:
        caja = [250., 350., 350., 450.]
        def track(self, *args, **kwargs):
            return [types.SimpleNamespace(boxes=types.SimpleNamespace(
                xyxy=Tensor([self.caja]), id=Tensor([1])))]
    modelo = Modelo()
    r = Tracker(modelo)
    frame = np.zeros((1000, 1000, 3), dtype=np.uint8)
    for i in range(12):
        det = r.procesar(frame, t=i / 60)
        assert det is not None
        if i == 0:
            assert not det.escala_calibrada
    assert det.escala_calibrada and det.valida_metricas
    assert r.procesar(frame, t=11 / 60) is None
    # El mismo ID no legitima un salto imposible en un frame.
    modelo.caja = [250., 150., 350., 250.]
    assert r.procesar(frame, t=12 / 60) is None


def test_fin_video_sin_detecciones_no_cierra_rep():
    m = Maquina(CFG, 60)
    ts, ys, vs = trayectoria()
    for t, y, v in zip(ts, ys, vs):
        m.actualizar(t, 200., y, v, 100., .0045)
    assert m.cerrar_por_inactividad(ts[-1] + 1.) is None
    assert m.descartes[-1]["motivo"] == "final_no_observado"


def test_tiempo_sintetico_no_valida_metricas():
    m = Maquina(CFG, 60)
    m.actualizar(0., 200., 400., 0., 100., .0045, tiempo_valido=False)
    assert m._requiere_reposo


@pytest.mark.parametrize("duracion", [.4, 1., 2., 4.])
def test_subidas_rapidas_y_lentas(duracion):
    e, m = Estimador(CFG, 60), Maquina(CFG, 60)
    ts, ys, _ = trayectoria(60, duracion, .15)
    for t, y in zip(ts, ys):
        t_eval, suave, v = e.actualizar(t, y, .0045)
        if e.muestra_aceptada:
            m.actualizar(t_eval, 200., suave, v, 100., .0045, y_raw=y)
    r = m.cerrar_por_inactividad(ts[-1])
    assert r is not None, m.descartes
    assert r.v_avg == pytest.approx(.45 / duracion, rel=.08)
    assert r.v_peak == pytest.approx(.45 * np.pi / (2 * duracion), rel=.08)
    assert r.rom_cm == pytest.approx(45., abs=1.)


def test_contexto_coach_conserva_descartes_y_volumen():
    registro = [rep(1, .8), rep(2, .64), rep(3, .56)]
    a = M["analisis_reportes"]
    perfil = perfiles.obtener_perfil_ejercicio("Sentadilla")
    analisis = a.analizar_serie(registro, perfil, carga_kg=100.)
    analisis["descartes"] = [{"motivo": "hueco_seguimiento", "t_inicio_s": 0., "t_fin_s": 1.}]
    contexto = a._generar_contexto_llm(3, [], registro, "Sentadilla", analisis=analisis, carga_kg=100.)
    assert "hueco_seguimiento" in contexto
    assert "Volumen registrado: 300 kg" in contexto
    assert "20% VL alcanzado en R2" in contexto
    assert "1 rep(s) registradas después" in contexto
    assert "sólo a las repeticiones aceptadas" in contexto
    assert "fenotipo celular" not in contexto
    assert "reconoce el agotamiento total" not in contexto
    assert "No declares agotamiento total o fallo por un porcentaje de VL" in contexto
    for generar in (a._construir_reporte_whatsapp, a._construir_reporte_tecnico):
        texto = generar("Sentadilla", registro, analisis, 100.)
        assert "Se descartaron 1 segmentos" in texto
        assert "300 kg" in texto


def test_contexto_no_convierte_vl_ausente_en_cero():
    registro = [rep(1, .8), rep(2, .7, rom=20)]
    contexto = M["analisis_reportes"]._generar_contexto_llm(2, [], registro, "Sentadilla")
    assert "N/A (repeticiones no comparables)" in contexto
    assert "VL: N/D (no comparable)" in contexto


def test_autopsia_prioriza_motivo_observado():
    generar = M["analisis_reportes"]._generar_autopsia_vbt
    texto = generar(100, 90, "excentrica", 80., .7,
                    descartes=[{"motivo": "hueco_seguimiento"}, {"motivo": "final_no_observado"}])
    assert "pérdida de seguimiento durante el movimiento" in texto
    assert "final de la subida no observado" in texto
    assert "La barra bajó pero no subió" not in texto
    # La firma anterior sigue disponible para otros consumidores.
    assert "La barra bajó pero no subió" in generar(100, 90, "excentrica", 80., .7)


def test_microtimestamp_no_convierte_salto_en_velocidad_maxima():
    e = Estimador(CFG, 60)
    e.actualizar(1., 500., .0045)
    e.actualizar(1.00001, 400., .0045)
    assert not e.muestra_aceptada
    assert list(e.ys) == [500.]
    e.actualizar(1.02, 498., .0045)
    assert e.muestra_aceptada
    e.reiniciar()
    assert not e.muestra_aceptada


@pytest.mark.parametrize("fps", [30, 60, 120])
def test_mpv_misma_frenada_a_distintas_cadencias(fps):
    m = Maquina(CFG, fps)
    ts = np.arange(0., .601, 1 / fps)
    # 50 ms de frenada: dos muestras bajo -g a 30 fps, pero >40 ms
    # entre los cruces interpolados. Media propulsiva analítica: 1.25 m/s.
    vs = np.interp(ts, [0., .1, .3, .35, .6], [0., 1.5, 1.5, .5, .5])
    assert m._calcular_mpv(ts, vs, 0.) == pytest.approx(1.25, abs=.01)


def test_escala_fallback_no_se_publica_como_calibracion():
    referencia = maquina_con_path()
    m = Maquina(CFG, 60)
    m.path_rep = referencia.path_rep
    m.t_inicio_concentrica = .5
    m.inicio_fase_y = 500.
    m.y_tope = m.y_tope_empuje = 400.
    m.t_en_tope_empuje = 1.5
    assert m._cerrar_repeticion(1.8) is None
    assert m.descartes[-1]["motivo"] == "escala_no_calibrada"


@pytest.mark.parametrize("tiempo_salto", [.35, 1.65])
def test_salto_fuera_de_fase_no_contamina_el_filtrado(tiempo_salto):
    m = maquina_con_path()
    indice = min(range(len(m.path_rep)), key=lambda i: abs(m.path_rep[i][0] - tiempo_salto))
    punto = list(m.path_rep[indice])
    punto[4] += 60.
    m.path_rep[indice] = tuple(punto)
    r = m._cerrar_repeticion(1.8)
    assert r is not None, m.descartes
    assert r.v_avg == pytest.approx(.45, abs=.015)
    assert r.v_peak == pytest.approx(.707, abs=.04)


def test_arranque_conserva_trayectoria_horizontal():
    m = Maquina(CFG, 60)
    ts, ys, vs = trayectoria()
    for t, y, v in zip(ts, ys, vs):
        m.actualizar(t, 200. + t * 20., y, v, 100., .0045, y_raw=y)
        if m.estado == "concentrica":
            break
    assert len(m.path_rep) >= 3
    assert m.path_rep[-1][1] - m.path_rep[0][1] > 1.


def test_fallo_inferencia_interrumpe_confirmacion_de_id():
    class ModeloFallido:
        def track(self, *args, **kwargs):
            raise RuntimeError("inferencia fallida")
    r = tracker_fijado()
    r.modelo = ModeloFallido()
    r._id_pendiente, r._confirmaciones_id = 2, 2
    assert r.procesar(np.zeros((1000, 1000, 3), dtype=np.uint8), t=1.) is None
    assert r._id_pendiente is None
    assert r._confirmaciones_id == 0
