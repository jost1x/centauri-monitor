# Telegram Printer Monitor

Bot privado para monitorear una Elegoo Centauri Carbon original (CC1) en la
misma red que un servidor Linux. Usa SDCP para leer estado y ejecutar controles,
y obtiene una captura de la cámara integrada.

## Funciones

- `/estado`: estado, archivo, porcentaje, capas, tiempo transcurrido/restante
  estimado y temperaturas actuales/objetivo. Reintenta hasta 3 veces ante
  fallos transitorios, con pausas de 1 y 2 segundos. Responde desde el estado
  recibido por el monitor mientras tenga menos de 60 segundos; después consulta
  de nuevo la impresora y, si no responde, indica cuándo fue el último contacto.
  El monitor solicita actualizaciones SDCP cada 10 segundos.
  Durante una pausa del monitor muestra el último estado guardado y su edad sin
  abrir SDCP. Al vencer el TTL, el monitor consulta una vez y luego refresca
  cada 3 minutos mientras siga pausado; usa `/estado ahora` para forzar una
  consulta puntual.
- `/foto`: captura actual de la cámara, con hasta 3 intentos ante fallos
  transitorios. Las operaciones de foto y video se serializan para no abrir
  varias conexiones de cámara a la vez.
- `/video [segundos]`: avisa al iniciar, graba y envía un clip MP4; también
  pausa la suscripción SDCP durante la captura y la reanuda al terminar, y
  reintenta una vez, tras 10 segundos, ante fallos transitorios. Si omites la
  duración usa `VIDEO_DURATION_SECONDS` (8 segundos por defecto). Admite de 3 a
  30 segundos.
- `/pausar` y `/reanudar`: control de impresión.
- `/detener`: pide confirmación antes de detener.
- `/pausar_monitor [minutos]`: cierra temporalmente la suscripción continua
  SDCP. Se pausa 30 minutos por defecto y luego se reconecta automáticamente;
  admite entre 1 y 1440 minutos. `/estado` y los controles siguen haciendo
  consultas puntuales si se solicitan explícitamente; `/estado` usa el estado
  guardado y `/estado ahora` fuerza una lectura.
- Envía avisos a los chats autorizados cuando comienza una impresión, termina o
  la impresora reporta un error o se detiene. Al comenzar, intenta adjuntar la
  miniatura renderizada por la impresora cuando está disponible. También avisa
  cuando pierde la conexión con la impresora y cuando la recupera. Avisa tras
  tres fallos consecutivos, con reintentos de 5 a 60 segundos y un máximo de
  una alerta de caída cada 10 minutos.
- `/start` muestra un teclado persistente con accesos directos a los comandos.
- Solo responde a los chat IDs incluidos en `ALLOWED_CHAT_IDS`.

## Estructura

- `config.py`: carga Dynaconf y valida la configuración con Pydantic.
- `printer.py`: adapta las operaciones de `pycentauri`.
- `printer_status.py`: centraliza los estados y el formato de la impresora.
- `handlers.py`: procesa comandos y respuestas de Telegram; define las reglas
  de los controles en una tabla.
- `monitor.py`: observa la impresión y envía avisos.
- `bot.py`: registra handlers y ejecuta el polling.
- `main.py`: punto de entrada.

## Desarrollo

Usa Python 3.14.11 (fijado en `.python-version`). Instala las dependencias de
desarrollo y ejecuta los chequeos:

```sh
uv sync --group dev
uv run pre-commit install
uv run pre-commit run --all-files
uv run pyright
uv run pytest
```

## Despliegue con Docker Compose

1. En la impresora, habilita Wi-Fi y reserva su dirección IP en el router.
2. Crea el bot con Telegram `@BotFather` y copia el token.
3. Copia y configura `.env`:

   ```sh
   cp .env.example .env
   ```

   Completa `TELEGRAM_BOT_TOKEN` y `PRINTER_HOST`. Deja `ALLOWED_CHAT_IDS`
   vacío durante la primera ejecución.
4. Construye y arranca el contenedor:

   ```sh
   docker compose up -d --build
   ```

5. En Telegram, envíale `/id` y copia el número que responde a
   `ALLOWED_CHAT_IDS` en `.env`. Reinicia el contenedor:

   ```sh
   docker compose restart
   ```

FFmpeg viene instalado en la imagen para habilitar `/video`. Comandos útiles:

```sh
docker compose logs -f
docker compose down
```

El contenedor carga `.env` con Dynaconf, valida la configuración con Pydantic y
escribe logs con Loguru. `uv.lock` fija las dependencias instaladas durante el
build. El bot usa polling de Telegram, así que el servidor solo necesita
conexiones salientes; no hay que publicar puertos. La cámara usa un stream MJPEG
en `http://<IP-de-impresora>:3031/video`, que se codifica localmente a MP4.
Puedes cambiar la duración con `VIDEO_DURATION_SECONDS` (entre 3 y 30 segundos)
y la ruta de FFmpeg con `FFMPEG_PATH`. Por ejemplo, `/video 15` envía un clip de
15 segundos; `/video` usa el valor configurado. `TIMEZONE` define la zona
horaria de la marca temporal de `/estado` (por defecto, `America/Santiago`).

## Notas

Este primer corte está dirigido a la Centauri Carbon original. Usa SDCP en el
puerto 3030 y la cámara MJPEG en el 3031. Centauri Carbon 2 tiene otro protocolo
y no es compatible con esta configuración. La librería `pycentauri` documenta
los comandos SDCP usados aquí; las versiones de firmware pueden cambiar el
comportamiento.
