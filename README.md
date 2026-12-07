# PaaS privée sur Proxmox (Terraform + Flask)

L'utilisateur choisit dans une interface web un type de machine (VM ou conteneur LXC),
un framework (Django, Flask, Node.js, Laravel, site statique) et un dépôt GitHub.
La plateforme crée la machine avec Terraform, installe l'environnement, clone et lance
l'application, puis affiche l'adresse d'accès.

```
Navigateur ─► Flask (app.py) ─► Terraform (bpg/proxmox) ─► Proxmox : VM ou LXC
                  │                      └─ SSH : install_framework.sh puis deploy_app.sh
                  └─ état JSON + un répertoire de travail et un journal par déploiement
```

## Contenu

| Fichier | Rôle |
|---|---|
| `app.py` | Backend Flask : validation, pool d'IP, threads, API, authentification |
| `templates/index.html` | Interface web (orange / noir / blanc, mobile, mode sombre) |
| `terraform/` | Template unique : `main.tf`, `variables.tf`, `outputs.tf` |
| `terraform/scripts/install_framework.sh` | Installe Nginx et l'environnement du framework |
| `terraform/scripts/deploy_app.sh` | Clone le dépôt, crée le service systemd, configure Nginx |
| `tests/` | Tests unitaires et de bout en bout avec un faux `terraform` |

## Prérequis côté Proxmox

1. **Jeton d'API** (Datacenter > Permissions > API Tokens). Pour limiter les droits, créez un
   utilisateur dédié avec un rôle restreint (VM.*, Datastore.AllocateSpace, SDN.Use, Sys.Audit)
   plutôt que d'utiliser `root@pam`.
2. **Mode VM** : un template cloud-init Ubuntu (ID 9000 par défaut).
   Exemple sur le nœud :
   ```
   wget https://cloud-images.ubuntu.com/jammy/current/jammy-server-cloudimg-amd64.img
   qm create 9000 --name ubuntu-cloud --memory 1024 --net0 virtio,bridge=vmbr0 --scsihw virtio-scsi-pci
   qm importdisk 9000 jammy-server-cloudimg-amd64.img local-lvm
   qm set 9000 --scsi0 local-lvm:vm-9000-disk-0 --ide2 local-lvm:cloudinit --boot order=scsi0 --serial0 socket --vga serial0
   qm template 9000
   ```
   La taille disque choisie dans l'interface doit être supérieure ou égale à celle du template.
3. **Mode LXC** : télécharger un modèle (Nœud > local > CT Templates > Templates > `ubuntu-22.04-standard`).
4. **Réseau** : le PC qui lance Flask doit joindre le pool d'adresses (IP statiques libres, hors DHCP).
   Terraform s'y connecte en SSH pour installer l'application.
5. **Clé SSH** sans mot de passe : `ssh-keygen -t ed25519`. La clé publique est injectée dans les machines créées.

## Installation et lancement

Prérequis locaux : Python 3.10+, Terraform 1.5+.

```
pip install -r requirements.txt
```

PowerShell :
```
$env:PM_ENDPOINT = "https://192.168.0.160:8006/"
$env:PM_API_TOKEN = "root@pam!terraform=<secret>"
$env:PM_NODE = "pve1"
$env:IP_POOL_START = "192.168.0.200"; $env:IP_POOL_END = "192.168.0.220"
$env:NET_GATEWAY = "192.168.0.1"
$env:BASIC_AUTH_USER = "admin"; $env:BASIC_AUTH_PASSWORD = "un-mot-de-passe"
python app.py
```

Bash : mêmes variables avec `export`. Ouvrir ensuite http://127.0.0.1:5000. Toutes les variables
disponibles sont listées dans `.env.example`.

## Interface : chronomètre et terminal

Chaque application affiche un chronomètre (mm:ss) qui défile pendant le déploiement puis se fige à
la mise en ligne ou à l'échec. Le bouton « Journal » ouvre un terminal qui montre, en temps réel, les
commandes Terraform (`$ terraform ...`), chaque commande exécutée sur la machine par les scripts
(lignes `+ ...`, grâce à `set -x`) et leur sortie. Le bouton « Copier » copie tout le journal.

## API

| Méthode | Route | Rôle |
|---|---|---|
| POST | `/api/deploy` | Crée un déploiement (JSON) |
| GET | `/api/deployments` | Liste les applications |
| GET | `/api/deployments/<id>` | Détail d'un déploiement |
| GET | `/api/deployments/<id>/logs?lines=200` | Dernières lignes du journal |
| DELETE | `/api/deployments/<id>` | Lance `terraform destroy` et libère l'IP |

Statuts : `pending` (en attente), `deploying`, `online` (en ligne), `failed` (échec), `deleting`.

## Sécurité

- Entrées validées par liste blanche et expressions régulières ; seules les URL
  `https://github.com/utilisateur/projet` sont acceptées, et les valeurs sont encadrées d'apostrophes
  dans les commandes SSH.
- Le jeton Proxmox passe uniquement par variable d'environnement (`TF_VAR_pm_api_token`),
  est `sensitive` dans Terraform et masqué dans les journaux affichés.
- HTTP Basic activé si `BASIC_AUTH_USER` et `BASIC_AUTH_PASSWORD` sont définis. Par défaut l'interface
  n'écoute que sur 127.0.0.1 ; pour l'exposer, définir `PAAS_HOST` et activer l'authentification.
- Les applications tournent sous un utilisateur non privilégié (`appuser`).
- Recommandé : placer les machines déployées dans un VLAN dédié.

## Tests

```
PYTHONPATH=. python -m unittest discover -s tests -v      # PowerShell : $env:PYTHONPATH="."
```
Les tests couvrent la validation (injections, URL non GitHub, noms mal formés), un cycle complet
déploiement/suppression, la libération des IP, des déploiements simultanés, un échec avec journal,
l'authentification et le masquage du jeton. Ils utilisent un faux `terraform` : un test réel sur
Proxmox reste à faire.

## Limites connues

- État en fichier JSON (`data/deployments.json`) : adapté à un prototype.
- HTTP seulement, sans nom de domaine ; dépôts privés et variables d'environnement applicatives non gérés.
- Django : `ALLOWED_HOSTS` du projet doit accepter l'adresse IP de la machine.
- Laravel : base de données non configurée (`.env.example` copié tel quel).
- Pas de supervision ni de sauvegarde ; `main.tf` n'a pas pu être validé avec `terraform validate`
  dans l'environnement où il a été écrit : lancer `terraform init && terraform validate` dans `terraform/`.
