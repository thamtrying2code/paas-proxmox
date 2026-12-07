variable "pm_endpoint" {
  type = string
}

# Jeton d'API Proxmox : fourni par la variable d'environnement TF_VAR_pm_api_token,
# jamais ecrit dans un fichier de variables.
variable "pm_api_token" {
  type      = string
  sensitive = true
}

variable "pm_insecure" {
  type    = bool
  default = true
}

variable "node_name" {
  type = string
}

variable "deployment_name" {
  type = string
}

variable "machine_type" {
  type = string
  validation {
    condition     = contains(["vm", "lxc"], var.machine_type)
    error_message = "machine_type doit valoir vm ou lxc."
  }
}

variable "framework" {
  type = string
  validation {
    condition     = contains(["django", "flask", "node", "laravel", "static"], var.framework)
    error_message = "Framework non pris en charge."
  }
}

variable "repo_url" {
  type = string
}

variable "branch" {
  type    = string
  default = "main"
}

variable "cores" {
  type    = number
  default = 1
}

variable "memory" {
  type    = number
  default = 1024
}

variable "disk_gb" {
  type    = number
  default = 8
}

variable "datastore_id" {
  type    = string
  default = "local-lvm"
}

variable "bridge" {
  type    = string
  default = "vmbr0"
}

variable "ip_address" {
  type = string
}

variable "prefix_length" {
  type    = number
  default = 24
}

variable "gateway" {
  type = string
}

variable "dns_server" {
  type    = string
  default = "1.1.1.1"
}

# --- Mode VM : clone d'un template cloud-init Ubuntu ---
variable "vm_template_id" {
  type    = number
  default = 9000
}

variable "vm_ssh_user" {
  type    = string
  default = "ubuntu"
}

# --- Mode LXC : modele de conteneur deja telecharge sur le noeud ---
variable "lxc_template_file_id" {
  type    = string
  default = "local:vztmpl/ubuntu-22.04-standard_22.04-1_amd64.tar.zst"
}

# --- SSH ---
variable "ssh_public_key" {
  type = string
}

variable "ssh_private_key_path" {
  type = string
}
