# MusicToTab — Separación y transcripción musical desde audio

Procesa grabaciones MP3/WAV/FLAC mediante dos funcionalidades independientes. El tipo se elige al
crear el proyecto, queda fijado durante toda su vida y determina por completo su workspace:

- **Separación de pistas de audio:** BS-RoFormer produce voz, piano, bajo, batería, guitarra y
  resto. Sobre el stem `Guitar`, Mel-Band RoFormer puede producir además `Lead guitar` y
  `Rhythm guitar`. El mixer reproduce varias pistas simultáneamente y permite exportar cada stem
  a MP3.
- **Transcripción a MIDI:** MuScriptor `medium` transcribe la mezcla completa o un stem de audio;
  al partir de un stem sólo publica la familia instrumental seleccionada.

- **Diseño técnico:** [MusicToTabDesign.html](MusicToTabDesign.html)
- **Plan de desarrollo y progreso:** [PLAN.md](PLAN.md)
- **Decisiones de arquitectura:** [docs/adr/](docs/adr/)

## Estado del prototipo

Los trabajos son asíncronos, idempotentes, cancelables y reanudables, con progreso por SSE. La
separación usa el pipeline corto `preprocess → separate`; no crea pistas MIDI. La transcripción
directa omite BS-RoFormer y continúa por análisis, inferencia, notación y publicación.

En local, la UI usa BS-RoFormer-SW para separar seis fuentes y MuScriptor `medium` para todas las
transcripciones, aprovechando CPU y los cores configurados. El perfil `fast` HPSS se conserva sólo
para pruebas de arquitectura. `quality` se instala con `uv sync --group quality`, requiere el
los checkpoints precargados y usa un worker de concurrencia uno. El perfil Azure/GPU está desplegado en
Spain Central sobre una T4 desasignable, con runtime por motor e
imagen generalizada `mtt_gpu_runtime_generalized/2.0.0`. El entorno local mantiene CPU y todos los
cores configurados; no depende de Azure ni de CUDA.

La optimización de arranque Azure está cerrada para el prototipo: 30/30 ciclos fríos correctos y
trabajo→inferencia p95 de 81,1 s en separación y 98,8 s en MuScriptor. La VM
se desasigna tras cinco minutos reales sin demanda. Véase el
[informe de fase 7](docs/FASE_7_VALIDACION_FINAL_GPU_AZURE.md).

El modo multiinstrumento usa **MuScriptor medium**: transcribe directamente la mezcla y crea
una pista por cada instrumento detectado, sin separar stems. Se ejecuta en un servicio local CPU
aislado para no mezclar dependencias ni pesos con los workers existentes (ADR-0015).

## Estructura

```
apps/web              Frontend Next.js (proyectos, subida, progreso, stems, MIDI/partitura)
apps/api              API FastAPI (auth, proyectos, trabajos, pistas, exportaciones)
services/orchestrator Máquina de estados + seis etapas y workers separados por cola
services/worker-*     Documentación de los pools fast, quality CPU y publicación
packages/core         Configuración, modelos SQLAlchemy, storage Azure Blob/S3/local, trabajos
packages/music-schema Esquema de eventos musicales (fuente de verdad, ADR-0003)
packages/model-adapters Interfaces y adaptadores de separación/análisis/transcripción (ADR-0005)
packages/notation-engine Limpieza, cuantización a rejilla y exportación MIDI
packages/observability Logging JSON con trace_id propagado API → cola → worker
infrastructure/migrations Alembic
tests/integration     E2E en proceso (SQLite + almacén local) y prueba de humo contra despliegue real
docs/                 ADRs, API, model cards
```

La preparación cloud se documenta en
[ADR-0016](docs/adr/ADR-0016-azure-con-gpu-elastica.md) y en el
[runbook Azure](docs/runbooks/azure-code-readiness.md). No modifica los comandos ni defaults CPU
de esta sección.

## Requisitos

- Python 3.12 + [uv](https://docs.astral.sh/uv/)
- Node 20 + npm
- Docker + Docker Compose (WSL2 en Windows)

No hace falta FFmpeg: la decodificación usa `libsndfile` (incluida en el wheel de `soundfile`).

## Arranque en local

```bash
# 1. Infraestructura (PostgreSQL, Redis, MinIO)
docker compose up -d --wait db redis minio

# 2. Dependencias Python (workspace completo)
uv sync

# 3. Migraciones y usuario de desarrollo (dev@example.com / devpassword)
uv run alembic -c infrastructure/migrations/alembic.ini upgrade head
uv run python infrastructure/migrations/seed_dev.py

# 4. API (http://localhost:8000, docs en /docs)
uv run uvicorn api.main:app --reload --port 8000

# 5. Worker de la canalización (en otra terminal)
uv run arq mtt_orchestrator.worker.WorkerSettings

# 6. Frontend (http://localhost:3000, en otra terminal)
cd apps/web && npm install && npm run dev
```

Todo en contenedores (API y worker incluidos): `docker compose up --build`.

Con `make`: `make infra`, `make migrate`, `make seed`, `make api`, `make worker`, `make web`.

### Modo de prueba sin autenticación

Para prototipos locales o despliegues etiquetados explícitamente como `test` puede configurarse
`MTT_AUTH_DISABLED=True` en `.env` y
`NEXT_PUBLIC_AUTH_DISABLED=true` en `apps/web/.env.local`, reiniciando API y frontend. La API usa
`dev@example.com` como propietario técnico y omite cookie, Bearer y CSRF; la UI entra directamente
en Proyectos. El validador rechaza este bypass fuera de entornos `local`/`test`/`dev`. Para volver
al flujo normal, poner ambos valores a `False` y reiniciar. En una imagen web Azure,
`NEXT_PUBLIC_AUTH_DISABLED` se fija durante el build, no sólo como app setting de runtime.

### MuScriptor directo en CPU (opcional)

1. Aceptar la licencia de pesos CC BY-NC 4.0 en
   [MuScriptor/muscriptor-medium](https://huggingface.co/MuScriptor/muscriptor-medium).
2. Autenticar el host sin guardar tokens en el repositorio: `uvx hf auth login`.
3. Arrancar el servicio en otra terminal:

   ```powershell
   uvx muscriptor serve --model medium --device cpu --host 127.0.0.1 --port 8222
   ```

4. Configurar `MTT_MUSCRIPTOR_ENABLED=True`, mantener
   `MTT_MUSCRIPTOR_BASE_URL=http://127.0.0.1:8222` y reiniciar API/worker.

La UI sólo habilita este motor si su `/health` responde. La primera ejecución descarga los pesos
autorizados y los cachea fuera del proyecto. El modelo procesa una transcripción a la vez y puede
ser sensiblemente más lento que tiempo real en CPU.

### Pedir resultados

En el proyecto, «Now I want…» pide un resultado (una versión para piano, la partitura de un instrumento o las pistas separadas)
y la API hace solo los pasos que falten; antes de empezar dice cuáles son y cuánto tardan. «I want to change…» cambia algo ya
hecho, avisando de lo que sustituye. Se puede pedir con otra cosa en marcha: se pone a la cola. De cada partitura se guarda
también la versión anterior.

### Tocar con la partitura

«Play along» enseña la línea que toca y la siguiente, con una barra que avanza con la grabación, y suenan las pistas elegidas.
Empieza marcando un compás entero. Usa el mismo grabado que el PDF, así que los compases están en las mismas líneas.

### Versiones para piano

Con la canción transcrita, «Now I want… › Play it on the piano» genera pistas nuevas para tocarla con un solo piano: se eligen la mano
derecha, la izquierda, la forma de los acordes, el nivel de dificultad, el tono y el tempo. Los acordes se detectan y van
cifrados sobre la partitura. El tono también se puede cambiar por separado en el MP3 y en el MIDI y PDF.

La melodía sale de la pista de voz: con coros puede saltar de una voz a otra.

### Compás

Los pulsos y el compás (4/4, 3/4, 6/8, 5/4 o 7/4) se detectan con [beat_this](https://github.com/CPJKU/beat_this), que
va en el grupo de dependencias `quality`; los pesos se buscan en `MTT_BEAT_THIS_CHECKPOINT` y `Dockerfile.quality` ya los
trae. Sin ellos los pulsos salen de `librosa` y siempre es 4/4. También se puede elegir a mano al transcribir y al crear
una versión para piano. Es uno para toda la canción y, ante la duda, 4/4.
El compás de lo ya transcrito se puede cambiar con «I want to change… › The time signature»: reescribe las pistas desde las notas
guardadas, en segundos y sin volver a pasar los modelos.

### Imagen de MuScriptor para CPU (opcional)

Incluye además el modelo de piano (`/transcribe/piano`), que `muscriptor serve` a secas no tiene:

```bash
docker build -t muscriptor-cpu -f services/orchestrator/Dockerfile.muscriptor-cpu .
docker run -p 127.0.0.1:8222:8222 -e HF_TOKEN -v muscriptor:/models muscriptor-cpu
```

### Separación con OpenVINO (opcional)

`Dockerfile.quality` con `--build-arg OPENVINO=1` y `MTT_OPENVINO_DEVICE=GPU` (Intel) o `=CPU`. Sin la variable, o si
algo falla, separa PyTorch como siempre.

### Sin MinIO (opcional)

`MTT_STORAGE_BACKEND=local` y `MTT_LOCAL_STORAGE_PUBLIC_BASE` con la ruta de `/v1/storage` que ve el navegador. API y
workers tienen que compartir ese directorio.

## Verificación

```bash
uv run pytest              # unitarios + E2E con canción sintética (no necesita Docker)
uv run ruff check .        # lint
make typecheck             # mypy
curl http://localhost:8000/readyz     # readiness (BD + Redis)
```

Prueba de humo contra el despliegue real (API + worker + MinIO): sube una canción sintética,
transcribe bajo y batería y descarga el MIDI.

```bash
uv run python tests/integration/live_smoke.py
```

Con MuScriptor habilitado y su servicio en el puerto 8222, la variante directa comprueba además
la omisión de separación, detección automática de pistas, eventos persistidos y MIDI descargable:

```bash
uv run python tests/integration/live_muscriptor_smoke.py
```

Flujo manual por API (ver `/docs` para el contrato completo; omitir el paso 1 cuando
`MTT_AUTH_DISABLED=True`):

1. Obtener la credencial de Google Identity Services en el navegador y enviarla a
   `POST /v1/auth/google` → cookie de sesión (o Bearer para clientes API). El login local por
   contraseña sólo está disponible en desarrollo/pruebas.
2. `POST /v1/projects` con `rights_confirmed: true`. Cada proyecto es un workspace asociado a un
   único audio; no se fija a una operación.
3. `POST /v1/projects/{id}/uploads` → `PUT` del fichero a `upload_url` →
   `POST /v1/projects/{id}/uploads/{asset_id}/complete`.
4. Ejecutar `POST /v1/projects/{id}/separations` sobre el original o
   `POST /v1/projects/{id}/transcriptions` sobre el original o un stem, con
   `transcription_engine: muscriptor` (cabecera `Idempotency-Key` opcional). Cada ejecución
   sustituye los resultados anteriores de su familia.
5. `GET /v1/jobs/{job_id}` o SSE autenticado por cookie en `GET /v1/jobs/{job_id}/events`.
6. `GET /v1/projects/{id}/tracks`, `GET /v1/score-versions/{id}/events`,
   `GET /v1/projects/{id}/exports` (URLs de descarga firmadas).

### Calidad de la partitura

`tests/notation-evaluation` compara la partitura generada con la impresa de la misma obra
([ASAP](https://github.com/fosfrancesco/asap-dataset), piano clásico):

```bash
git clone --depth 1 https://github.com/fosfrancesco/asap-dataset /tmp/asap
uv run python tests/notation-evaluation/evaluate.py /tmp/asap --split dev
```

## Variables de entorno

Copiar [.env.example](.env.example) a `.env`. Prefijo `MTT_` para todas las variables.
