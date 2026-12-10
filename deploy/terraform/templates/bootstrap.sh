#!/bin/bash
# Workchop host bootstrap. Runs once as root from cloud-init (runcmd) on first boot.
# Idempotent: safe to re-run by hand with `sudo /usr/local/sbin/workchop-bootstrap`.
#
# It makes the host match what the CD pipeline expects
# (.github/actions/deploy-stack/action.yml): a `deploy` user in the docker group,
# Docker Engine + Compose v2, DEPLOY_PATH and its secrets/ directory owned by deploy,
# nginx with the Workchop site enabled, certbot installed (run by the owner once DNS
# resolves). Settings come from /etc/workchop/host.env (non-secret, written by
# cloud-init). No secret ever passes through this script or user_data.
set -euo pipefail

CONF=/etc/workchop/host.env
# shellcheck source=/dev/null
. "${CONF}"
: "${STACK_ENV:?missing in ${CONF}}" "${DEPLOY_USER:?}" "${DEPLOY_PATH:?}" \
  "${SWAP_GB:?}" "${NGINX_SITE_NAME:?}" "${INSTALL_AWS_CLI:?}"

export DEBIAN_FRONTEND=noninteractive
log() { printf '[workchop-bootstrap] %s\n' "$*"; }

# Docker's release signing key (https://docs.docker.com/engine/install/ubuntu/).
DOCKER_KEY_FPR="9DC858229FC7DD38854AE2D88D81803C0EBFCD88"

log "1/8 swap file (${SWAP_GB} GB)"
if ! swapon --show=NAME --noheadings | grep -qx /swapfile; then
  if [ ! -f /swapfile ]; then
    fallocate -l "${SWAP_GB}G" /swapfile
    chmod 600 /swapfile
    mkswap /swapfile
  fi
  swapon /swapfile
fi
grep -q '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
printf 'vm.swappiness=10\n' > /etc/sysctl.d/99-workchop-swap.conf
sysctl -q -p /etc/sysctl.d/99-workchop-swap.conf

log "2/8 Docker Engine + Compose v2 from Docker's apt repository"
install -m 0755 -d /etc/apt/keyrings
if [ ! -s /etc/apt/keyrings/docker.asc ]; then
  curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
  chmod a+r /etc/apt/keyrings/docker.asc
fi
# cloud-init's environment may have no HOME: give gpg a throwaway home of its own.
GNUPGHOME="$(mktemp -d)"
export GNUPGHOME
if ! gpg --show-keys --with-colons /etc/apt/keyrings/docker.asc 2>/dev/null \
    | awk -F: '/^fpr:/ {print $10}' | grep -qx "${DOCKER_KEY_FPR}"; then
  log "ERROR: /etc/apt/keyrings/docker.asc is not Docker's release key (${DOCKER_KEY_FPR})"
  rm -f /etc/apt/keyrings/docker.asc
  exit 1
fi
rm -rf "${GNUPGHOME}"
unset GNUPGHOME
# shellcheck source=/dev/null
CODENAME="$(. /etc/os-release && echo "${VERSION_CODENAME}")"
echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu ${CODENAME} stable" \
  > /etc/apt/sources.list.d/docker.list
apt-get update -q
apt-get install -y -q docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
systemctl enable --now docker
# The pipeline runs `docker` and `docker compose` as this user and never uses sudo.
# Note: docker group membership is root-equivalent on this host.
usermod -aG docker "${DEPLOY_USER}"
docker compose version

log "3/8 deploy directory ${DEPLOY_PATH}"
install -d -o "${DEPLOY_USER}" -g "${DEPLOY_USER}" -m 0750 "${DEPLOY_PATH}"
install -d -o "${DEPLOY_USER}" -g "${DEPLOY_USER}" -m 0700 "${DEPLOY_PATH}/secrets"
FCM_FILE="${DEPLOY_PATH}/secrets/fcm-service-account.json"
if [ "${STACK_ENV}" = "staging" ] && [ ! -e "${FCM_FILE}" ]; then
  # Staging runs with FCM_ENABLED=false and must never hold the production service
  # account. The file has to EXIST before the first deploy, or Docker creates a
  # directory at that path. UID 1000 is the non-root user inside the API image.
  printf '{}\n' > "${FCM_FILE}"
  chown 1000:1000 "${FCM_FILE}"
  chmod 600 "${FCM_FILE}"
fi

log "4/8 nginx site ${NGINX_SITE_NAME} (HTTP only until the owner runs certbot)"
ln -sf "/etc/nginx/sites-available/${NGINX_SITE_NAME}" "/etc/nginx/sites-enabled/${NGINX_SITE_NAME}"
rm -f /etc/nginx/sites-enabled/default
nginx -t
systemctl enable nginx
systemctl reload-or-restart nginx

log "5/8 sshd: keys only, no root, AllowUsers"
sshd -t
# Ubuntu 24.04 socket-activates sshd: if it is not running yet, the next
# connection starts it with the new drop-in anyway.
systemctl try-reload-or-restart ssh

log "6/8 fail2ban"
systemctl enable fail2ban
systemctl restart fail2ban

log "7/8 journald limits + unattended security upgrades"
systemctl restart systemd-journald
systemctl enable --now unattended-upgrades

log "8/8 AWS CLI for offsite backups: ${INSTALL_AWS_CLI}"
if [ "${INSTALL_AWS_CLI}" = "true" ]; then
  # Ubuntu 24.04 has no awscli apt package; the snap is signed by the Snap Store.
  # scripts/backup_cron.sh adds /snap/bin to PATH (cron's PATH lacks it).
  snap wait system seed.loaded
  snap install aws-cli --classic
fi

install -d -m 0755 /var/lib/workchop
date -u +%FT%TZ > /var/lib/workchop/bootstrap.done

if [ -f /var/run/reboot-required ]; then
  log "a package upgrade needs a reboot: rebooting in 1 minute"
  shutdown -r +1 "workchop-bootstrap: reboot after first-boot upgrades"
fi
log "done (${STACK_ENV})"
