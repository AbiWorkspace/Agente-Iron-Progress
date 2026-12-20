"""Adaptadores del chat y de la selección de ejercicios. Nunca cambian de proveedor al fallar."""
import json
from dataclasses import dataclass, field
from urllib.parse import urlsplit

import httpx
import ollama

from core.config import _env

_ENDPOINTS = {
    "openai": ("https://api.openai.com/v1", "OPENAI_API_KEY"),
    "anthropic": ("https://api.anthropic.com/v1", "ANTHROPIC_API_KEY"),
    "gemini": ("https://generativelanguage.googleapis.com/v1beta/openai", "GEMINI_API_KEY"),
    "deepseek": ("https://api.deepseek.com", "DEEPSEEK_API_KEY"),
    "compatible": ("", "LLM_API_KEY"),
}


class ErrorProveedor(RuntimeError):
    """Mensajes aptos para logs sin cabeceras, prompts ni cuerpos de error."""


@dataclass(frozen=True)
class ConfigLLM:
    proveedor: str
    modelo: str
    url: str = ""
    clave: str = field(default="", repr=False)

    @classmethod
    def cargar(cls):
        nombre = _env("LLM_PROVIDER", "ollama").lower()
        nombre = {"claude": "anthropic", "chatgpt": "openai"}.get(nombre, nombre)
        modelo = _env("LLM_MODEL")
        if nombre == "ollama":
            return cls(nombre, modelo or "Qwen3.8:agent")
        if nombre not in _ENDPOINTS:
            raise ValueError("LLM_PROVIDER desconocido")
        if not modelo:
            raise ValueError("Falta LLM_MODEL para el proveedor elegido")
        url, variable = _ENDPOINTS[nombre]
        clave = _env(variable)
        if nombre == "compatible":
            # El endpoint personalizado nunca recibe claves de otros proveedores.
            url = _env("LLM_BASE_URL").rstrip("/")
            partes = urlsplit(url)
            if (not partes.hostname or partes.scheme not in ("https", "http")
                    or partes.username or partes.password or partes.query or partes.fragment):
                raise ValueError("LLM_BASE_URL debe ser una URL base sin credenciales ni consulta")
            if clave and partes.scheme != "https" and partes.hostname not in (
                    "localhost", "127.0.0.1", "::1", "host.docker.internal"):
                raise ValueError("Usa HTTPS para transmitir LLM_API_KEY fuera del equipo")
        elif not clave:
            raise ValueError(f"Falta {variable} para el proveedor elegido")
        return cls(nombre, modelo, url, clave)


config_llm = ConfigLLM.cargar()


def _historial(mensajes):
    # El orquestador agrupa resultados como un solo [TOOL-RESULT] por lote.
    # No reenviar tool_calls nativas huérfanas ni firmas privadas de otros modelos.
    salida = []
    for m in mensajes:
        texto = m.get("content") or ""
        if m.get("tool_calls"):
            texto += "\n[Solicitudes anteriores, consultar sus resultados] " + json.dumps(
                m["tool_calls"], ensure_ascii=False)
        if texto.strip():
            salida.append({"role": m["role"], "content": texto})
    return salida


def peticion(cfg, messages, options, tools=None):
    mensajes = _historial(messages)
    limite = max(256, int(options.get("num_predict", 1024)))
    cuerpo = {"model": cfg.modelo, "messages": mensajes}
    if cfg.proveedor == "anthropic":
        cuerpo["max_tokens"] = limite
        sistema = "\n".join(m["content"] for m in mensajes if m["role"] == "system")
        if sistema:
            cuerpo["system"] = sistema
        cuerpo["messages"] = [m for m in mensajes if m["role"] != "system"]
        if tools:
            cuerpo["tools"] = [
                {"name": f["name"], "description": f.get("description", ""),
                 "input_schema": f["parameters"]} for f in (t["function"] for t in tools)
            ]
        return cfg.url + "/messages", {
            "x-api-key": cfg.clave, "anthropic-version": "2023-06-01"
        }, cuerpo

    cuerpo["max_completion_tokens" if cfg.proveedor == "openai" else "max_tokens"] = limite
    if cfg.proveedor == "deepseek":
        cuerpo["thinking"] = {"type": "disabled"}
    if tools:
        cuerpo["tools"] = tools
    headers = {"Authorization": f"Bearer {cfg.clave}"} if cfg.clave else {}
    return cfg.url + "/chat/completions", headers, cuerpo


def _llamada(nombre, args):
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            args = None
    if not isinstance(nombre, str) or not isinstance(args, dict):
        raise ErrorProveedor("Llamada de herramienta mal formada")
    return {"function": {"name": nombre, "arguments": args}}


def normalizar(cfg, respuesta):
    if not respuesta.is_success:
        raise ErrorProveedor(f"{cfg.proveedor}: HTTP {respuesta.status_code}")
    try:
        datos = respuesta.json()
        if cfg.proveedor == "anthropic":
            bloques = datos["content"]
            texto = "\n".join(b["text"] for b in bloques if b["type"] == "text")
            calls = [_llamada(b["name"], b["input"]) for b in bloques if b["type"] == "tool_use"]
            fin = datos.get("stop_reason")
        else:
            opcion = datos["choices"][0]
            msg = opcion["message"]
            texto = msg.get("content") or ""
            calls = [_llamada(c["function"]["name"], c["function"]["arguments"])
                     for c in msg.get("tool_calls") or []]
            fin = opcion.get("finish_reason")
        if not isinstance(texto, str) or not (texto.strip() or calls):
            raise ErrorProveedor("Respuesta vacía del proveedor")
        if fin in ("length", "max_tokens", "content_filter", "refusal"):
            raise ErrorProveedor("Respuesta incompleta o bloqueada por el proveedor")
        return {"message": {"role": "assistant", "content": texto, "tool_calls": calls},
                "done_reason": fin or "stop"}
    except (ValueError, IndexError, KeyError, TypeError, AttributeError):
        raise ErrorProveedor("Respuesta incompatible del proveedor") from None


async def chat_remoto(cfg, messages, options, tools, timeout):
    url, headers, cuerpo = peticion(cfg, messages, options, tools)
    try:
        async with httpx.AsyncClient(timeout=timeout) as cliente:
            respuesta = await cliente.post(url, headers=headers, json=cuerpo)
    except httpx.HTTPError:
        raise ErrorProveedor(f"{cfg.proveedor}: error de conexión") from None
    return normalizar(cfg, respuesta)


def chat_rutina(*, messages, tools, options, cfg=config_llm):
    """El generador síncrono ya corre en el hilo protegido por SEM_LLM."""
    if cfg.proveedor == "ollama":
        kwargs = {"think": False} if _env("OLLAMA_THINK", "1") == "1" else {}
        with ollama.Client(timeout=180) as cliente:
            return cliente.chat(model=cfg.modelo, messages=messages, tools=tools,
                                options=options, **kwargs)
    url, headers, cuerpo = peticion(cfg, messages, options, tools)
    try:
        respuesta = httpx.post(url, headers=headers, json=cuerpo, timeout=180)
    except httpx.HTTPError:
        raise ErrorProveedor(f"{cfg.proveedor}: error de conexión") from None
    return normalizar(cfg, respuesta)
