#!/usr/bin/env bash
# Installe Nginx et l'environnement d'execution du framework choisi.
# Usage : install_framework.sh <django|flask|node|laravel|static>
set -euo pipefail

[ "$(id -u)" -eq 0 ] || exec sudo -E bash "$0" "$@"

# Trace chaque commande executee (affichee dans le terminal de l'interface)
PS4='+ '
set -x

FRAMEWORK="${1:?framework manquant}"
export DEBIAN_FRONTEND=noninteractive
APT="apt-get -y -o DPkg::Lock::Timeout=300 -o Dpkg::Options::=--force-confold"

echo "==> Attente de la fin de cloud-init (si present)"
if command -v cloud-init >/dev/null 2>&1; then
  cloud-init status --wait >/dev/null 2>&1 || true
fi

echo "==> Mise a jour des paquets"
$APT update
$APT install nginx git curl ca-certificates

case "$FRAMEWORK" in
  django|flask)
    echo "==> Installation de Python et de l'environnement virtuel"
    $APT install python3 python3-venv python3-pip build-essential python3-dev
    ;;
  node)
    echo "==> Installation de Node.js 20"
    curl -fsSL https://deb.nodesource.com/setup_20.x | bash -
    $APT install nodejs
    ;;
  laravel)
    echo "==> Installation de PHP-FPM et Composer"
    $APT install php-fpm php-cli php-mbstring php-xml php-curl php-zip php-sqlite3 \
      php-bcmath unzip composer
    ;;
  static)
    echo "==> Site statique : Nginx suffit"
    ;;
  *)
    echo "Framework inconnu : $FRAMEWORK" >&2
    exit 1
    ;;
esac

systemctl enable --now nginx
echo "==> Environnement pret pour : $FRAMEWORK"
