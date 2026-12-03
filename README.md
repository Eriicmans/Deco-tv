# Deco TV IPTV

Sistema que convierte un portátil **HP Pavilion Sleekbook 15** (Intel Core i3-3217U, 6 GB RAM, HDD `/dev/sda`, Linux Mint 22.3 Xfce) en un decodificador IPTV autónomo conectado por HDMI con la tapa cerrada y controlado desde el móvil.

---

## Estructura del repositorio

```text
deco-tv/
├── iptv_box/
│   ├── server.py          # Servidor HTTP (:8080) y rutas REST/estáticos
│   ├── controller.py      # Orquestador principal (prebuffer Ace Stream, estado, auto-suspensión)
│   ├── channels.py        # Parser de listas .m3u, agrupación de duplicados y favoritos
│   ├── mpv_client.py      # Control de mpv (subproceso, IPC Unix, pistas de audio y overlays ASS)
│   ├── system_control.py  # Integración OS Linux (volumen pactl, ayuda agy, suspender/apagar)
│   ├── metrics.py         # Telemetría de hardware leyendo /proc y /sys sin tocar HDD
│   ├── config.py          # Configuración central, rutas, variables de entorno e IP local
│   ├── agenda.py          # Caché y parseo de agenda deportiva
│   ├── scores.py          # Marcadores en directo (ESPN)
│   ├── tv_window.py       # Ventana kiosco GTK3 + WebKit2GTK 4.1 efímera (sin caché en disco)
│   ├── iniciar_deco.sh    # Script de arranque gráfico (HDMI + servicio + ventana TV)
│   └── static/
│       ├── tv.html        # Estructura HTML de la pantalla TV
│       ├── remote.html    # Estructura HTML del mando web móvil
│       ├── css/           # Hojas de estilo separadas (tv.css, remote.css)
│       ├── js/            # Lógica cliente separada (tv.js, remote.js)
│       └── wallpapers/    # Fondos de pantalla rotativos de la TV
├── tests/
│   └── test_deco_tv.py    # Tests unitarios y de API HTTP (solo librería estándar)
├── actualizar_canales.py  # Extractor automático de canales desde markellinks.app
├── configurar_hdmi.sh     # Configuración de salida/audio HDMI y desactivación de DPMS
├── system/                # Plantillas de servicios y configuración del sistema
│   ├── iptv-deco.service
│   ├── iptv-deco.desktop
│   ├── 99-iptv-lid-ignore.conf
│   ├── 99-iptv-usb-wakeup.rules
│   ├── 99-iptv-hdmi-resume
│   ├── instalar_suspension_usb.sh
│   ├── actualizar-canales
│   ├── crontab.example
│   └── docker-acestream.sh
├── AGENTS.md              # Reglas del proyecto para asistentes IA
└── README.md
```

---

## 1. Arquitectura y componentes activos

### A. Motor Ace Stream (Docker + caché en RAM)
- **Contenedor:** `acestream-engine` (`ghcr.io/martinbjeldbak/acestream-http-proxy:latest`)
- **Script de despliegue:** `system/docker-acestream.sh`
- **Puertos:** `127.0.0.1:6878` (API HTTP local) y `8621/tcp`, `8621/udp` (P2P entrante).
- **Protección de HDD:** Caché montada en RAM (`tmpfs` de `1536m` en `/home/appuser/.ACEStream/cache` y `256m` en `/tmp`), `EXTRA_FLAGS="--live-cache-type memory"` y límite `--memory=2g`.

### B. Extractor automático de canales (`markellinks.app`)
- **Script:** `actualizar_canales.py` (instalado como `/usr/local/bin/actualizar-canales`).
- **Lista generada:** `~/canales.m3u` (configurable con `IPTV_M3U_PATH`).
- **Protección:** Escritura atómica; si obtiene 0 canales o falla la web, conserva el `canales.m3u` anterior intacto.
- **Cron:** `system/crontab.example` (al reiniciar y cada 6 horas).

### C. Interfaz propia minimalista (`iptv_box`) + `mpv`
- `iptv_box/server.py`: Backend HTTP (`0.0.0.0:8080`) + control IPC de `mpv` (`/tmp/iptv-mpv.sock`) + prebuffer inteligente con `format=json` (`stat_url`) y timeout de 10s + control de volumen `pactl`.
- `iptv_box/tv_window.py`: Ventana kiosco GTK3 + WebKit2GTK 4.1 efímera. Salir con `Ctrl+Q` o `Alt+F4`.
- `iptv_box/static/tv.html` y `iptv_box/static/remote.html`: Interfaz de TV y mando móvil.
- Servicio systemd de usuario: `system/iptv-deco.service`.

### D. Asistencia remota desde el móvil (`Ayuda OFF` / `Ayuda ON`)
- Botón toggle en la cabecera del mando móvil para iniciar/detener `agy remote-control` bajo demanda sin consumir recursos cuando está apagado.

### E. Comportamiento de decodificador
- **Autologin:** `/etc/lightdm/lightdm.conf` (`autologin-user=ericm`).
- **Tapa cerrada:** `system/99-iptv-lid-ignore.conf` en `/etc/systemd/logind.conf.d/` + `xfce4-power-manager`.
- **Pantalla y audio HDMI:** `configurar_hdmi.sh`.
- **Suspensión + despertar por ratón USB:** Desde el botón de energía del mando móvil se puede elegir **Suspender** (`/api/suspend`, ~1–2 W y sin calor) o **Apagar del todo** (`/api/poweroff`). Para habilitar el despertar con ratón inalámbrico USB y restaurar el HDMI automáticamente al reanudar, ejecutar una vez en el Deco TV:
  ```bash
  sudo bash system/instalar_suspension_usb.sh
  ```
- **Autostart gráfico:** `system/iptv-deco.desktop` en `~/.config/autostart/`.

---

## 2. Desarrollo desde otros dispositivos

No necesitas necesariamente una máquina virtual para desarrollar la mayor parte del proyecto:

- **Desarrollo rápido (UI web, API y extractor de canales):**
  Funciona en cualquier PC con Python 3 (Linux, macOS o Windows/WSL2):
  ```bash
  git clone https://github.com/Eriicmans/Deco-tv.git
  cd Deco-tv
  pip install qrcode
  python3 actualizar_canales.py
  python3 iptv_box/server.py
  ```
  Luego abre en tu navegador:
  - Mando móvil: `http://127.0.0.1:8080/`
  - Pantalla TV: `http://127.0.0.1:8080/tv`

- **Pruebas completas con reproducción y ventana kiosco (Linux o Máquina Virtual):**
  Si quieres probar también `mpv`, `tv_window.py` (GTK3 + WebKit2GTK), `systemd` y `acestream-engine`, usa un Linux o una VM (por ejemplo, Linux Mint / Ubuntu):
  ```bash
  sudo apt install mpv python3-gi gir1.2-gtk-3.0 gir1.2-webkit2-4.1 python3-qrcode docker.io
  bash system/docker-acestream.sh
  ```

---

## 3. Comandos útiles de diagnóstico en el Deco TV

```bash
# Estado general del Deco TV
systemctl --user status iptv-deco.service antigravity-cli-daemon.service --no-pager
docker ps -f name=acestream-engine
curl -sS "http://127.0.0.1:6878/webui/api/service?method=get_version"
curl -sS http://127.0.0.1:8080/api/status

# Actualizar canales manualmente
actualizar-canales

# Reiniciar la interfaz del Deco TV
systemctl --user restart iptv-deco.service
journalctl --user -u iptv-deco.service -n 50 --no-pager
```
