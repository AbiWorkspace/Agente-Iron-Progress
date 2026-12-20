import asyncio
import os
import shutil
import traceback
from datetime import datetime

import cv2
import httpx

from core.config import settings
from data.meta_service import enviar_mensaje_whatsapp
from services.vbt import procesar_levantamiento_vbt

TOKEN_META = settings.ACCESS_TOKEN
ID_NUMERO_TELEFONO = settings.PHONE_NUMBER_ID

# Meta necesita unos segundos para encriptar el MP4 recién subido antes de poder
# reenviarlo en un mensaje.
ESPERA_PROCESADO_META = 2


async def _cliente() -> httpx.AsyncClient:
    """Reutiliza el pool HTTP del webhook: subir un video de 20 MB abriendo una
    conexión TLS nueva cada vez añade el handshake al tiempo total."""
    from api.rutas_whatsapp import cliente_http
    return await cliente_http()


async def _subir_y_enviar_video(cliente: httpx.AsyncClient, headers: dict,
                                numero_usuario: str, ruta_video: str,
                                caption: str) -> bool:
    """Sube el MP4 a Meta y lo manda al atleta. True si Meta lo aceptó.
    Incluye red de seguridad estricta a 15,200,000 bytes y fallback automático
    a type: 'document' (hasta 100 MB sin compresión) si la subida o envío en
    video devuelve error 100 de Graph API."""
    url_upload = f"{settings.GRAPH_URL}/{ID_NUMERO_TELEFONO}/media"
    url_mensajes = f"{settings.GRAPH_URL}/{ID_NUMERO_TELEFONO}/messages"

    # Red de seguridad estricta: 15,200,000 bytes (15.2 MB decimales)
    UMBRAL_BYTES_META = 15_200_000
    if os.path.exists(ruta_video) and os.path.getsize(ruta_video) > UMBRAL_BYTES_META:
        tam_mb = os.path.getsize(ruta_video) / 1_000_000
        print(f"[RE-COMPRESION WHATSAPP]: El video pesa {tam_mb:.2f} MB. Comprimiendo para Meta (<15.2 MB)...")
        duracion_real_s = 30.0
        try:
            cap_check = cv2.VideoCapture(ruta_video)
            fps_check = cap_check.get(cv2.CAP_PROP_FPS) or 30.0
            frames_check = cap_check.get(cv2.CAP_PROP_FRAME_COUNT) or 0
            cap_check.release()
            if fps_check > 0 and frames_check > 0:
                duracion_real_s = float(frames_check / fps_check)
        except Exception as e_dur:
            print(f"[RE-COMPRESION WHATSAPP]: No se pudo medir duración exacta ({e_dur}); usando 30s")

        maxrate_kbps = max(800, int((13.5 * 8000) / duracion_real_s) - 128)
        bufsize_kbps = int(round(maxrate_kbps * 1.25))

        import subprocess
        import imageio_ffmpeg
        try:
            ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
        except Exception:
            ffmpeg_exe = "ffmpeg"
        ruta_comp = ruta_video + ".wa.mp4"
        cmd = [
            ffmpeg_exe, "-y", "-i", ruta_video,
            "-c:v", "libx264",
            "-maxrate", f"{maxrate_kbps}k",
            "-bufsize", f"{bufsize_kbps}k",
            "-r", "30",
            "-preset", "medium",
            "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "128k",
            "-movflags", "+faststart",
            ruta_comp
        ]
        res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        if res.returncode == 0 and os.path.exists(ruta_comp) and os.path.getsize(ruta_comp) < 15_500_000:
            os.replace(ruta_comp, ruta_video)
            print(f"[RE-COMPRESION WHATSAPP]: Red de seguridad aplicada. Nuevo tamaño: {os.path.getsize(ruta_video)/1_000_000:.2f} MB")
        elif os.path.exists(ruta_comp):
            try:
                os.remove(ruta_comp)
            except OSError:
                pass

    nuevo_media_id = None
    enviar_como_documento = False

    # Intento 1: Subir como video
    try:
        with open(ruta_video, "rb") as f_video:
            archivos = {"file": (os.path.basename(ruta_video), f_video, "video/mp4")}
            datos = {"messaging_product": "whatsapp"}
            respuesta_upload = await cliente.post(url_upload, headers=headers,
                                                  data=datos, files=archivos,
                                                  timeout=180.0)

        if respuesta_upload.status_code == 200:
            nuevo_media_id = respuesta_upload.json().get("id")
        elif respuesta_upload.status_code == 400 and ("100" in respuesta_upload.text or "demasiado grande" in respuesta_upload.text.lower()):
            print(f"[FALLBACK DOCUMENTO HD]: Meta rechazó la subida como video ({respuesta_upload.status_code}: Archivo demasiado grande). Subiendo como documento HD...")
            enviar_como_documento = True
        else:
            print(f"[ERROR UPLOAD]: {respuesta_upload.text[:400]}")
            return False
    except Exception as e_up:
        print(f"[ERROR UPLOAD EXCEPTION]: {e_up}. Intentando fallback a documento...")
        enviar_como_documento = True

    # Fallback de subida como documento si falló por tamaño
    if enviar_como_documento or not nuevo_media_id:
        try:
            with open(ruta_video, "rb") as f_video:
                archivos_doc = {"file": (os.path.basename(ruta_video), f_video, "application/octet-stream")}
                datos = {"messaging_product": "whatsapp"}
                resp_doc = await cliente.post(url_upload, headers=headers,
                                              data=datos, files=archivos_doc,
                                              timeout=180.0)
            if resp_doc.status_code == 200:
                nuevo_media_id = resp_doc.json().get("id")
                enviar_como_documento = True
            else:
                print(f"[ERROR UPLOAD DOCUMENT]: {resp_doc.text[:400]}")
                return False
        except Exception as e_doc_up:
            print(f"[ERROR UPLOAD DOCUMENT EXCEPTION]: {e_doc_up}")
            return False

    if not nuevo_media_id:
        print("[ERROR UPLOAD]: No se obtuvo media_id de Meta.")
        return False

    await asyncio.sleep(ESPERA_PROCESADO_META)

    # Intento de envío como video (si no es documento)
    if not enviar_como_documento:
        payload_mensaje = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": numero_usuario,
            "type": "video",
            "video": {"id": nuevo_media_id, "caption": caption},
        }
        respuesta_envio = await cliente.post(url_mensajes, headers=headers,
                                             json=payload_mensaje, timeout=60.0)

        if respuesta_envio.status_code in (200, 201):
            print("[EXITO META]: Video entregado exitosamente a la API de WhatsApp.")
            return True
        elif respuesta_envio.status_code == 400 and ("100" in respuesta_envio.text or "demasiado grande" in respuesta_envio.text.lower()):
            print("[FALLBACK DOCUMENTO HD]: Error 100 de Graph API al enviar video. Conmutando a type: document...")
            enviar_como_documento = True
        else:
            print("[ERROR META VIDEO]: Meta rechazó el envío del video.")
            print(f"[DETALLE EXACTO]: {respuesta_envio.text[:400]}")
            return False

    # Envío como documento HD sin compresión (soporta hasta 100 MB)
    payload_documento = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": numero_usuario,
        "type": "document",
        "document": {
            "id": nuevo_media_id,
            "caption": caption,
            "filename": os.path.basename(ruta_video),
        },
    }
    resp_doc_envio = await cliente.post(url_mensajes, headers=headers,
                                        json=payload_documento, timeout=60.0)
    if resp_doc_envio.status_code in (200, 201):
        print("[EXITO META]: Video entregado como Documento HD (sin compresión) a WhatsApp.")
        return True

    print("[ERROR META DOCUMENT]: Meta rechazó el envío del documento.")
    print(f"[DETALLE EXACTO]: {resp_doc_envio.text[:400]}")
    return False


async def procesar_y_responder_video_vbt(media_id_entrada: str, numero_usuario: str,
                                         nombre_ejercicio: str = "Movimiento Libre",
                                         carga_kg: float = None) -> str:
    """
    Orquestador completo: Descarga de Meta -> Procesa VBT -> Sube a Meta -> Envia WhatsApp.

    CONTRATO DE RETORNO (lo consume `procesar_y_enviar_mensaje`):
      · Éxito  -> el contexto VBT para el LLM (telemetría real de la serie).
      · Fallo  -> un string que EMPIEZA por "[ERROR]".

    Antes el camino de error devolvía "Error manejado con video forense enviado.",
    que no contenía "[ERROR]": el orquestador lo tomaba por telemetría legítima y
    se la pasaba al coach como si fueran las métricas de la serie.
    """
    ruta_script_actual = os.path.dirname(os.path.abspath(__file__))
    ruta_raiz_proyecto = os.path.dirname(ruta_script_actual)

    carpeta_data = os.path.join(ruta_raiz_proyecto, "data")
    carpeta_models = os.path.join(ruta_raiz_proyecto, "models")
    os.makedirs(carpeta_data, exist_ok=True)
    os.makedirs(carpeta_models, exist_ok=True)

    ruta_video_original = os.path.join(carpeta_data, f"input_{media_id_entrada}.mp4")
    ruta_video_procesado = os.path.join(carpeta_data, f"output_{media_id_entrada}.mp4")
    ruta_modelo = os.path.join(carpeta_models, "best.pt")

    headers_auth = {"Authorization": f"Bearer {TOKEN_META}"}

    try:
        cliente = await _cliente()

        print("[HTTP]: Solicitando URL del video a Meta...")
        respuesta_info = await cliente.get(f"{settings.GRAPH_URL}/{media_id_entrada}",
                                           headers=headers_auth)
        if respuesta_info.status_code != 200:
            print(f"[ERROR META]: No se pudo obtener la info del video. {respuesta_info.text[:300]}")
            await asyncio.to_thread(
                enviar_mensaje_whatsapp, numero_usuario,
                "No pude descargar tu video bro 🙏 Intenta enviarlo de nuevo.")
            return "[ERROR]: No pude descargar tu video."

        url_descarga = respuesta_info.json().get("url")
        if not url_descarga:
            await asyncio.to_thread(
                enviar_mensaje_whatsapp, numero_usuario,
                "Meta no me dejó bajar tu video bro 🙏 Reenvíalo porfa.")
            return "[ERROR]: Meta no devolvió URL de descarga."

        print("[HTTP]: Descargando archivo fisico MP4...")
        respuesta_video = await cliente.get(url_descarga, headers=headers_auth, timeout=120.0)
        respuesta_video.raise_for_status()
        with open(ruta_video_original, "wb") as f:
            f.write(respuesta_video.content)

        print("[SISTEMA]: Entregando video al motor VBT local...")
        # YOLO + OpenCV + moviepy sobre el video completo tarda MINUTOS. Ejecutarlo
        # directamente en la corrutina congelaba el servidor entero durante todo ese
        # tiempo (ni webhooks de otros atletas, ni health check). Va a un hilo.
        resultado_vbt = await asyncio.to_thread(
            procesar_levantamiento_vbt,
            ruta_modelo=ruta_modelo,
            ruta_video=ruta_video_original,
            ruta_salida=ruta_video_procesado,
            media_id=media_id_entrada,
            numero_usuario=numero_usuario,
            nombre_ejercicio=nombre_ejercicio,
            carga_kg=carga_kg,          # <--- AQUÍ VIAJA EL PESO PARA EL 1RM
            perfil_destino="whatsapp",
        )

        if not isinstance(resultado_vbt, dict):
            return "[ERROR]: El motor VBT no devolvió un resultado utilizable."

        # `.get`, no `[...]`: un resultado sin la clave 'estado' reventaba con
        # KeyError y el atleta se quedaba sin respuesta ni explicación.
        if resultado_vbt.get("estado") == "error":
            mensaje_error = resultado_vbt.get("mensaje", "Hubo un error en el análisis de video.")
            # enviar_mensaje_whatsapp es síncrona (requests + pausas): a un hilo.
            await asyncio.to_thread(enviar_mensaje_whatsapp, numero_usuario,
                                    f"*Aviso VBT:*\n{mensaje_error}")

            ruta_forense = resultado_vbt.get("ruta_video_renderizado")
            if ruta_forense and os.path.exists(ruta_forense):
                print("[HTTP]: Subiendo video forense a Meta...")
                try:
                    await _subir_y_enviar_video(cliente, headers_auth, numero_usuario,
                                                ruta_forense, "Video de diagnóstico VBT")
                except Exception as e_forense:
                    print(f"[ERROR UPLOAD FORENSE]: {e_forense}")
            return f"[ERROR]: {mensaje_error}"

        if not os.path.exists(ruta_video_procesado):
            return "[ERROR]: El análisis terminó pero no se generó el video de salida."

        # Conservar una copia del video renderizado en exports/instagram/ antes de la limpieza
        try:
            carpeta_exports = os.path.join(ruta_raiz_proyecto, "exports", "instagram")
            os.makedirs(carpeta_exports, exist_ok=True)
            timestamp_exp = datetime.now().strftime("%Y%m%d_%H%M%S")
            nombre_exp = f"{timestamp_exp}_atleta_{str(numero_usuario)[-4:]}_{media_id_entrada}.mp4"
            ruta_exp = os.path.join(carpeta_exports, nombre_exp)
            shutil.copy2(ruta_video_procesado, ruta_exp)
            print(f"[EXPORT INSTAGRAM]: Copia conservada en {ruta_exp}")
        except Exception as e_exp:
            print(f"[EXPORT INSTAGRAM]: Error al conservar copia en exports/instagram: {e_exp}")

        print("[HTTP]: Subiendo video renderizado a los servidores de Meta...")
        enviado = await _subir_y_enviar_video(
            cliente, headers_auth, numero_usuario, ruta_video_procesado,
            "Análisis VBT completado. Revisando tus métricas...")

        if not enviado:
            # El análisis SÍ vale: se devuelve la telemetría igual y el coach
            # comenta los números aunque el video no haya podido viajar.
            print("[VBT]: el video no salió, pero la telemetría sigue siendo válida.")

        print("[EXITO]: Pipeline completado. Devolviendo contexto superalimentado para Qwen.")
        return resultado_vbt.get("contexto_agente", "Contexto VBT no disponible")

    except Exception:
        print("[CRASHEO PIPELINE]: Error inesperado en la integracion con Meta.")
        traceback.print_exc()
        return "[ERROR]: Ocurrio un error interno en el servidor al procesar el video."

    finally:
        for ruta in (ruta_video_original, ruta_video_procesado):
            if os.path.exists(ruta):
                try:
                    os.remove(ruta)
                except OSError as e:
                    print(f"[LIMPIEZA]: no se pudo borrar {ruta}: {e}")
        print("[LIMPIEZA]: Archivos temporales de video eliminados de data/.")
