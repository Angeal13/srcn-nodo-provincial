#!/bin/bash
# ╔══════════════════════════════════════════════════════════════════╗
# ║  BIOKO HEALTH — Instalación Nodo Provincial                     ║
# ║                                                                  ║
# ║  Un nodo por provincia. Instalar en el mini-PC de la sede       ║
# ║  provincial (hospital principal de la capital de provincia).     ║
# ║                                                                  ║
# ║  Uso: sudo bash instalar.sh                                      ║
# ║                                                                  ║
# ║  Este nodo:                                                      ║
# ║    ✓ Recibe datos de todas las instalaciones de la provincia     ║
# ║    ✓ Sirve expedientes a hospitales y clínicas (intranet)        ║
# ║    ✓ Enruta solicitudes entre provincias (internet, bajo demanda)║
# ║    ✓ Dashboard epidemiológico para el Ministerio (solo lectura)  ║
# ╚══════════════════════════════════════════════════════════════════╝
set -euo pipefail

VERDE='\033[0;32m'; AMARILLO='\033[1;33m'; ROJO='\033[0;31m'; NC='\033[0m'
ok()   { echo -e "${VERDE}✓ $1${NC}"; }
info() { echo -e "${AMARILLO}→ $1${NC}"; }
err()  { echo -e "${ROJO}✗ $1${NC}"; exit 1; }

[[ $EUID -ne 0 ]] && err "Ejecutar como root: sudo bash instalar.sh"
[[ ! -f "run.py" ]] && err "Ejecutar desde el directorio raíz del proyecto."

APP_DIR="/opt/bioko_health"
LOG_DIR="/var/log/bioko_health"
SERVICE_USER="bioko"

echo ""
echo "╔══════════════════════════════════════════════════════════╗"
echo "║  BIOKO HEALTH — Nodo Provincial · Instalación           ║"
echo "╚══════════════════════════════════════════════════════════╝"
echo ""
echo "  Plantillas de configuración disponibles:"
ls deploy/provincia/*.template 2>/dev/null | while read f; do
    echo "    → $(basename $f)"
done
echo ""
read -p "  Provincia a instalar (BIOKO/LITORAL/CENTROSUR/KIENTEM/WELENZAS): " PROV
PROV=$(echo "$PROV" | tr '[:lower:]' '[:upper:]')
ENV_TEMPLATE="deploy/provincia/env_${PROV}.template"
[[ ! -f "$ENV_TEMPLATE" ]] && err "No existe plantilla para provincia: $PROV"

# ── Detectar interfaces de red ─────────────────────────────────
info "Detectando interfaces de red..."
INTERFACES=($(ip -o link show | awk -F': ' '{print $2}' | grep -v lo))
echo ""
for i in "${!INTERFACES[@]}"; do
    IP_IF=$(ip -4 addr show "${INTERFACES[$i]}" 2>/dev/null | grep -oP '(?<=inet )\S+' | cut -d/ -f1 || echo "sin IP")
    printf "    [%d] %-12s  %s\n" "$i" "${INTERFACES[$i]}" "$IP_IF"
done
echo ""
read -p "  Interfaz para instalaciones de la provincia (intranet): " LAN_IDX
LAN_IFACE="${INTERFACES[$LAN_IDX]}"
read -p "  IP estática para este nodo en la intranet provincial: " PROV_IP

read -p "  ¿Hay segunda interfaz para internet (inter-provincial)? (s/N): " HAS_WAN
if [[ "$HAS_WAN" == "s" || "$HAS_WAN" == "S" ]]; then
    read -p "  Interfaz internet/WAN: " WAN_IDX
    WAN_IFACE="${INTERFACES[$WAN_IDX]}"
fi

# ── Dependencias ───────────────────────────────────────────────
info "Instalando dependencias..."
apt-get update -qq
apt-get install -y -qq \
    python3 python3-pip python3-venv \
    nginx mysql-server \
    libmysqlclient-dev pkg-config build-essential \
    dnsmasq ufw curl net-tools
ok "Dependencias instaladas."

# ── IP estática ────────────────────────────────────────────────
info "Configurando IP estática en $LAN_IFACE ($PROV_IP)..."
SUBNET=$(echo "$PROV_IP" | cut -d. -f1-3)
cat > /etc/netplan/99-bioko-provincia.yaml << NETPLAN
network:
  version: 2
  ethernets:
    ${LAN_IFACE}:
      dhcp4: false
      addresses: [${PROV_IP}/24]
      nameservers:
        addresses: [8.8.8.8, 8.8.4.4]
NETPLAN
chmod 600 /etc/netplan/99-bioko-provincia.yaml
netplan apply 2>/dev/null || true
ok "IP estática $PROV_IP configurada."

# ── DHCP para las instalaciones de la provincia ────────────────
info "Configurando DHCP para instalaciones de la provincia..."
cat > /etc/dnsmasq.d/bioko-provincia.conf << DNSMASQ
interface=${LAN_IFACE}
bind-interfaces
dhcp-range=${SUBNET}.10,${SUBNET}.200,24h
dhcp-option=option:router,${PROV_IP}
dhcp-option=option:dns-server,${PROV_IP}
address=/nodo.local/${PROV_IP}
DNSMASQ
systemctl stop systemd-resolved 2>/dev/null || true
systemctl disable systemd-resolved 2>/dev/null || true
systemctl enable dnsmasq && systemctl restart dnsmasq
ok "DHCP activo para instalaciones."

# ── Firewall ───────────────────────────────────────────────────
info "Configurando firewall..."
ufw --force reset > /dev/null 2>&1
ufw default deny incoming
ufw default allow outgoing
ufw allow in on "$LAN_IFACE" to any port 22    comment "SSH admin"
ufw allow in on "$LAN_IFACE" to any port 80    comment "HTTP instalaciones"
ufw allow in on "$LAN_IFACE" to any port 53    comment "DNS"
ufw allow in on "$LAN_IFACE" to any port 67    comment "DHCP"
# Outbound internet para inter-provincial y sync con Ministerio
# (solo el nodo provincial sale a internet, no las instalaciones)
ufw --force enable > /dev/null 2>&1
ok "Firewall configurado."

# ── Usuario sistema ────────────────────────────────────────────
if ! id "$SERVICE_USER" &>/dev/null; then
    useradd --system --shell /bin/bash --home-dir "$APP_DIR" --create-home "$SERVICE_USER"
fi

# ── Copiar archivos ────────────────────────────────────────────
info "Copiando archivos..."
cp -r --no-preserve=ownership . "$APP_DIR/" 2>/dev/null || true
ok "Archivos copiados."

# ── Entorno Python ─────────────────────────────────────────────
info "Instalando entorno Python..."
python3 -m venv "$APP_DIR/venv"
"$APP_DIR/venv/bin/pip" install --quiet --upgrade pip wheel
"$APP_DIR/venv/bin/pip" install --quiet -r "$APP_DIR/requirements.txt"
ok "Entorno Python listo."

# ── .env ───────────────────────────────────────────────────────
if [[ ! -f "$APP_DIR/.env" ]]; then
    cp "$APP_DIR/$ENV_TEMPLATE" "$APP_DIR/.env"
    SECRET=$(python3 -c "import secrets; print(secrets.token_hex(32))")
    sed -i "s|GENERAR-python3.*|$SECRET|" "$APP_DIR/.env"
    sed -i "s|LAN_URL=http://10\.[0-9]*\.[0-9]*\.[0-9]*|LAN_URL=http://$PROV_IP|" "$APP_DIR/.env"
    echo ""
    echo -e "${AMARILLO}  Editar: $APP_DIR/.env${NC}"
    echo "  Cambiar: DATABASE_URL (password MySQL), SYNC_API_TOKEN"
    read -p "  ¿Listo? (s/N): " C
    [[ "$C" != "s" && "$C" != "S" ]] && err "Edite .env y vuelva a ejecutar."
fi

# ── MySQL ──────────────────────────────────────────────────────
info "Configurando MySQL..."
systemctl start mysql && systemctl enable mysql
cp "$APP_DIR/deploy/mysql_bioko.cnf" /etc/mysql/conf.d/bioko.cnf
systemctl restart mysql
DB_PASS="Bioko_$(openssl rand -hex 8)"
mysql -u root -e "
CREATE DATABASE IF NOT EXISTS bioko_health CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
CREATE USER IF NOT EXISTS 'bioko_user'@'localhost' IDENTIFIED BY '${DB_PASS}';
GRANT SELECT,INSERT,UPDATE,DELETE,CREATE,ALTER,INDEX,DROP ON bioko_health.* TO 'bioko_user'@'localhost';
FLUSH PRIVILEGES;" 2>/dev/null
sed -i "s|mysql+pymysql://bioko_user:PASSWORD_[A-Z]*@localhost|mysql+pymysql://bioko_user:${DB_PASS}@localhost|" "$APP_DIR/.env"
ok "MySQL configurado."

# ── Base de datos ──────────────────────────────────────────────
info "Inicializando base de datos..."
cd "$APP_DIR"
FLASK_ENV=provincial_node "$APP_DIR/venv/bin/python" -c \
    "from app import create_app; from app.models.models import db; \
     app = create_app('provincial_node'); app.app_context().push(); db.create_all()"
FLASK_ENV=provincial_node "$APP_DIR/venv/bin/python" scripts/seed_db.py
ok "Base de datos lista."

# ── Gunicorn ───────────────────────────────────────────────────
cp "$APP_DIR/deploy/provincia/gunicorn.conf.py" "$APP_DIR/gunicorn.conf.py"

# ── Nginx ──────────────────────────────────────────────────────
info "Configurando Nginx..."
cp "$APP_DIR/deploy/provincia/nginx" /etc/nginx/sites-available/bioko_health
sed -i "s|PROV_IP|$PROV_IP|g" /etc/nginx/sites-available/bioko_health
ln -sf /etc/nginx/sites-available/bioko_health /etc/nginx/sites-enabled/
rm -f /etc/nginx/sites-enabled/default
nginx -t && systemctl reload nginx
ok "Nginx configurado."

# ── Directorios ────────────────────────────────────────────────
mkdir -p "$LOG_DIR" /run/bioko_health \
         "$APP_DIR/uploads" "$APP_DIR/reports" \
         "$APP_DIR/logs" "$APP_DIR/flask_sessions"
chown -R "$SERVICE_USER:$SERVICE_USER" "$APP_DIR" "$LOG_DIR" /run/bioko_health

# ── Systemd ────────────────────────────────────────────────────
cp "$APP_DIR/deploy/bioko_health.service" /etc/systemd/system/
systemctl daemon-reload && systemctl enable bioko_health && systemctl start bioko_health
ok "Servicio activo."

echo ""
echo "╔══════════════════════════════════════════════════════════════╗"
echo "║  ✓ NODO PROVINCIAL ${PROV} instalado correctamente              ║"
echo "╠══════════════════════════════════════════════════════════════╣"
printf "║  IP del nodo:     %-42s║\n" "$PROV_IP"
printf "║  Instalaciones:   %-42s║\n" "http://$PROV_IP (intranet provincial)"
printf "║  Ministerio:      %-42s║\n" "https://central.biokohealth.gq (internet)"
echo "║  Dashboard:       http://$PROV_IP/provincial/dashboard"
echo "║                                                              ║"
echo "║  Usuario: admin  |  Contraseña: Bioko2024!  ← CAMBIAR YA   ║"
echo "╚══════════════════════════════════════════════════════════════╝"
