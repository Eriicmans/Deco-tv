#!/bin/bash
# Instala y activa la suspensión S3 con despertar por ratón/receptor USB
# y restauración automática de HDMI/audio al despertar en el Deco TV.
#
# Uso:
#   sudo bash system/instalar_suspension_usb.sh

set -euo pipefail

if [ "${EUID:-$(id -u)}" -ne 0 ]; then
    echo "Ejecuta este script con sudo: sudo bash $0" >&2
    exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TARGET_USER="${SUDO_USER:-ericm}"
TARGET_UID="$(id -u "$TARGET_USER")"

echo "==> 1. Instalando regla udev para despertar por ratón/teclado USB HID..."
install -m 644 "$SCRIPT_DIR/99-iptv-usb-wakeup.rules" /etc/udev/rules.d/99-iptv-usb-wakeup.rules
udevadm control --reload-rules
udevadm trigger --subsystem-match=usb --action=change || true

# Activar también de inmediato en cualquier dispositivo USB HID ya conectado
for iface in /sys/bus/usb/devices/*:*; do
    [ -f "$iface/bInterfaceClass" ] || continue
    if [ "$(cat "$iface/bInterfaceClass" 2>/dev/null || true)" = "03" ]; then
        # En sysfs, el dispositivo padre es la parte antes de ':'
        dev_path="/sys/bus/usb/devices/${iface##*/}"
        dev_path="${dev_path%:*}"
        if [ -w "$dev_path/power/wakeup" ]; then
            echo enabled > "$dev_path/power/wakeup"
            prod="$(cat "$dev_path/product" 2>/dev/null || echo 'USB HID')"
            echo "   ✓ Wakeup activado ahora en: $prod ($dev_path)"
        fi
    fi
done

echo "==> 2. Instalando hook de restauración HDMI/audio tras suspensión..."
install -m 755 "$SCRIPT_DIR/99-iptv-hdmi-resume" /usr/lib/systemd/system-sleep/99-iptv-hdmi-resume

echo "==> 3. Desactivando bloqueo de pantalla al suspender en Xfce (usuario: $TARGET_USER)..."
if command -v xfconf-query >/dev/null 2>&1; then
    su - "$TARGET_USER" -c "DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/$TARGET_UID/bus xfconf-query -c xfce4-power-manager -p /xfce4-power-manager/lock-screen-suspend-hibernate -n -t bool -s false" 2>/dev/null \
        || echo "   (Aviso: no se pudo aplicar xfconf-query ahora; se puede desactivar en Energía de Xfce)"
fi

echo "==> 4. Estado actual de controladores USB en /proc/acpi/wakeup:"
if [ -r /proc/acpi/wakeup ]; then
    grep -E '^(EHC|XHC|USB|OHC)' /proc/acpi/wakeup || true
fi

echo
echo "Listo. Prueba ahora desde el mando móvil: botón de energía -> 'Suspender (recomendado)'."
echo "Al suspenderse, haz clic con el ratón inalámbrico USB para comprobar que despierta."
echo "Nota: si no despierta, prueba otro puerto USB (algunos HP solo alimentan USB 2.0 en suspensión)"
echo "      o activa 'USB Wake' / 'USB Charging' en la BIOS del portátil."
