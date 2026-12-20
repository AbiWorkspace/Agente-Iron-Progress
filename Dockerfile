FROM python:3.12-slim-bookworm
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 MPLBACKEND=Agg \
    ENTORNO=prod TZ=America/Mexico_City OMP_NUM_THREADS=2 OPENBLAS_NUM_THREADS=1 \
    PYTHONPATH=/opt/iron YOLO_AUTOINSTALL=false
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg libgl1 libglib2.0-0 libgomp1 libportaudio2 tzdata fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/* && useradd -m -u 10001 iron
WORKDIR /app
COPY requirements-cpu.txt .
RUN python -m pip install --no-cache-dir --only-binary=:all: -r requirements-cpu.txt && python -m pip check

# El volumen de datos nunca contiene código del servicio Meta.
COPY data/meta_service.py /opt/iron/data/
RUN touch /opt/iron/data/__init__.py
COPY data/prompt_lista_ejercicios.json core/
COPY api/ api/
COPY core/ core/
COPY services/ services/
COPY scripts/ scripts/
COPY resources/ resources/
COPY models/ models/
# El clasificador original se entrenó con NumPy 2. MediaPipe requiere NumPy 1.
COPY deploy/exportar_clasificador.py Entrenamiento_modelo_media/clasificador_ejercicios.pkl /tmp/
RUN python -m pip install --no-cache-dir --target=/tmp/np2 --no-deps numpy==2.5.1 \
    && mkdir Entrenamiento_modelo_media \
    && PYTHONPATH=/tmp/np2 python /tmp/exportar_clasificador.py /tmp/clasificador_ejercicios.pkl Entrenamiento_modelo_media/clasificador_ejercicios.pkl \
    && python -c "import joblib; joblib.load('Entrenamiento_modelo_media/clasificador_ejercicios.pkl')" \
    && rm -rf /tmp/np2
COPY main.py .
RUN mkdir -p data resources/rutinas_generadas exports /home/iron/.cache \
    && chown iron:iron data resources/rutinas_generadas exports /home/iron/.cache
USER iron
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=90s CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz',timeout=3)"
CMD ["python","-m","uvicorn","main:app","--host","0.0.0.0","--port","8000","--workers","1","--no-access-log"]
