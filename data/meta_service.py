import os
import time

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from core.config import settings

# ==============================================================================
# SESIÓN HTTP REUTILIZABLE
# ==============================================================================
# Antes cada mensaje abría una conexión TLS nueva contra graph.facebook.com:
# handshake completo (~150-300 ms) por cada respuesta del coach. Con una sesión
# única la conexión queda viva (keep-alive) y el segundo mensaje en adelante
# sale en el tiempo de ida y vuelta puro.
#
# El Retry cubre lo que de verdad es transitorio (429 y 5xx) con backoff
# exponencial; los 4xx de negocio (401 token muerto, 403 fuera de ventana)
# NO se reintentan porque reintentarlos no arregla nada y sí gasta segundos.
_REINTENTOS = Retry(
    total=2,
    backoff_factor=0.5,                    # 0.5 s, 1 s
    status_forcelist=(429, 500, 502, 503, 504),
    allowed_methods=frozenset(["POST", "GET"]),
    raise_on_status=False,
)

_sesion = requests.Session()
_adaptador = HTTPAdapter(max_retries=_REINTENTOS, pool_connections=8, pool_maxsize=16)
_sesion.mount("https://", _adaptador)
_sesion.mount("http://", _adaptador)

# Timeout (conexión, lectura). Sin esto un cuelgue de Meta bloquea el hilo para
# siempre: en producción eso es un worker perdido por cada mensaje colgado.
TIMEOUT_HTTP = (5.0, 20.0)

# Límite de seguridad (Meta permite 4096; usamos 4000 para dejar margen a los
# emojis y saltos de línea).
LIMITE_CARACTERES = 4000

# Pausa anti rate-limit ENTRE fragmentos. Antes se dormía también después del
# último fragmento: un segundo tirado a la basura en cada mensaje largo.
PAUSA_ENTRE_FRAGMENTOS = 1.0


def _partir_texto(texto: str) -> list[str]:
    """Divide respetando saltos de línea cuando se puede, para no cortar una
    palabra (ni un emoji multi-byte) a la mitad."""
    if len(texto) <= LIMITE_CARACTERES:
        return [texto]

    fragmentos, actual = [], ""
    for linea in texto.splitlines(keepends=True):
        if len(actual) + len(linea) > LIMITE_CARACTERES:
            if actual:
                fragmentos.append(actual)
                actual = ""
            # Una sola línea gigante: se parte por longitud, sin más remedio.
            while len(linea) > LIMITE_CARACTERES:
                fragmentos.append(linea[:LIMITE_CARACTERES])
                linea = linea[LIMITE_CARACTERES:]
        actual += linea
    if actual:
        fragmentos.append(actual)
    return fragmentos or [texto[:LIMITE_CARACTERES]]


def enviar_mensaje_whatsapp(telefono_destino: str, texto: str) -> bool:
    """SÍNCRONA a propósito (requests + pausas anti rate-limit). Desde código async
    hay que invocarla con `await asyncio.to_thread(...)`, nunca directamente.

    Devuelve True si TODOS los fragmentos se entregaron a Meta.
    """
    if not texto or not str(texto).strip():
        print("[ADVERTENCIA] Se intentó enviar un mensaje vacío; se omite.")
        return False
    if not settings.ACCESS_TOKEN or not settings.PHONE_NUMBER_ID:
        print("[ERROR CONFIG] Falta WHATSAPP_ACCESS_TOKEN o PHONE_NUMBER_ID en el .env; "
              "no se puede enviar nada.")
        return False

    url = f"{settings.GRAPH_URL}/{settings.PHONE_NUMBER_ID}/messages"
    headers = {
        "Authorization": f"Bearer {settings.ACCESS_TOKEN}",
        "Content-Type": "application/json",
    }

    fragmentos = _partir_texto(str(texto))
    if len(fragmentos) > 1:
        print(f"[SISTEMA] Alerta: Mensaje muy largo ({len(texto)} caracteres). "
              f"Dividiendo en {len(fragmentos)} partes...")

    total = len(fragmentos)
    todo_ok = True

    for indice, fragmento in enumerate(fragmentos):
        data = {
            "messaging_product": "whatsapp",
            "to": telefono_destino,
            "type": "text",
            "text": {"body": fragmento},
        }

        try:
            response = _sesion.post(url, headers=headers, json=data, timeout=TIMEOUT_HTTP)
        except requests.RequestException as e:
            print(f"[ERROR RED] Parte {indice + 1}/{total} no salió: {type(e).__name__}: {e}")
            todo_ok = False
            continue

        codigo = response.status_code

        if codigo == 200:
            try:
                respuesta_json = response.json()
            except ValueError:
                respuesta_json = {}
            if "messages" in respuesta_json:
                wamid = respuesta_json["messages"][0].get("id", "?")
                print(f"[EXITO] Parte {indice + 1}/{total} entregada a Meta. ID: {wamid}")
            else:
                print(f"[ADVERTENCIA] Meta dio 200 OK pero no hay ID: {response.text[:300]}")
        else:
            todo_ok = False
            diagnosticos = {
                401: "Tu ACCESS_TOKEN expiro o es invalido.",
                403: "Meta bloqueo la accion (Cuenta restringida o fuera de ventana de 24h).",
                400: "Meta no entiende el formato. Numero invalido o JSON mal estructurado.",
                429: "Rate Limit alcanzado. Estas enviando demasiados mensajes por segundo.",
            }
            motivo = diagnosticos.get(codigo, f"Fallo en el envio. Codigo {codigo}")
            print(f"[ERROR {codigo}] {motivo}")
            print(f"Detalle exacto de Meta: {response.text[:500]}")

        # Respiro SOLO entre fragmentos: tras el último no hay nada que esperar.
        if indice < total - 1:
            time.sleep(PAUSA_ENTRE_FRAGMENTOS)

    return todo_ok


# ==============================================================================
# RED DE SEGURIDAD Y ENVÍO DE VIDEO / DOCUMENTO HD
# ==============================================================================
def aplicar_red_seguridad_video(ruta_video: str) -> str:
    """Verifica que el archivo no supere el umbral estricto de 15,200,000 bytes (15.2 MB decimales).
    Si lo supera, calcula dinámicamente el maxrate requerido en función de la duración real,
    fuerza -r 30 y verifica que el archivo final pese menos de 15,500,000 bytes."""
    UMBRAL_BYTES = 15_200_000
    if not os.path.exists(ruta_video) or os.path.getsize(ruta_video) <= UMBRAL_BYTES:
        return ruta_video

    tam_mb = os.path.getsize(ruta_video) / 1_000_000
    print(f"[RE-COMPRESION WHATSAPP]: El video pesa {tam_mb:.2f} MB. Comprimiendo para Meta (<15.2 MB)...")
    duracion_real_s = 30.0
    try:
        import cv2
        cap = cv2.VideoCapture(ruta_video)
        fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
        frames = cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0
        cap.release()
        if fps > 0 and frames > 0:
            duracion_real_s = float(frames / fps)
    except Exception as e:
        print(f"[RE-COMPRESION WHATSAPP]: No se pudo medir duración con cv2 ({e}); usando 30s")

    maxrate_kbps = max(800, int((13.5 * 8000) / duracion_real_s) - 128)
    bufsize_kbps = int(round(maxrate_kbps * 1.25))

    import subprocess
    import imageio_ffmpeg
    try:
        ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        ffmpeg_exe = "ffmpeg"

    ruta_comp = ruta_video + ".meta_wa.mp4"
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

    return ruta_video


def enviar_video_whatsapp(telefono_destino: str, ruta_video: str, caption: str = "") -> bool:
    """Envía un archivo de video a WhatsApp. Si la subida como type: 'video' devuelve
    error 100 (Archivo demasiado grande) o falla por tamaño, conmuta automáticamente
    al tipo 'document' (soporta hasta 100 MB y conserva calidad HD original)."""
    if not settings.ACCESS_TOKEN or not settings.PHONE_NUMBER_ID:
        print("[ERROR CONFIG] Falta WHATSAPP_ACCESS_TOKEN o PHONE_NUMBER_ID; no se puede enviar video.")
        return False

    ruta_video = aplicar_red_seguridad_video(ruta_video)
    url_upload = f"{settings.GRAPH_URL}/{settings.PHONE_NUMBER_ID}/media"
    url_messages = f"{settings.GRAPH_URL}/{settings.PHONE_NUMBER_ID}/messages"
    headers_auth = {"Authorization": f"Bearer {settings.ACCESS_TOKEN}"}

    media_id = None
    es_documento = False

    # Intento 1: Subir como video/mp4
    try:
        with open(ruta_video, "rb") as f_video:
            archivos = {"file": (os.path.basename(ruta_video), f_video, "video/mp4")}
            resp_upload = _sesion.post(url_upload, headers=headers_auth,
                                       data={"messaging_product": "whatsapp"},
                                       files=archivos, timeout=180.0)
        if resp_upload.status_code == 200:
            media_id = resp_upload.json().get("id")
        elif resp_upload.status_code == 400 and ("100" in resp_upload.text or "demasiado grande" in resp_upload.text.lower()):
            print(f"[FALLBACK DOCUMENTO HD]: Meta rechazó /media como video ({resp_upload.status_code}). Intentando como documento HD...")
            es_documento = True
        else:
            print(f"[ERROR UPLOAD VIDEO]: {resp_upload.text[:400]}")
            return False
    except Exception as e:
        print(f"[ERROR UPLOAD VIDEO EXCEPTION]: {e}")
        es_documento = True

    # Fallback de subida como documento si fue rechazado por tamaño
    if es_documento or not media_id:
        try:
            with open(ruta_video, "rb") as f_video:
                archivos_doc = {"file": (os.path.basename(ruta_video), f_video, "application/octet-stream")}
                resp_doc_up = _sesion.post(url_upload, headers=headers_auth,
                                           data={"messaging_product": "whatsapp"},
                                           files=archivos_doc, timeout=180.0)
            if resp_doc_up.status_code == 200:
                media_id = resp_doc_up.json().get("id")
                es_documento = True
            else:
                print(f"[ERROR UPLOAD DOCUMENT]: {resp_doc_up.text[:400]}")
                return False
        except Exception as e_doc:
            print(f"[ERROR UPLOAD DOCUMENT EXCEPTION]: {e_doc}")
            return False

    time.sleep(2)

    # Intento de envío como video (si no fue marcado como documento)
    if not es_documento:
        payload_video = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": telefono_destino,
            "type": "video",
            "video": {"id": media_id, "caption": caption},
        }
        try:
            resp_envio = _sesion.post(url_messages, headers=headers_auth, json=payload_video, timeout=60.0)
            if resp_envio.status_code in (200, 201):
                print("[EXITO META]: Video entregado exitosamente a la API de WhatsApp.")
                return True
            elif resp_envio.status_code == 400 and ("100" in resp_envio.text or "demasiado grande" in resp_envio.text.lower()):
                print("[FALLBACK DOCUMENTO HD]: Error 100 de Graph API al enviar video. Conmutando a type: document...")
                es_documento = True
            else:
                print(f"[ERROR META VIDEO]: {resp_envio.text[:400]}")
                return False
        except Exception as e_v_send:
            print(f"[ERROR META VIDEO EXCEPTION]: {e_v_send}. Conmutando a document...")
            es_documento = True

    # Envío como documento HD sin compresión
    payload_doc = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": telefono_destino,
        "type": "document",
        "document": {
            "id": media_id,
            "caption": caption,
            "filename": os.path.basename(ruta_video),
        },
    }
    try:
        resp_doc = _sesion.post(url_messages, headers=headers_auth, json=payload_doc, timeout=60.0)
        if resp_doc.status_code in (200, 201):
            print("[EXITO META]: Video entregado como Documento HD (sin compresión) a WhatsApp.")
            return True
        print(f"[ERROR META DOCUMENT]: {resp_doc.text[:400]}")
        return False
    except Exception as e_d_send:
        print(f"[ERROR META DOCUMENT EXCEPTION]: {e_d_send}")
        return False
