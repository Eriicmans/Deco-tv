# Contexto del Workspace `/home/ericm` (Deco TV IPTV)

Este equipo (HP Pavilion Sleekbook 15, i3-3217U, 6 GB RAM, HDD `/dev/sda`, Linux Mint 22.3 Xfce) está configurado como un **decodificador IPTV autónomo ("Deco TV")** conectado por HDMI con la tapa bajada.

Antes de modificar cualquier servicio o archivo del decodificador, lee la documentación completa en `/home/ericm/iptv_box/README.md`.

## Reglas clave del proyecto
- **Proteger el disco mecánico (HDD):** No mover la caché de Ace Stream ni logs pesados al disco duro. `acestream-engine` debe mantener su caché en `tmpfs` (RAM) y `--live-cache-type memory`.
- **Tapa cerrada y pantalla:** No reactivar la suspensión por cierre de tapa (`logind.conf` y `xfce4-power-manager`), DPMS ni `light-locker`/`xscreensaver`.
- **Interfaz principal:** El arranque automático usa `/home/ericm/iptv_box/iniciar_deco.sh` + `iptv-deco.service` (`mpv` + mando web en puerto `8080` + QR en `/api/qr.svg` + botón `Ayuda OFF/ON` para `agy remote-control`). Kodi ya no se usa.
- **Extractor de canales:** `/home/ericm/actualizar_canales.py` (comando `actualizar-canales`) genera `/home/ericm/canales.m3u` y no debe sobrescribir una lista válida si la descarga falla o devuelve 0 canales.
