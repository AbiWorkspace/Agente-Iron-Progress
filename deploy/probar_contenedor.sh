#!/usr/bin/env bash
# Prueba sin .env, volúmenes de atletas ni conexiones externas desde el contenedor.
set -euo pipefail
cd "$(dirname "$0")/.."
docker build --platform linux/amd64 -t iron-progress:prueba .
docker run --rm -i --network none -e META_APP_SECRET=prueba-local iron-progress:prueba python - <<'PY'
from pathlib import Path
assert not Path(".env").exists()
assert not list(Path("data").iterdir())
assert not list(Path("resources/rutinas_generadas").iterdir())

from fastapi.testclient import TestClient
from main import app
from services.vision_service import modelo_clasificador
from services.vbt.configuracion import dispositivo_yolo
from services.vbt.utilidades_video import _obtener_modelo_yolo
import numpy as np

with TestClient(app) as cliente:
    assert cliente.get("/healthz").json() == {"estado": "operativo"}
    assert cliente.post("/api/v1/webhook", json={}).status_code == 403
    assert modelo_clasificador is not None
    assert dispositivo_yolo() == "cpu"
    modelo = _obtener_modelo_yolo("models/best.pt")
    assert len(modelo.predict(np.zeros((320, 320, 3), dtype=np.uint8), device="cpu", verbose=False)) == 1
print("OK: arranque, firma y visión CPU")
PY
