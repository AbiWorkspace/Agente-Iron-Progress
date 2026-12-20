# Piloto de Iron Progress en EE. UU., 2026–2027

## Decisión

Para probar WhatsApp, audio y video recomiendo **AWS Lightsail Linux x86-64 con IPv4 en Virginia del Norte (`us-east-1`), 8 GB de RAM y un LLM por API**. Empezaría con un solo atleta de prueba y datos sintéticos. Los 8 GB son una hipótesis para medir. El piloto no incluye una GPU ni intenta ejecutar el modelo local grande en esa RAM.

El bot recibe el webhook en FastAPI y termina trabajo en una cola en memoria. Usa SQLite, estado JSON, rutinas y un programador diario. Conviene mantener una sola instancia, un proceso Uvicorn y almacenamiento persistente. Con dos réplicas se podrían duplicar recordatorios y perder la coordinación de los registros.

| Opción | Referencia mensual en USD | Decisión para el piloto |
|---|---:|---|
| [Lightsail Linux con IPv4](https://aws.amazon.com/lightsail/pricing/) · 4 GB, 2 vCPU, 80 GB | 24 | Texto y carga ligera. Medir memoria antes de activar video frecuente. |
| Lightsail · 8 GB, 2 vCPU, 160 GB | 44 | Primera prueba con VBT, Whisper bajo demanda y modelo remoto. |
| [DigitalOcean Basic](https://www.digitalocean.com/pricing/droplets) · 8 GiB, 4 vCPU, 160 GiB | 48 | Comparar si la codificación de video satura las dos vCPU de AWS. |
| [Google Cloud Run](https://docs.cloud.google.com/run/docs/container-contract) | Por uso | Su disco local es temporal. Primero habría que externalizar estado, cola y cron. |

Precios de referencia consultados el 20 de diciembre de 2026. Revisarlos al contratar y durante 2027. No incluyen impuestos, dominio, tráfico adicional, copias, WhatsApp ni inferencia. No se presupuestan créditos gratuitos. Para calcular el costo de IA suma los tokens de entrada y salida de cada llamada, multiplicados por las tarifas del modelo. El historial, la lista de herramientas y la revisión vuelven a consumir contexto.

**Qué medir.** Probar 20 turnos con datos ficticios, un audio y tres videos cortos. Registrar memoria máxima y CPU con `docker stats`, espacio en disco, tiempo de respuesta p50/p95, costo por turno y duplicados. Si el video bloquea el chat, separar primero la cola de medios. Antes de replicar el servidor, mover SQLite a una base compartida, los archivos a almacenamiento de objetos y el cron a un único programador.

## Elegir modelo

Copia `.env.example` a `.env` solo si aún no existe. Mantén únicamente la clave del proveedor en uso. El nombre del modelo debe estar habilitado en tu cuenta y admitir herramientas. No hay cambio automático a otro proveedor.

| LLM_PROVIDER | LLM_MODEL | Configuración adicional |
|---|---|---|
| `ollama` | Nombre exacto de `ollama list`, por defecto `Qwen3.8:agent` | `OLLAMA_HOST` accesible por el bot. Usa `OLLAMA_THINK=0` si el modelo no admite este parámetro. |
| `openai` o `chatgpt` | ID de un GPT disponible en [Chat Completions](https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create) | `OPENAI_API_KEY`. Se usa la API, no la sesión web de ChatGPT. |
| `anthropic` o `claude` | ID de Claude de [Messages](https://platform.claude.com/docs/en/api/messages/create) | `ANTHROPIC_API_KEY` |
| `gemini` | ID de Gemini de [la interfaz compatible de Google](https://ai.google.dev/gemini-api/docs/openai) | `GEMINI_API_KEY` |
| `deepseek` | ID de [DeepSeek Chat Completions](https://api-docs.deepseek.com/) | `DEEPSEEK_API_KEY` |
| `compatible` | Modelo del servidor o pasarela | `LLM_BASE_URL` hasta el prefijo de API, p. ej. `http://host.docker.internal:1234/v1`. Se añade `/chat/completions`. `LLM_API_KEY` opcional. |

Ejemplo para un servidor local compatible que ya esté funcionando en el host de Docker. Sustituye el identificador por el que publica el servidor.

```dotenv
LLM_PROVIDER=compatible
LLM_MODEL=mi-modelo-con-herramientas
LLM_BASE_URL=http://host.docker.internal:1234/v1
RAG_ENABLED=0
```

El contenedor no instala un servidor de LLM. En Linux un servicio que escucha solo en el loopback del host puede ser inaccesible desde el puente de Docker. Usa una red privada y limita el acceso al puerto. Nunca publiques Ollama directamente en Internet. Para protocolos distintos de los indicados se requiere un adaptador o pasarela compatible.

El chat, las consultas auxiliares y la selección de ejercicios usan el mismo proveedor. La recuperación vectorial opcional sigue usando Chroma y `nomic-embed-text` en Ollama. Solo se activa con un índice disponible en `/app/data/chroma_db` y `RAG_ENABLED=1`. Las consultas de series por SQL funcionan sin ese índice. El piloto remoto puede arrancar con `RAG_ENABLED=0`.

**Privacidad.** Un proveedor remoto recibe el contexto enviado al modelo, que puede incluir historial, objetivos, molestias, transcripciones, métricas y resultados de herramientas. Usa datos ficticios hasta revisar consentimiento, retención y acceso a registros. El análisis de audio y video se ejecuta en el servidor. El bot conserva videos y exportaciones, y algunos logs aún contienen datos de usuario. Limita acceso, define caducidad y vigila el disco.

## Cómo funciona el ciclo

1. Python prepara el contexto y retira herramientas que dependen de índices ausentes o acciones que ya resolvió.
2. El modelo propone llamadas. Se normalizan alias y se comprueban nombres, campos, tipos y límites. La generación de planes admite una solicitud parcial con días y meta porque consulta el perfil y conserva la confirmación del plan existente.
3. El agente recibe resultados y errores para corregir argumentos o consultar datos faltantes. Las escrituras requieren llamadas nativas. Dentro del turno se omiten solicitudes idénticas de escritura. Si deja de haber novedades o se agota el presupuesto, la siguiente llamada solo redacta.
4. El revisor compara el borrador con los resultados, sin herramientas. Solo puede aprobar o proponer texto. Ante una revisión inválida conserva el borrador para los controles habituales de kilos, registros y estado del plan. El historial no guarda el intercambio del revisor.

Los valores por defecto son `AGENT_MAX_ROUNDS=3` (1–5), `AGENT_MAX_CALLS=8` (1–16 solicitudes de herramientas por turno, incluso duplicadas) y `AGENT_REVIEWS=1` (0–2). La charla casual y el onboarding omiten la revisión. Estos límites no incluyen clasificación, compresión, generación de planes ni rescates de redacción. El revisor puede equivocarse. La deduplicación en memoria no garantiza entrega única tras un reinicio.

## Prueba local sin publicar

Requisitos de la imagen — Linux amd64, Python 3.12, Docker Engine y Compose v2 o posterior. La descarga de dependencias requiere Internet. La prueba no utiliza tu `.env` ni envía mensajes.

```bash
bash deploy/probar_contenedor.sh
```

Para servir WhatsApp, configura `META_APP_SECRET`, `VERIFY_TOKEN`, `WHATSAPP_ACCESS_TOKEN` y `PHONE_NUMBER_ID` en `.env`, además del modelo. El ejemplo usa Graph API v25.0. Según el [calendario de Meta](https://developers.facebook.com/docs/graph-api/changelog/versions), v21.0 caduca el 21 de enero de 2027. Si ya tienes un archivo local, revisa su versión y prueba la migración en una app de ensayo.

```bash
chmod 600 .env
docker compose config -q
docker compose up -d --build
curl -f http://127.0.0.1:8000/healthz
docker compose ps
```

El puerto del host usa `PORT`, por defecto 8000. El contenedor escucha internamente en 8000 y fuerza producción. El endpoint de salud comprueba el proceso. No valida credenciales, acceso al modelo ni conectividad con Meta. En el primer audio Whisper descarga pesos a su caché. Los volúmenes conservan bases, planes, exportaciones y caché. `docker compose down` los conserva. Evita `down -v` si necesitas los datos.

Para reconstruir la lista de dependencias CPU usa Linux amd64 y Python 3.12 con `uv pip compile requirements-cpu.in --no-header --no-annotate -o requirements-cpu.txt`. La imagen convierte el clasificador a un formato de inferencia compatible con NumPy 1.26 por la dependencia de MediaPipe. El archivo original se conserva.

## AWS para una futura prueba autorizada

**Preparación sin desplegar.** Desde la raíz genera un paquete del último commit. Evita copiar el repositorio completo, que tiene archivos históricos de atletas. El paquete usa la lista permitida de `.dockerignore` y no incluye la carpeta Git, el entorno local ni expedientes.

```bash
python3 deploy/empaquetar.py /tmp/iron-piloto.tar.gz
tar -tzf /tmp/iron-piloto.tar.gz
```

**Solo cuando se autorice el gasto.** Usa un perfil de AWS CLI con permisos de CloudFormation y Lightsail, una clave SSH de Lightsail en la región y un dominio de prueba. No se usan cookies del navegador. Comprueba la identidad, la región y los precios vigentes antes de crear la pila.

```bash
export AWS_REGION=us-east-1
aws sts get-caller-identity
aws lightsail get-blueprints --query 'blueprints[?isActive && contains(name, `Ubuntu`)].[blueprintId,name]' --output table
aws lightsail get-bundles --query 'bundles[?isActive && ramSizeInGb==`8`].[bundleId,price,cpuCount,diskSizeInGb,supportedPlatforms]' --output table
```

Selecciona Ubuntu 24.04 LTS y el paquete Linux x86-64 con IPv4. La plantilla crea la instancia, la IP estática e instala Docker. Abre HTTP/HTTPS y restringe SSH a la IPv4 del administrador. Define las cuatro variables de los parámetros antes de ejecutar lo siguiente. La creación inicia la facturación.

```bash
aws cloudformation deploy --stack-name iron-piloto --template-file deploy/lightsail.yaml \
  --parameter-overrides BlueprintId="${BLUEPRINT:?}" BundleId="${BUNDLE:?}" \
  KeyPairName="${KEY_PAIR:?}" AdminIPv4="${ADMIN_IP:?}"
aws cloudformation describe-stacks --stack-name iron-piloto --query 'Stacks[0].Outputs'
scp -i "${SSH_KEY:?}" /tmp/iron-piloto.tar.gz "ubuntu@${IP:?}:"
ssh -i "$SSH_KEY" "ubuntu@$IP"
```

Apunta el registro DNS A del dominio a la IPv4 de salida. En la instancia configura secretos nuevos con un editor. Usa `DOMAIN` sin protocolo, el modelo del piloto y la firma de Meta. No pongas secretos en CloudFormation ni UserData.

```bash
cloud-init status --wait
mkdir -p ~/iron && cd ~/iron
tar -xzf ~/iron-piloto.tar.gz
umask 077
cp -n .env.example .env
nano .env
sudo docker compose -f compose.yaml -f deploy/compose.aws.yaml config -q
sudo docker compose -f compose.yaml -f deploy/compose.aws.yaml up -d --build
curl -f http://127.0.0.1:8000/healthz
```

Caddy publica únicamente `/healthz` y `/api/v1/webhook`. Verifica HTTPS y que un POST sin firma devuelva 403 antes de registrar `https://tu-dominio/api/v1/webhook` en Meta. Para actualizar, conserva el directorio y los volúmenes, respalda los datos con el servicio detenido y vuelve a ejecutar Compose con los dos archivos. Para volver atrás reconstruye la imagen del commit anterior compatible con el esquema.

**Cierre del piloto.** Detener la instancia sigue generando cargos. Antes de eliminar la pila, desconecta el webhook y exporta o respalda los volúmenes. La eliminación destruye el disco. Verifica después que la IP y cualquier copia adicional ya no generen cobros. Consulta las [condiciones de facturación de Lightsail](https://aws.amazon.com/lightsail/faq/) y la [referencia de CloudFormation](https://docs.aws.amazon.com/AWSCloudFormation/latest/TemplateReference/aws-resource-lightsail-instance.html).
