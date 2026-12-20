"""Turno real con proveedor simulado. Ejecutar como módulo en un proceso aislado."""
import asyncio
import json
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock

from services.testbed import test_regeneracion_confirmada as base

L = base.L


def llamada(args):
    return {"function": {"name": "enviar_grafica_progreso", "arguments": args}}


def lote(*args):
    return {"message": {"content": "", "tool_calls": [llamada(a) for a in args]}}


def texto(contenido):
    return {"message": {"content": contenido}}


def main():
    with tempfile.TemporaryDirectory() as tmp:
        base._montar(tmp, con_plan=True)
        envio = AsyncMock(return_value={"ok": True, "resumen": "gráfica enviada"})
        L.DISPATCHER_V9["enviar_grafica_progreso"] = envio
        args = {"ejercicio": "Sentadilla", "periodo_dias": 30}
        chat = AsyncMock(side_effect=[
            lote({"ejercicio": "Sentadilla", "periodo_dias": 900}),
            lote(args, args),
            lote(args),
            texto("Este es el borrador."),
            texto('{"estado":"corregir","respuesta":"Te envié la gráfica de sentadilla."}'),
        ])
        L.chat_llm = chat
        salida = asyncio.run(base._turno("Envíame una gráfica del progreso de mi sentadilla"))
        envio.assert_awaited_once()
        assert envio.await_args.args[1]["periodo_dias"] == 30
        assert "Te envié la gráfica" in salida, salida
        assert "maximum" in str(chat.await_args_list[1].args[0])
        assert chat.await_args_list[-2].kwargs["tools"] is None
        assert chat.await_args_list[-1].kwargs["quien"] == "revision"
        assert chat.await_args_list[-1].kwargs["tools"] is None
        historial = json.loads(Path(L.historial_usuario(base.NUM)).read_text())
        assert "Este es el borrador" not in str(historial)
        assert historial[-1]["content"] == salida
        print("OK: rechazo, corrección, envío único, cierre y revisión del borrador.")


if __name__ == "__main__":
    main()
