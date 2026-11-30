#!/bin/bash
# Script de detección de pantalla HDMI, audio HDMI y desactivación de DPMS/salvapantallas
# para convertir el portátil HP en decodificador IPTV con la tapa cerrada.

export DISPLAY="${DISPLAY:-:0.0}"

# Esperar brevemente a que X11 y PipeWire terminen de inicializarse al arrancar sesión
sleep 2

# 1. Desactivar salvapantallas y apagado automático de pantalla (DPMS)
xset s off 2>/dev/null || true
xset -dpms 2>/dev/null || true
xset s noblank 2>/dev/null || true

# 2. Detectar salidas de vídeo mediante xrandr
XRANDR_OUT="$(xrandr --query 2>/dev/null || true)"
HDMI_OUT="$(echo "$XRANDR_OUT" | awk '/^HDMI.* connected/{print $1; exit}')"
INTERNAL_OUT="$(echo "$XRANDR_OUT" | awk '/^(LVDS|eDP).* connected/{print $1; exit}')"

# 3. Comprobar estado de la tapa del portátil
LID_CLOSED=0
for lid_file in /proc/acpi/button/lid/*/state; do
    if [ -r "$lid_file" ] && grep -qi "closed" "$lid_file"; then
        LID_CLOSED=1
        break
    fi
done

# 4. Configurar pantallas según presencia de HDMI y estado de la tapa
if [ -n "$HDMI_OUT" ]; then
    # Comprobar si el televisor soporta 1920x1080 (priorizando 50 Hz para TV europea); si no, usar --auto
    if echo "$XRANDR_OUT" | awk -v out="$HDMI_OUT" '$1==out{f=1;next} /^[^ ]/{f=0} f && $1=="1920x1080" && $0 ~ /50\.00/{found=1} END{exit !found}'; then
        HDMI_MODE="--mode 1920x1080 --rate 50.00"
    elif echo "$XRANDR_OUT" | awk -v out="$HDMI_OUT" '$1==out{f=1;next} /^[^ ]/{f=0} f && $1=="1920x1080"{found=1} END{exit !found}'; then
        HDMI_MODE="--mode 1920x1080"
    else
        HDMI_MODE="--auto"
    fi

    if [ -n "$INTERNAL_OUT" ]; then
        # Con HDMI conectado: apagar pantalla interna (esté la tapa abierta o cerrada)
        # para evitar solapamiento en +0+0 (1280x720 sobre 1920x1080) al abrir en pantalla completa
        xrandr --output "$HDMI_OUT" $HDMI_MODE --primary --pos 0x0 --output "$INTERNAL_OUT" --off
    else
        xrandr --output "$HDMI_OUT" $HDMI_MODE --primary --pos 0x0
    fi

    # 5. Enrutar el audio automáticamente por HDMI en PipeWire / PulseAudio
    if command -v pactl >/dev/null 2>&1; then
        CARD="$(pactl list short cards 2>/dev/null | awk '/alsa_card/{print $2; exit}')"
        if [ -n "$CARD" ]; then
            pactl set-card-profile "$CARD" output:hdmi-stereo 2>/dev/null \
                || pactl set-card-profile "$CARD" output:hdmi-stereo+input:analog-stereo 2>/dev/null \
                || true
            sleep 1
            HDMI_SINK="$(pactl list short sinks 2>/dev/null | awk '/hdmi/{print $2; exit}')"
            if [ -n "$HDMI_SINK" ]; then
                pactl set-default-sink "$HDMI_SINK" 2>/dev/null || true
                pactl set-sink-mute "$HDMI_SINK" 0 2>/dev/null || true
            fi
        fi
    fi
elif [ -n "$INTERNAL_OUT" ]; then
    # Sin HDMI conectado: asegurar que la pantalla interna esté activa
    xrandr --output "$INTERNAL_OUT" --auto --primary
fi
