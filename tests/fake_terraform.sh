#!/usr/bin/env bash
# Faux terraform pour les tests : simule init / apply / output / destroy.
cmd="$1"; shift
case "$cmd" in
  init)    mkdir -p .terraform; echo "Terraform has been successfully initialized!";;
  apply)
    if grep -q '"repo_url": "https://github.com/test/broken"' terraform.tfvars.json; then
      echo "Error: depot introuvable"; exit 1
    fi
    sleep 0.3; echo "Apply complete! Resources: 2 added."; touch state.created;;
  output)  ip=$(python3 -c "import json;print(json.load(open('terraform.tfvars.json'))['ip_address'])"); printf 'http://%s' "$ip";;
  destroy) sleep 0.2; echo "Destroy complete! Resources: 2 destroyed.";;
esac
