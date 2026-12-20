# Auditoría y robustez de las métricas VBT

## Problemas encontrados y correcciones

| Componente | Riesgo observado | Cambio |
|---|---|---|
| Rastreo | Un nuevo ID cercano podía aceptarse en un solo frame, incluso tras coexistir con el disco objetivo. | Tres detecciones de confirmación, rechazo de candidatos ambiguos y exclusión de IDs que coexistieron. |
| Rastreo | El límite de desplazamiento dependía del número de frames. | Compuerta adicional de desplazamiento físico según timestamps; se mantiene compatibilidad con `procesar(frame)`. |
| Calibración | La escala podía sembrarse con cajas dispersas y luego variar durante la serie. | Mediana con control de MAD relativa; escala congelada después de calibrarse. El pipeline exige calibración antes de admitir métricas. |
| Bordes | El centro reconstruido de un disco recortado se trataba como medición directa. | La detección conserva utilidad visual, pero invalida el segmento para métricas. |
| Cinemática | El ajuste causal dependía de la cantidad de muestras y era sensible a cajas ruidosas. | Ventana temporal, tiempo normalizado y ajuste Huber iterativo. Validación de tiempos, coordenadas y escala. |
| Tiempo | La estabilización de timestamps VFR cambiaba el tiempo físico del movimiento. | Conservación de PTS monotónicos. Los tiempos sustituidos sirven para continuar el video, pero no validan métricas. |
| Segmentación | Una pausa de 1.2 segundos podía cerrar y dividir una subida. | Se espera inversión de movimiento o cierre explícito. Una pausa interior permanece en la misma concéntrica. |
| Segmentación | El extremo causal y el ruido durante el lockout alargaban la fase; una pausa en el fondo se mezclaba con la subida. | Recuperación de extremos observados, separación de mesetas y refinamiento del fin estable con señal de fase cero. |
| Oclusiones | Se podían conectar fases a través de una pérdida de seguimiento. | Descarte del segmento y nueva estabilización; control de cobertura además del mayor hueco. |
| Filtrado | Un fallo del Butterworth podía publicar el pico de la señal sin filtrar. | Descarte explícito; no se emiten métricas definitivas con ese fallback. |
| Fatiga | Una rep futura más rápida alteraba los VL anteriores y sus puntos de corte. | Referencia causal y comparación con ROM de la primera rep válida. Un VL no comparable se representa con `None`. |
| Integración | El coach recibía instrucciones que equiparaban VL con fallo y adaptaciones garantizadas; los descartes sólo aparecían en el JSON. | Contexto y reportes incluyen volumen aceptado y descartes. Se eliminan equivalencias deterministas entre VL, fallo y adaptación; el diagnóstico de error prioriza los motivos observados. |
| Tiempo | Un intervalo de 10 microsegundos omitía la compuerta de velocidad implícita y aceptaba un salto limitado artificialmente a `v_max`. | Rechazo de intervalos menores que 100 microsegundos antes de incorporarlos a la ventana cinemática. |
| MPV | Medir el frenado entre centros de muestras subestimaba su duración a 30 fps. | Confirmación de los 40 ms entre cruces interpolados de aceleración por `−g`. |
| Filtrado | Un salto dentro del margen anterior o posterior podía contaminar la fase válida al filtrar bidireccionalmente. | Se recorta el contexto en la discontinuidad; si ésta atraviesa la fase, se descarta la medición. |
| Trayectoria | La recuperación del arranque sustituía todas las X anteriores por la X actual. | Se recuperan las posiciones horizontales de cada timestamp del historial. |
| Calibración | Invocar directamente la máquina sin escala podía producir métricas usando el fallback de 0.005 m/px. | Se exige una escala observada antes de publicar una repetición. |
| Rastreo | Una excepción de inferencia no interrumpía la confirmación pendiente de un nuevo ID. | Los fallos de inferencia reinician el contador de confirmación. |

## Contrato de las métricas

- **`v_avg`**: velocidad media concéntrica vertical, desplazamiento neto filtrado dividido entre duración observada. Incluye movimiento lento y pausas interiores. No promedia exclusivamente velocidades positivas.
- **`v_peak`**: máximo de la velocidad derivada de posición filtrada de fase cero. Conserva su sensibilidad al framerate y al filtro; no es un máximo de las diferencias crudas.
- **`mpv`**: integral temporal de velocidad hasta el primer frenado sostenido con aceleración menor que `−9.81 m/s²`. El corte se interpola y requiere 40 ms para evitar pulsos aislados. Si no se detecta frenado, se integra toda la concéntrica. El debounce es una decisión de ingeniería, no una constante fisiológica.
- **`rom_cm`**: desplazamiento vertical de la misma señal y ventana usadas en `v_avg`. No es longitud total de la trayectoria ni ROM articular.
- **`v_promedio_global`**: conserva la media aritmética de las medias de repetición por compatibilidad. `control_intraserie.v_media_temporal_m_s` ofrece además desplazamiento acumulado / tiempo concéntrico acumulado.
- **`vl_pct`**: `100 × (1 − velocidad_actual / mejor_velocidad_comparable_hasta_ahora)`. Es un indicador de pérdida de rendimiento, no un porcentaje directamente medido de fatiga fisiológica.
- **`sticking_s`**: mayor pausa casi inmóvil dentro del 10–90% del recorrido.
- **`sticking_region_s`, `sticking_punto_s`, `sticking_punto_rom_pct`, `sticking_velocidad_min`**: región pico–valle con caída y recuperación observables. Se diferencia de una pausa y del frenado final. La caída mínima es `max(0.05 m/s, 15% del pico)` y la región dura al menos 100 ms; son criterios heurísticos para excluir ruido.

Las repeticiones incluyen `t_inicio_concentrica_s`, `t_fin_concentrica_s`, `cobertura_pct`, `gap_max_s`, `muestras_concentrica` y `comparable_vl`. Los resultados del pipeline incluyen `descartes` con motivo y ventana temporal, incluso cuando no se valida ninguna repetición.

## Control del volumen dentro de la serie

`control_intraserie` devuelve repeticiones registradas y comparables, tonelaje cuando se conoce la carga, desplazamiento y tiempo concéntrico acumulados, primer cruce del umbral de VL y cantidad de repeticiones posteriores. Se integra en los reportes y JSON. No cuenta movimientos descartados como si se hubieran medido, ni detiene automáticamente el ejercicio.

Configuración relevante en `ConfigVBT`:

| Parámetro | Valor inicial | Interpretación |
|---|---:|---|
| `frames_semilla_escala` | 10 | Detecciones para calibrar |
| `dispersion_max_escala` | 0.06 | MAD escalada / mediana del diámetro |
| `frames_confirmar_reenganche` | 3 | Persistencia del nuevo ID |
| `gap_max_metricas_s` | 0.12 s | Máximo hueco, con piso de 2.5 intervalos nominales |
| `cobertura_min_rep` | 0.85 | Cobertura temporal observada mínima |
| `filtro_corte_hz` | 5 Hz | Corte paso bajo, limitado por Nyquist |
| `tolerancia_rom_vl` | 0.15 | Desviación de ROM permitida frente a la primera rep válida |
| `umbral_vl_control_pct` | 20% | Umbral configurable de control; no es una recomendación universal |

`vl_pct` por repetición ahora puede ser `None`. Los reportes internos lo admiten; cualquier consumidor externo debe tratarlo como dato no disponible, nunca como cero. La numeración sigue correspondiendo a las repeticiones aceptadas, no a todas las tentativas físicas.

## Validación y límites

Ejecutar en un entorno con NumPy, SciPy y pytest:

```bash
python -m pytest -q tests/test_vbt_robustez.py
```

Las pruebas ejecutan los módulos reales de cálculo y simulan sólo la interfaz de detección. Cubren trayectorias analíticas a 24, 30, 60 y 120 fps, ruido, tiempos irregulares, picos, MPV con frenado, pausas, lockout, videos cortados, oclusiones, cobertura dispersa, escala, identidad, volumen causal y reportes con datos no comparables. Incluyen el recorrido completo estimador → máquina de estados y subidas de 0.4 a 4 segundos. Las tolerancias de estas pruebas no constituyen una precisión certificada para video real.

La segunda auditoría cerró con **56 pruebas aprobadas**. En la regresión de una frenada sintética de 50 ms, la implementación anterior devolvía MPV de 0.921 m/s a 30 fps y aproximadamente 1.250 m/s a 60/120 fps; el cálculo entre cruces interpolados mantiene los tres resultados dentro de ±0.01 m/s de la referencia analítica de 1.25 m/s. Esto comprueba el algoritmo con esa señal conocida, no la precisión de aceleración obtenida por YOLO.

No se ejecutó una comparación con un encoder/transductor ni una validación YOLO sobre videos etiquetados en esta intervención. Para esa validación se necesitan anotaciones de identidad, fondo, inicio y fin concéntrico, además de una referencia de velocidad sincronizada. Deben medirse errores de velocidad media, pico y ROM, sesgo de los límites temporales y repeticiones aceptadas/descartadas, además de cobertura e ID switches.

El método supone diámetro real conocido (por defecto 45 cm), cámara fija, perspectiva aproximadamente lateral y poco desplazamiento en profundidad. No compensa movimiento de cámara ni verifica automáticamente el diámetro físico o el disco elegido inicialmente. Conviene capturar reposo antes de la primera repetición; una subida que comienza antes de completar la calibración puede descartarse. Una inversión después de una tentativa parcial tampoco demuestra por sí sola un lockout anatómico; el ROM de referencia ayuda a evitar comparaciones indebidas, pero no sustituye una etiqueta de ejecución completa.

La aceleración y la detección del frenado son especialmente sensibles al muestreo y al filtrado: una frenada breve puede no resolverse a 24/30 fps. Una pausa final en un video cortado puede parecer un lockout aunque sea un estancamiento intermedio. Los umbrales deben validarse por ejercicio, encuadre y tipo de ejecución antes de usarlos para decisiones automáticas.

## Referencias de las definiciones

- Sánchez-Medina et al., [Importance of the propulsive phase in strength assessment](https://pubmed.ncbi.nlm.nih.gov/20222005/): distinción entre fase propulsiva y frenado.
- Sánchez-Medina y González-Badillo, [Velocity loss as an indicator of neuromuscular fatigue during resistance training](https://pubmed.ncbi.nlm.nih.gov/21311352/): fundamento de VL como indicador de fatiga en las condiciones estudiadas.
- van den Tillaar et al., [The Existence of a Sticking Region in Free Weight Squats](https://pmc.ncbi.nlm.nih.gov/articles/PMC4234771/): región definida entre pico inicial y mínimo posterior de velocidad.

Estas fuentes orientan las definiciones. No validan los umbrales específicos ni la precisión de este rastreador por video.
