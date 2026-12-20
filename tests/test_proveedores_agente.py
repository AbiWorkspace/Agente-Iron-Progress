"""Pruebas sin llamadas reales, credenciales ni expedientes de atletas."""
import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from core.agente import herramientas_disponibles, revisar_borrador, validar_llamada
from core.proveedores_llm import (
    ConfigLLM, ErrorProveedor, chat_remoto, chat_rutina, normalizar, peticion,
)

TOOLS = json.loads((Path(__file__).parents[1] / "core/tools.json").read_text())
ESQUEMAS = {t["function"]["name"]: t["function"]["parameters"] for t in TOOLS}
MENSAJES = [{"role": "system", "content": "Reglas"}, {"role": "user", "content": "Consulta"}]
FUNCION = {"name": "consultar_historial_series", "arguments": {"ejercicio": "banca"}}


@pytest.mark.parametrize("proveedor,variable,host", [
    ("chatgpt", "OPENAI_API_KEY", "api.openai.com"),
    ("claude", "ANTHROPIC_API_KEY", "api.anthropic.com"),
    ("gemini", "GEMINI_API_KEY", "generativelanguage.googleapis.com"),
    ("deepseek", "DEEPSEEK_API_KEY", "api.deepseek.com"),
    ("compatible", "LLM_API_KEY", "localhost"),
])
def test_ciclo_http_simulado(monkeypatch, proveedor, variable, host):
    monkeypatch.setenv("LLM_PROVIDER", proveedor)
    monkeypatch.setenv("LLM_MODEL", "prueba")
    monkeypatch.setenv(variable, "secreto-ficticio")
    monkeypatch.setenv("LLM_BASE_URL", "http://localhost:9012/v1/")
    cfg = ConfigLLM.cargar()
    assert "secreto-ficticio" not in repr(cfg)

    async def responder(cliente, url, headers, json):
        assert httpx.URL(url).host == host
        assert json["model"] == "prueba" and "num_gpu" not in json
        if proveedor == "claude":
            assert headers["x-api-key"] == "secreto-ficticio"
            assert json["system"] == "Reglas" and json["messages"] == MENSAJES[1:]
            assert json["tools"][0]["input_schema"] == ESQUEMAS["generar_rutina"]
            return httpx.Response(200, json={"content": [
                {"type": "thinking", "thinking": "privado"},
                {"type": "tool_use", "name": FUNCION["name"], "input": FUNCION["arguments"]},
            ]})
        assert headers["Authorization"] == "Bearer secreto-ficticio"
        assert url.endswith("/chat/completions") and json["tools"] == TOOLS
        return httpx.Response(200, json={"choices": [{"message": {
            "content": None, "reasoning_content": "privado",
            "tool_calls": [{"function": {"name": FUNCION["name"], "arguments": '{"ejercicio":"banca"}'}}],
        }}]})

    monkeypatch.setattr(httpx.AsyncClient, "post", responder)
    resp = asyncio.run(chat_remoto(cfg, MENSAJES, {"num_gpu": 99}, TOOLS, 10))
    assert resp["message"]["tool_calls"] == [{"function": FUNCION}]
    assert "privado" not in str(resp)
    hist = MENSAJES + [resp["message"], {"role": "user", "content": "[TOOL-RESULT] 5 series"}]
    _, _, datos = peticion(cfg, hist, {})
    assert all("tool_calls" not in m for m in datos["messages"])
    assert "5 series" in datos["messages"][-1]["content"]
    assert "tools" not in datos


def test_local_y_configuracion_aislada(monkeypatch):
    monkeypatch.delenv("LLM_MODEL", raising=False)
    monkeypatch.delenv("LLM_PROVIDER", raising=False)
    assert ConfigLLM.cargar() == ConfigLLM("ollama", "Qwen3.8:agent")
    monkeypatch.setenv("LLM_PROVIDER", "compatible")
    monkeypatch.setenv("LLM_MODEL", "local")
    monkeypatch.setenv("LLM_BASE_URL", "http://localhost:1234/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "no-reutilizar")
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    assert peticion(ConfigLLM.cargar(), MENSAJES, {})[1] == {}
    monkeypatch.setenv("LLM_PROVIDER", "gemini")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    with pytest.raises(ValueError, match="GEMINI_API_KEY"):
        ConfigLLM.cargar()


def test_no_ejecutar_respuesta_incompleta():
    cfg = ConfigLLM("openai", "prueba")
    for respuesta in [
        httpx.Response(401, text="secreto-ficticio"),
        httpx.Response(200, json={"choices": []}),
        httpx.Response(200, json={"choices": [{"message": {"content": "incompleta"}, "finish_reason": "length"}]}),
        httpx.Response(200, json={"choices": [{"message": {"tool_calls": [
            {"function": {"name": "avanzar_dia", "arguments": "{"}}]}}]}),
    ]:
        with pytest.raises(ErrorProveedor) as exc:
            normalizar(cfg, respuesta)
        assert "secreto-ficticio" not in str(exc.value)


def test_rutina_usa_mismo_adaptador(monkeypatch):
    enviar = Mock(return_value=httpx.Response(200, json={"content": [{"type": "text", "text": "ok"}]}))
    monkeypatch.setattr(httpx, "post", enviar)
    cfg = ConfigLLM("anthropic", "prueba", "https://ejemplo.invalid/v1", "ficticia")
    assert chat_rutina(messages=MENSAJES, tools=TOOLS, options={}, cfg=cfg)["message"]["content"] == "ok"
    assert enviar.call_args.args[0].endswith("/messages")


@pytest.mark.parametrize("nombre,args", [
    ("inventada", {}), ("registrar_serie_completada", {"ejercicio": "sentadilla"}),
    ("registrar_peso_corporal", {"peso_kg": float("nan")}),
    ("registrar_peso_corporal", {"peso_kg": 0}),
    ("avanzar_dia", {"forzar": "no"}), ("reanudar_plan", {"otro": 1}),
    ("consultar_historial_series", {"ejercicio": " "}),
])
def test_contrato_estricto(nombre, args):
    assert validar_llamada(nombre, args, ESQUEMAS)
    assert not validar_llamada(FUNCION["name"], FUNCION["arguments"], ESQUEMAS)


def test_filtrado_de_herramientas():
    elegidas = herramientas_disponibles(TOOLS, perfil=False, ciencia=False, memoria=False,
                                        completadas={"registrar_serie_completada"})
    nombres = {t["function"]["name"] for t in elegidas}
    assert not nombres.intersection({"consultar_libro_cientifico", "explicar_tecnica_ejercicio", "guardar_en_expediente_personal",
                                     "consultar_historial_narrativo", "registrar_serie_completada"})
    assert "consultar_historial_series" in nombres


def test_revision_acotada_sin_efectos():
    chat = AsyncMock(side_effect=[
        {"message": {"content": '{"estado":"corregir","respuesta":"corregida"}'}},
        {"message": {"content": '{"estado":"ok"}'}},
    ])
    assert asyncio.run(revisar_borrador(chat, MENSAJES, "borrador", [], [], {}, 2)) == "corregida"
    assert chat.await_count == 2
    assert all(c.kwargs["tools"] is None for c in chat.await_args_list)
    assert len(MENSAJES) == 2
    for salida in [{"tool_calls": [FUNCION]}, {"content": "invalido"}, TimeoutError()]:
        chat = AsyncMock(side_effect=[salida if isinstance(salida, Exception) else {"message": salida}])
        assert asyncio.run(revisar_borrador(chat, MENSAJES, "válido", [], [], {}, 2)) == "válido"
        assert chat.await_count == 1
