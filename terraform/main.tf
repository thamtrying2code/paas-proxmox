terraform {
  required_version = ">= 1.5.0"
  required_providers {
    proxmox = {
      source  = "bpg/proxmox"
      version = ">= 0.60"
    }
  }
}

provider "proxmox" {
  endpoint  = var.pm_endpoint
  api_token = var.pm_api_token
  insecure  = var.pm_insecure
}

locals {
  is_vm    = var.machine_type == "vm"
  is_lxc   = var.machine_type == "lxc"
  ssh_user = local.is_vm ? var.vm_ssh_user : "root"
}

# ------------------------------------------------------------------
# Machine virtuelle : clone d'un template cloud-init Ubuntu
# ------------------------------------------------------------------
resource "proxmox_virtual_environment_vm" "vm" {
  count     = local.is_vm ? 1 : 0
  name      = var.deployment_name
  node_name = var.node_name
  tags      = ["paas", var.framework]

  clone {
    vm_id = var.vm_template_id
  }

  agent {
    enabled = false
  }

  cpu {
    cores = var.cores
  }

  memory {
    dedicated = var.memory
  }

  disk {
    datastore_id = var.datastore_id
    interface    = "scsi0"
    size         = var.disk_gb
  }

  network_device {
    bridge = var.bridge
  }

  initialization {
    datastore_id = var.datastore_id

    ip_config {
      ipv4 {
        address = "${var.ip_address}/${var.prefix_length}"
        gateway = var.gateway
      }
    }

    dns {
      servers = [var.dns_server]
    }

    user_account {
      username = var.vm_ssh_user
      keys     = [trimspace(var.ssh_public_key)]
    }
  }

  started         = true
  stop_on_destroy = true
}

# ------------------------------------------------------------------
# Conteneur LXC
# ------------------------------------------------------------------
resource "proxmox_virtual_environment_container" "ct" {
  count         = local.is_lxc ? 1 : 0
  node_name     = var.node_name
  unprivileged  = true
  start_on_boot = false
  started       = true
  tags          = ["paas", var.framework]

  initialization {
    hostname = var.deployment_name

    ip_config {
      ipv4 {
        address = "${var.ip_address}/${var.prefix_length}"
        gateway = var.gateway
      }
    }

    dns {
      servers = [var.dns_server]
    }

    user_account {
      keys = [trimspace(var.ssh_public_key)]
    }
  }

  cpu {
    cores = var.cores
  }

  memory {
    dedicated = var.memory
  }

  disk {
    datastore_id = var.datastore_id
    size         = var.disk_gb
  }

  network_interface {
    name   = "eth0"
    bridge = var.bridge
  }

  operating_system {
    template_file_id = var.lxc_template_file_id
    type             = "ubuntu"
  }
}

# ------------------------------------------------------------------
# Provisionnement : copie et execution des scripts par SSH
# ------------------------------------------------------------------
resource "terraform_data" "provision" {
  depends_on = [
    proxmox_virtual_environment_vm.vm,
    proxmox_virtual_environment_container.ct,
  ]

  input = var.ip_address

  connection {
    type        = "ssh"
    host        = var.ip_address
    user        = local.ssh_user
    private_key = file(var.ssh_private_key_path)
    timeout     = "10m"
  }

  provisioner "file" {
    source      = "${path.module}/scripts/install_framework.sh"
    destination = "/tmp/install_framework.sh"
  }

  provisioner "file" {
    source      = "${path.module}/scripts/deploy_app.sh"
    destination = "/tmp/deploy_app.sh"
  }

  # Les valeurs sont deja validees par le backend (liste blanche et regex) ;
  # elles sont en plus placees entre apostrophes.
  provisioner "remote-exec" {
    inline = [
      "chmod +x /tmp/install_framework.sh /tmp/deploy_app.sh",
      "/tmp/install_framework.sh '${var.framework}'",
      "/tmp/deploy_app.sh '${var.framework}' '${var.repo_url}' '${var.branch}' '${var.deployment_name}'",
    ]
  }
}
