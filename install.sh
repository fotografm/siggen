#!/bin/sh
# Install/upgrade siggen on Debian/Ubuntu (run as root from the repository folder)
set -e
apt-get update
apt-get install -y --no-install-recommends gnuradio soapysdr0.8-module-hackrf python3-soapysdr hackrf python3-aiohttp python3-numpy openssl
id siggen >/dev/null 2>&1 || useradd --system --home /var/lib/siggen --shell /usr/sbin/nologin siggen
getent group plugdev >/dev/null && usermod -aG plugdev siggen   # HackRF access on bare metal (hackrf udev rule)
install -d /opt/siggen /etc/siggen
install -m 644 siggen.py index.html /opt/siggen/
install -m 644 siggen.service /etc/systemd/system/siggen.service
if [ ! -f /etc/siggen/cert.pem ]; then
  IP=$(hostname -I | awk '{print $1}')
  openssl req -x509 -newkey rsa:2048 -nodes -days 3650 -subj "/CN=$IP" \
    -addext "subjectAltName=IP:$IP" -keyout /etc/siggen/key.pem -out /etc/siggen/cert.pem
  chown siggen:siggen /etc/siggen/key.pem; chmod 600 /etc/siggen/key.pem
fi
systemctl daemon-reload
systemctl enable siggen
systemctl restart siggen
echo "siggen installed: http://$(hostname -I | awk '{print $1}')/"
