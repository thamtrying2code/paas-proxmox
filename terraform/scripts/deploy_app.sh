#!/usr/bin/env bash
# Clone le depot, installe l'application, cree le service systemd et configure Nginx.
# Usage : deploy_app.sh <framework> <repo_url> <branch> <nom>
set -euo pipefail

[ "$(id -u)" -eq 0 ] || exec sudo -E bash "$0" "$@"

# Trace chaque commande executee (affichee dans le terminal de l'interface)
PS4='+ '
set -x

FRAMEWORK="${1:?framework manquant}"
REPO_URL="${2:?depot manquant}"
BRANCH="${3:?branche manquante}"
NAME="${4:?nom manquant}"

APP_USER="appuser"
APP_DIR="/opt/app"
export DEBIAN_FRONTEND=noninteractive

run_as_app() { runuser -u "$APP_USER" -- "$@"; }

echo "==> Utilisateur applicatif non privilegie"
id "$APP_USER" >/dev/null 2>&1 || useradd --system --create-home --shell /usr/sbin/nologin "$APP_USER"

echo "==> Clonage de $REPO_URL (branche $BRANCH)"
rm -rf "$APP_DIR"
mkdir -p "$APP_DIR"
chown "$APP_USER":"$APP_USER" "$APP_DIR"
run_as_app git clone --depth 1 --branch "$BRANCH" -- "$REPO_URL" "$APP_DIR"

cd "$APP_DIR"
PORT=""

write_service() {
  # $1 = commande de demarrage ; $2 = variables d'environnement supplementaires
  cat > /etc/systemd/system/app.service <<UNIT
[Unit]
Description=Application $NAME
After=network.target

[Service]
User=$APP_USER
Group=$APP_USER
WorkingDirectory=$APP_DIR
Environment=PORT=$PORT
${2:-}
ExecStart=$1
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
UNIT
  systemctl daemon-reload
  systemctl enable app.service
  systemctl restart app.service
}

write_nginx_proxy() {
  cat > /etc/nginx/sites-available/app <<CONF
server {
    listen 80 default_server;
    listen [::]:80 default_server;
    server_name _;
    client_max_body_size 20m;

    location / {
        proxy_pass http://127.0.0.1:$PORT;
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto \$scheme;
        proxy_read_timeout 120s;
    }
}
CONF
}

case "$FRAMEWORK" in
  django)
    PORT=8000
    echo "==> Django : environnement virtuel et dependances"
    run_as_app python3 -m venv "$APP_DIR/.venv"
    [ -f requirements.txt ] && run_as_app "$APP_DIR/.venv/bin/pip" install -r requirements.txt
    run_as_app "$APP_DIR/.venv/bin/pip" install gunicorn
    MANAGE="$(find . -maxdepth 2 -name manage.py | head -n 1)"
    if [ -n "$MANAGE" ]; then
      PROJ_DIR="$(dirname "$MANAGE")"
      WSGI="$(find "$PROJ_DIR" -maxdepth 2 -name wsgi.py | head -n 1)"
      [ -n "$WSGI" ] || { echo "wsgi.py introuvable" >&2; exit 1; }
      REL="$(realpath --relative-to="$PROJ_DIR" "$WSGI")"
      MODULE="$(echo "${REL%.py}" | tr '/' '.'):application"
      (cd "$PROJ_DIR" && run_as_app "$APP_DIR/.venv/bin/python" manage.py migrate --noinput) || echo "migrate: ignore"
      (cd "$PROJ_DIR" && run_as_app "$APP_DIR/.venv/bin/python" manage.py collectstatic --noinput) || echo "collectstatic: ignore"
      WORKDIR_CMD="$APP_DIR/.venv/bin/gunicorn --chdir $APP_DIR/$PROJ_DIR --bind 127.0.0.1:$PORT $MODULE"
    else
      echo "manage.py introuvable : ce depot n'est pas un projet Django" >&2
      exit 1
    fi
    write_service "$WORKDIR_CMD"
    write_nginx_proxy
    ;;
  flask)
    PORT=8000
    echo "==> Flask : environnement virtuel et dependances"
    run_as_app python3 -m venv "$APP_DIR/.venv"
    [ -f requirements.txt ] && run_as_app "$APP_DIR/.venv/bin/pip" install -r requirements.txt
    run_as_app "$APP_DIR/.venv/bin/pip" install gunicorn
    ENTRY=""
    for f in wsgi app main application run; do
      if [ -f "$f.py" ]; then ENTRY="$f"; break; fi
    done
    [ -n "$ENTRY" ] || { echo "Aucun point d'entree (app.py, wsgi.py, main.py...)" >&2; exit 1; }
    write_service "$APP_DIR/.venv/bin/gunicorn --bind 127.0.0.1:$PORT $ENTRY:app"
    write_nginx_proxy
    ;;
  node)
    PORT=3000
    echo "==> Node.js : installation des dependances"
    [ -f package.json ] || { echo "package.json introuvable" >&2; exit 1; }
    run_as_app npm install --omit=dev
    write_service "/usr/bin/npm start" "Environment=NODE_ENV=production"
    write_nginx_proxy
    ;;
  laravel)
    echo "==> Laravel : Composer et configuration"
    [ -f artisan ] || { echo "artisan introuvable : ce depot n'est pas un projet Laravel" >&2; exit 1; }
    run_as_app env COMPOSER_HOME="/home/$APP_USER/.composer" composer install --no-dev --no-interaction --optimize-autoloader
    [ -f .env ] || { [ -f .env.example ] && run_as_app cp .env.example .env; }
    # Configuration sans base de donnees externe : sessions et cache sur fichiers
    run_as_app sed -i \
      -e 's/^APP_ENV=.*/APP_ENV=production/' -e 's/^APP_DEBUG=.*/APP_DEBUG=false/' \
      -e 's/^SESSION_DRIVER=.*/SESSION_DRIVER=file/' -e 's/^CACHE_STORE=.*/CACHE_STORE=file/' \
      -e 's/^QUEUE_CONNECTION=.*/QUEUE_CONNECTION=sync/' .env
    run_as_app php artisan key:generate --force || true
    if [ -d database ]; then
      run_as_app touch database/database.sqlite
      run_as_app php artisan migrate --force || echo "migrate: ignore"
    fi
    chown -R "$APP_USER":www-data storage bootstrap/cache
    chmod -R ug+rwX storage bootstrap/cache
    # PHP-FPM doit s'executer sous l'utilisateur applicatif pour ecrire dans storage/
    FPM_SOCK="$(ls /run/php/php*-fpm.sock | head -n 1)"
    FPM_SVC="$(basename "$(ls /lib/systemd/system/php*-fpm.service | head -n 1)")"
    FPM_POOL="$(ls /etc/php/*/fpm/pool.d/www.conf | head -n 1)"
    sed -i "s/^user = .*/user = $APP_USER/; s/^group = .*/group = www-data/" "$FPM_POOL"
    systemctl restart "$FPM_SVC"
    cat > /etc/nginx/sites-available/app <<CONF
server {
    listen 80 default_server;
    listen [::]:80 default_server;
    server_name _;
    root $APP_DIR/public;
    index index.php;

    location / {
        try_files \$uri \$uri/ /index.php?\$query_string;
    }
    location ~ \.php\$ {
        include snippets/fastcgi-php.conf;
        fastcgi_pass unix:$FPM_SOCK;
    }
    location ~ /\.(?!well-known) {
        deny all;
    }
}
CONF
    ;;
  static)
    echo "==> Site statique"
    ROOT="$APP_DIR"
    for d in public dist build; do
      if [ ! -f "$APP_DIR/index.html" ] && [ -f "$APP_DIR/$d/index.html" ]; then ROOT="$APP_DIR/$d"; break; fi
    done
    [ -f "$ROOT/index.html" ] || { echo "index.html introuvable" >&2; exit 1; }
    cat > /etc/nginx/sites-available/app <<CONF
server {
    listen 80 default_server;
    listen [::]:80 default_server;
    server_name _;
    root $ROOT;
    index index.html;
    location / {
        try_files \$uri \$uri/ =404;
    }
    location ~ /\.(?!well-known) {
        deny all;
    }
}
CONF
    ;;
  *)
    echo "Framework inconnu : $FRAMEWORK" >&2
    exit 1
    ;;
esac

echo "==> Activation de la configuration Nginx"
rm -f /etc/nginx/sites-enabled/default
ln -sf /etc/nginx/sites-available/app /etc/nginx/sites-enabled/app
nginx -t
systemctl reload nginx

echo "==> Verification locale"
sleep 3
CODE="$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1/ || true)"
echo "Reponse HTTP locale : $CODE"
echo "==> Deploiement termine : $NAME"
