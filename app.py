"""PaaS privee sur Proxmox : backend Flask.

Le backend valide les demandes, reserve une adresse IP, prepare un repertoire de
travail Terraform par deploiement et lance Terraform en tache de fond.
Tous les parametres sensibles viennent de variables d'environnement.
"""
import hmac
import ipaddress
import json
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path

from flask import Flask, Response, abort, jsonify, request, send_from_directory

BASE_DIR = Path(__file__).resolve().parent


def env(name, default=""):
    return os.environ.get(name, default)


# ----------------------------------------------------------------------------
# Configuration (variables d'environnement)
# ----------------------------------------------------------------------------
CONFIG = {
    "host": env("PAAS_HOST", "127.0.0.1"),
    "port": int(env("PAAS_PORT", "5000")),
    "terraform_bin": env("TERRAFORM_BIN", "terraform"),
    "template_dir": Path(env("TEMPLATE_DIR", str(BASE_DIR / "terraform"))),
    "data_dir": Path(env("DATA_DIR", str(BASE_DIR / "data"))),
    "max_parallel": int(env("MAX_PARALLEL", "2")),
    "apply_timeout": int(env("APPLY_TIMEOUT", "1800")),
    # Proxmox (le jeton n'est jamais ecrit sur disque par ce programme)
    "pm_endpoint": env("PM_ENDPOINT"),
    "pm_api_token": env("PM_API_TOKEN"),
    "pm_insecure": env("PM_INSECURE", "true").lower() == "true",
    "node_name": env("PM_NODE", "pve1"),
    "datastore_id": env("PM_DATASTORE", "local-lvm"),
    "bridge": env("PM_BRIDGE", "vmbr0"),
    "vm_template_id": int(env("VM_TEMPLATE_ID", "9000")),
    "vm_ssh_user": env("VM_SSH_USER", "ubuntu"),
    "lxc_template": env(
        "LXC_TEMPLATE", "local:vztmpl/ubuntu-22.04-standard_22.04-1_amd64.tar.zst"
    ),
    # Reseau : pool d'adresses statiques
    "ip_start": env("IP_POOL_START", "192.168.0.200"),
    "ip_end": env("IP_POOL_END", "192.168.0.220"),
    "prefix_length": int(env("NET_PREFIX", "24")),
    "gateway": env("NET_GATEWAY", "192.168.0.1"),
    "dns_server": env("NET_DNS", "1.1.1.1"),
    # SSH
    "ssh_public_key_path": env("SSH_PUBLIC_KEY_PATH", str(Path.home() / ".ssh" / "id_ed25519.pub")),
    "ssh_private_key_path": env("SSH_PRIVATE_KEY_PATH", str(Path.home() / ".ssh" / "id_ed25519")),
    # Authentification HTTP Basic (optionnelle)
    "auth_user": env("BASIC_AUTH_USER"),
    "auth_password": env("BASIC_AUTH_PASSWORD"),
}

FRAMEWORKS = ("django", "flask", "node", "laravel", "static")
MACHINE_TYPES = ("vm", "lxc")
SIZES = {
    "small": {"cores": 1, "memory": 1024, "disk_gb": 8},
    "medium": {"cores": 2, "memory": 2048, "disk_gb": 12},
    "large": {"cores": 4, "memory": 4096, "disk_gb": 16},
}

NAME_RE = re.compile(r"^[a-z][a-z0-9-]{1,28}[a-z0-9]$")
BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,59}$")
REPO_RE = re.compile(
    r"^https://github\.com/[A-Za-z0-9][A-Za-z0-9_.-]{0,38}/[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}$"
)

ACTIVE = ("pending", "deploying", "online", "failed", "deleting")

app = Flask(__name__)
app.json.sort_keys = False
app.config["MAX_CONTENT_LENGTH"] = 16 * 1024

_lock = threading.RLock()
_semaphore = threading.BoundedSemaphore(CONFIG["max_parallel"])
_state = {}


# ----------------------------------------------------------------------------
# Etat des deploiements (fichier JSON protege par un verrou)
# ----------------------------------------------------------------------------
def state_file():
    return CONFIG["data_dir"] / "deployments.json"


def work_dir(dep_id):
    return CONFIG["data_dir"] / "deployments" / dep_id


def now():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def save_state():
    CONFIG["data_dir"].mkdir(parents=True, exist_ok=True)
    tmp = state_file().with_suffix(".tmp")
    tmp.write_text(json.dumps(_state, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, state_file())


def load_state():
    with _lock:
        _state.clear()
        if state_file().exists():
            _state.update(json.loads(state_file().read_text(encoding="utf-8")))
        # Un redemarrage interrompt les operations en cours.
        for rec in _state.values():
            if rec["status"] in ("pending", "deploying", "deleting"):
                rec["status"] = "failed"
                rec["error"] = "Operation interrompue par un redemarrage du serveur."
        save_state()


def elapsed(rec):
    """Secondes ecoulees depuis la demande de deploiement."""
    start = rec.get("created_ts")
    return round(time.time() - start) if start else None


def update(dep_id, **fields):
    with _lock:
        rec = _state.get(dep_id)
        if rec is None:
            return
        rec.update(fields)
        rec["updated_at"] = now()
        save_state()


# ----------------------------------------------------------------------------
# Validation des entrees
# ----------------------------------------------------------------------------
def validate(payload):
    """Retourne (donnees_propres, liste_d_erreurs)."""
    errors = []
    if not isinstance(payload, dict):
        return None, ["Corps JSON invalide."]

    def text(key, default=""):
        value = payload.get(key, default)
        return value.strip() if isinstance(value, str) else None

    name = text("name")
    machine_type = text("machine_type")
    framework = text("framework")
    repo_url = text("repo_url")
    branch = text("branch", "main") or "main"
    size = text("size", "small") or "small"

    if not name or not NAME_RE.match(name):
        errors.append(
            "Nom invalide : 3 a 30 caracteres, minuscules, chiffres et tirets, "
            "commence par une lettre."
        )
    if machine_type not in MACHINE_TYPES:
        errors.append("Type de machine inconnu (vm ou lxc).")
    if framework not in FRAMEWORKS:
        errors.append("Framework inconnu (django, flask, node, laravel, static).")
    if not repo_url or not REPO_RE.match(repo_url) or repo_url.endswith("/.git"):
        errors.append("URL invalide : seule la forme https://github.com/utilisateur/projet est acceptee.")
    if (
        not branch
        or not BRANCH_RE.match(branch)
        or ".." in branch
        or branch.endswith("/")
        or branch.endswith(".lock")
    ):
        errors.append("Nom de branche invalide.")
    if size not in SIZES:
        errors.append("Taille inconnue (small, medium, large).")

    if errors:
        return None, errors
    return {
        "name": name,
        "machine_type": machine_type,
        "framework": framework,
        "repo_url": repo_url,
        "branch": branch,
        "size": size,
    }, []


# ----------------------------------------------------------------------------
# Pool d'adresses IP
# ----------------------------------------------------------------------------
def ip_pool():
    start = ipaddress.IPv4Address(CONFIG["ip_start"])
    end = ipaddress.IPv4Address(CONFIG["ip_end"])
    return [str(ipaddress.IPv4Address(i)) for i in range(int(start), int(end) + 1)]


def allocate_ip():
    """A appeler avec _lock tenu. Retourne une IP libre ou None."""
    used = {rec["ip"] for rec in _state.values()}
    for ip in ip_pool():
        if ip not in used:
            return ip
    return None


# ----------------------------------------------------------------------------
# Execution de Terraform
# ----------------------------------------------------------------------------
def log_path(dep_id):
    return work_dir(dep_id) / "deploy.log"


def append_log(dep_id, message):
    with open(log_path(dep_id), "a", encoding="utf-8") as fh:
        fh.write(message.rstrip("\n") + "\n")


def terraform_env():
    environment = os.environ.copy()
    environment["TF_VAR_pm_endpoint"] = CONFIG["pm_endpoint"]
    environment["TF_VAR_pm_api_token"] = CONFIG["pm_api_token"]
    environment["TF_IN_AUTOMATION"] = "1"
    cache = CONFIG["data_dir"] / "plugin-cache"
    cache.mkdir(parents=True, exist_ok=True)
    environment["TF_PLUGIN_CACHE_DIR"] = str(cache)
    return environment


def run_terraform(dep_id, args):
    """Lance terraform dans le repertoire du deploiement. Retourne le code de sortie."""
    cmd = [CONFIG["terraform_bin"], *args]
    append_log(dep_id, "$ terraform " + " ".join(args))
    with open(log_path(dep_id), "a", encoding="utf-8") as logfile:
        proc = subprocess.Popen(
            cmd,
            cwd=work_dir(dep_id),
            env=terraform_env(),
            stdout=logfile,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
        )
        try:
            return proc.wait(timeout=CONFIG["apply_timeout"])
        except subprocess.TimeoutExpired:
            proc.kill()
            logfile.write("\n[erreur] Delai depasse, commande interrompue.\n")
            return 124


def prepare_workdir(dep_id, rec, public_key):
    wdir = work_dir(dep_id)
    wdir.mkdir(parents=True, exist_ok=True)
    shutil.copytree(
        CONFIG["template_dir"],
        wdir,
        dirs_exist_ok=True,
        ignore=shutil.ignore_patterns(".terraform", "*.tfstate*", "*.tfvars*", ".terraform.lock.hcl"),
    )
    size = SIZES[rec["size"]]
    # Aucun secret ici : le jeton passe uniquement par l'environnement.
    variables = {
        "node_name": CONFIG["node_name"],
        "deployment_name": rec["name"],
        "machine_type": rec["machine_type"],
        "framework": rec["framework"],
        "repo_url": rec["repo_url"],
        "branch": rec["branch"],
        "cores": size["cores"],
        "memory": size["memory"],
        "disk_gb": size["disk_gb"],
        "datastore_id": CONFIG["datastore_id"],
        "bridge": CONFIG["bridge"],
        "ip_address": rec["ip"],
        "prefix_length": CONFIG["prefix_length"],
        "gateway": CONFIG["gateway"],
        "dns_server": CONFIG["dns_server"],
        "vm_template_id": CONFIG["vm_template_id"],
        "vm_ssh_user": CONFIG["vm_ssh_user"],
        "lxc_template_file_id": CONFIG["lxc_template"],
        "pm_insecure": CONFIG["pm_insecure"],
        "ssh_public_key": public_key,
        "ssh_private_key_path": CONFIG["ssh_private_key_path"],
    }
    (wdir / "terraform.tfvars.json").write_text(json.dumps(variables, indent=2), encoding="utf-8")


def deploy_worker(dep_id):
    with _semaphore:
        try:
            with _lock:
                rec = dict(_state[dep_id])
            update(dep_id, status="deploying")
            public_key = Path(CONFIG["ssh_public_key_path"]).read_text(encoding="utf-8").strip()
            prepare_workdir(dep_id, rec, public_key)
            append_log(dep_id, f"[{now()}] Deploiement de {rec['name']} ({rec['machine_type']}, {rec['framework']}) sur {rec['ip']}")

            if run_terraform(dep_id, ["init", "-input=false", "-no-color"]) != 0:
                raise RuntimeError("terraform init a echoue")
            if run_terraform(dep_id, ["apply", "-auto-approve", "-input=false", "-no-color"]) != 0:
                raise RuntimeError("terraform apply a echoue")

            url = f"http://{rec['ip']}"
            result = subprocess.run(
                [CONFIG["terraform_bin"], "output", "-raw", "app_url"],
                cwd=work_dir(dep_id), env=terraform_env(),
                capture_output=True, text=True, timeout=60,
            )
            if result.returncode == 0 and result.stdout.strip():
                url = result.stdout.strip()
            append_log(dep_id, f"[{now()}] Application en ligne : {url}")
            update(dep_id, status="online", url=url, error="", duration=elapsed(rec))
        except Exception as exc:  # noqa: BLE001 - toute erreur doit finir en statut "failed"
            try:
                append_log(dep_id, f"[{now()}] ECHEC : {exc}")
            except OSError:
                pass
            with _lock:
                current = dict(_state.get(dep_id) or {})
            update(dep_id, status="failed", error=str(exc),
                   **({"duration": elapsed(current)} if current.get("duration") is None else {}))


def delete_worker(dep_id):
    with _semaphore:
        try:
            wdir = work_dir(dep_id)
            if (wdir / "terraform.tfvars.json").exists():
                append_log(dep_id, f"[{now()}] Suppression de l'infrastructure")
                if not (wdir / ".terraform").exists():
                    run_terraform(dep_id, ["init", "-input=false", "-no-color"])
                if run_terraform(dep_id, ["destroy", "-auto-approve", "-input=false", "-no-color"]) != 0:
                    raise RuntimeError("terraform destroy a echoue")
            with _lock:
                _state.pop(dep_id, None)  # libere aussi l'adresse IP
                save_state()
            shutil.rmtree(wdir, ignore_errors=True)
        except Exception as exc:  # noqa: BLE001
            try:
                append_log(dep_id, f"[{now()}] ECHEC suppression : {exc}")
            except OSError:
                pass
            update(dep_id, status="failed", error=str(exc))


# ----------------------------------------------------------------------------
# Securite : authentification Basic optionnelle, requetes JSON uniquement
# ----------------------------------------------------------------------------
def auth_enabled():
    return bool(CONFIG["auth_user"] and CONFIG["auth_password"])


@app.before_request
def protect():
    if auth_enabled():
        auth = request.authorization
        ok = (
            auth is not None
            and auth.username is not None
            and auth.password is not None
            and hmac.compare_digest(auth.username.encode(), CONFIG["auth_user"].encode())
            and hmac.compare_digest(auth.password.encode(), CONFIG["auth_password"].encode())
        )
        if not ok:
            return Response(
                "Authentification requise.", 401,
                {"WWW-Authenticate": 'Basic realm="PaaS Proxmox"'},
            )
    if request.method in ("POST", "DELETE", "PUT", "PATCH") and request.path.startswith("/api/"):
        if request.method == "POST" and not request.is_json:
            return jsonify(error="Content-Type application/json requis."), 415
    return None


@app.after_request
def headers(resp):
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["Cache-Control"] = "no-store"
    return resp


def public(rec):
    return {k: v for k, v in rec.items()}


# ----------------------------------------------------------------------------
# Routes
# ----------------------------------------------------------------------------
@app.get("/")
def index():
    return send_from_directory(BASE_DIR / "templates", "index.html")


@app.get("/api/config")
def api_config():
    with _lock:
        free = len(ip_pool()) - len({rec["ip"] for rec in _state.values()})
    return jsonify(
        frameworks=FRAMEWORKS,
        machine_types=MACHINE_TYPES,
        sizes=SIZES,
        free_ips=free,
        configured=bool(CONFIG["pm_endpoint"] and CONFIG["pm_api_token"]),
    )


@app.post("/api/deploy")
def api_deploy():
    if not (CONFIG["pm_endpoint"] and CONFIG["pm_api_token"]):
        return jsonify(error="PM_ENDPOINT et PM_API_TOKEN ne sont pas definis sur le serveur."), 503
    data, errors = validate(request.get_json(silent=True))
    if errors:
        return jsonify(error="Entrees invalides.", details=errors), 400
    with _lock:
        if any(r["name"] == data["name"] for r in _state.values()):
            return jsonify(error="Une application porte deja ce nom."), 409
        ip = allocate_ip()
        if ip is None:
            return jsonify(error="Plus d'adresse IP libre dans le pool."), 409
        dep_id = uuid.uuid4().hex[:8]
        rec = {
            "id": dep_id, **data, "ip": ip, "status": "pending",
            "url": "", "error": "", "created_at": now(), "updated_at": now(),
            "created_ts": time.time(), "duration": None,
        }
        _state[dep_id] = rec
        save_state()
    work_dir(dep_id).mkdir(parents=True, exist_ok=True)
    threading.Thread(target=deploy_worker, args=(dep_id,), daemon=True).start()
    return jsonify(public(rec)), 202


@app.get("/api/deployments")
def api_list():
    with _lock:
        items = sorted(_state.values(), key=lambda r: r["created_at"], reverse=True)
        return jsonify([public(r) for r in items])


def get_or_404(dep_id):
    with _lock:
        rec = _state.get(dep_id)
        if rec is None:
            abort(404)
        return dict(rec)


@app.get("/api/deployments/<dep_id>")
def api_detail(dep_id):
    return jsonify(public(get_or_404(dep_id)))


@app.get("/api/deployments/<dep_id>/logs")
def api_logs(dep_id):
    rec = get_or_404(dep_id)
    try:
        lines = max(1, min(int(request.args.get("lines", 200)), 2000))
    except ValueError:
        lines = 200
    text = ""
    path = log_path(rec["id"])
    if path.exists():
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - 256 * 1024))
            text = fh.read().decode("utf-8", errors="replace")
        text = "\n".join(text.splitlines()[-lines:])
        if CONFIG["pm_api_token"]:
            text = text.replace(CONFIG["pm_api_token"], "***")
    return jsonify(status=rec["status"], logs=text)


@app.delete("/api/deployments/<dep_id>")
def api_delete(dep_id):
    rec = get_or_404(dep_id)
    if rec["status"] in ("pending", "deploying", "deleting"):
        return jsonify(error="Une operation est deja en cours pour cette application."), 409
    update(dep_id, status="deleting", error="")
    threading.Thread(target=delete_worker, args=(dep_id,), daemon=True).start()
    return jsonify(public(get_or_404(dep_id))), 202


@app.errorhandler(404)
def not_found(_):
    return jsonify(error="Introuvable."), 404


@app.errorhandler(413)
def too_large(_):
    return jsonify(error="Requete trop volumineuse."), 413


def main():
    load_state()
    if CONFIG["host"] not in ("127.0.0.1", "localhost", "::1") and not auth_enabled():
        print("ATTENTION : interface exposee sans authentification. "
              "Definissez BASIC_AUTH_USER et BASIC_AUTH_PASSWORD.")
    try:
        app.run(host=CONFIG["host"], port=CONFIG["port"], threaded=True)
    except KeyboardInterrupt:
        print("\nArret du serveur.")


if __name__ == "__main__":
    main()
