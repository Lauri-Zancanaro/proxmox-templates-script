#!/usr/bin/env bash
set -euo pipefail
# shellcheck disable=SC2034

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
MOCK_DIR="$(mktemp -d)"
TEST_DIR="$(mktemp -d)"
trap 'rm -rf "$MOCK_DIR" "$TEST_DIR"' EXIT

grep -Fq 'truenas-2510)' "${PROJECT_DIR}/proxmox-templates.sh"
grep -Fq 'finalize-truenas)' "${PROJECT_DIR}/proxmox-templates.sh"
! grep -Fq 'create_truenas_template' "${PROJECT_DIR}/proxmox-templates.sh"

ISO_FILENAME='TrueNAS-SCALE-25.10-test.iso'
ISO_SOURCE="${TEST_DIR}/${ISO_FILENAME}"
ISO_DIR="${TEST_DIR}/iso"
ISO_PATH="${ISO_DIR}/${ISO_FILENAME}"
QM_LOG="${TEST_DIR}/qm.log"
SEQUENCE_LOG="${TEST_DIR}/sequence.log"

# pvesh fornece somente o inventário global necessário aos helpers de utils.
cat > "${MOCK_DIR}/pvesh" <<'MOCK'
#!/usr/bin/env bash
if [[ "$1" == get && "$2" == /cluster/resources ]]; then
    if [[ "${MOCK_API_FAILURE:-0}" == 1 ]]; then
        exit 1
    fi
    printf '%s\n' "${MOCK_CLUSTER_JSON:-[]}"
    exit 0
fi
exit 1
MOCK

# pvesm resolve o volume ISO no diretório de teste, sem tocar em storage real.
cat > "${MOCK_DIR}/pvesm" <<'MOCK'
#!/usr/bin/env bash
if [[ "$1" == path ]]; then
    printf '%s/%s\n' "${TRUENAS_ISO_DOWNLOAD_DIR}" "${2##*/}"
    exit 0
fi
exit 1
MOCK

# wget simula a publicação oficial do checksum e um download HTTPS.
cat > "${MOCK_DIR}/wget" <<'MOCK'
#!/usr/bin/env bash
url="${!#}"
if [[ "$url" == *sha256 ]]; then
    printf 'checksum %s\n' "$url" >> "${SEQUENCE_LOG}"
    case "${MOCK_SHA_MODE:-success}" in
        success) printf '%s\n' "${MOCK_EXPECTED_HASH}" ;;
        invalid) printf '%s\n' 'not-a-sha256' ;;
        mismatch) printf '%064d\n' 0 ;;
        *) exit 1 ;;
    esac
    exit 0
fi

output=''
while [[ "$#" -gt 0 ]]; do
    if [[ "$1" == -O ]]; then
        shift
        output="$1"
    fi
    shift
done
printf 'image %s\n' "$url" >> "${SEQUENCE_LOG}"
if [[ -z "$output" || "$output" == '-' ]]; then
    exit 1
fi
cp -- "${MOCK_SOURCE_IMAGE}" "$output"
MOCK

# qm registra comandos e simula somente o estado necessário aos testes.
cat > "${MOCK_DIR}/qm" <<'MOCK'
#!/usr/bin/env bash
printf 'qm %s\n' "$*" >> "${MOCK_QM_LOG}"
printf 'qm %s\n' "$*" >> "${SEQUENCE_LOG}"
case "$1" in
    create|set|template)
        exit 0
        ;;
    status)
        if [[ "${MOCK_VM_PRESENT:-0}" != 1 ]]; then
            exit 1
        fi
        printf 'status: %s\n' "${MOCK_VM_STATUS:-stopped}"
        ;;
    config)
        if [[ "${MOCK_VM_PRESENT:-0}" != 1 ]]; then
            exit 1
        fi
        printf '%s\n' "${MOCK_VM_CONFIG}"
        ;;
    *)
        exit 1
        ;;
esac
MOCK
chmod +x "${MOCK_DIR}"/*

# shellcheck source=../config.env
source "${PROJECT_DIR}/config.env"
# shellcheck disable=SC2034
LOG_FILE=""
# shellcheck source=../scripts/utils.sh
source "${PROJECT_DIR}/scripts/utils.sh"

# Definições TrueNAS são carregadas antes do módulo e permanecem explícitas no
# teste para não depender de configuração do nó real.
TRUENAS_VM_ID=9014
# shellcheck disable=SC2034
TRUENAS_VM_NAME='truenas-ce-2510-install'
TRUENAS_CORES=4
TRUENAS_MEMORY=16384
TRUENAS_BOOT_DISK_SIZE='32G'
# shellcheck disable=SC2034
TRUENAS_ISO_STORAGE='iso-store'
TRUENAS_ISO_DOWNLOAD_DIR="$ISO_DIR"
TRUENAS_ISO_FILENAME="$ISO_FILENAME"
TRUENAS_ISO_URL='https://example.invalid/TrueNAS-SCALE-25.10-test.iso'
TRUENAS_ISO_SHA256_URL='https://example.invalid/TrueNAS-SCALE-25.10-test.iso.sha256'
TRUENAS_FINALIZE_APPROVED=false
# shellcheck disable=SC2034
STORAGE_POOL='storage-test'
# shellcheck disable=SC2034
BRIDGE_NET='vmbr1'
# shellcheck disable=SC2034
PVE_MAJOR_VERSION=8
# shellcheck disable=SC2034
PVE_FULL_VERSION='8.0'

# O ambiente é mockado, mas check_storage/check_bridge continuam sendo os pontos
# que a integração real deverá chamar.
check_storage() {
    [[ "$1" == storage-test || "$1" == iso-store ]]
}

check_bridge() {
    [[ "$1" == vmbr1 ]]
}

# shellcheck source=../scripts/truenas-templates.sh
source "${PROJECT_DIR}/scripts/truenas-templates.sh"

# O source do módulo preserva os valores configuráveis definidos acima.
[[ "$TRUENAS_VM_ID" == 9014 ]]
[[ "$TRUENAS_CORES" == 4 ]]
[[ "$TRUENAS_MEMORY" == 16384 ]]
[[ "$TRUENAS_BOOT_DISK_SIZE" == 32G ]]
[[ "$(truenas_boot_disk_gib)" == 32 ]]
[[ "$(truenas_iso_volume "$ISO_FILENAME")" == 'iso-store:iso/TrueNAS-SCALE-25.10-test.iso' ]]

mkdir -p "$ISO_DIR"
dd if=/dev/zero of="$ISO_SOURCE" bs=1M count=2 status=none
MOCK_SOURCE_IMAGE="$ISO_SOURCE"
MOCK_EXPECTED_HASH="$(sha256sum "$ISO_SOURCE" | awk '{print $1}')"
MOCK_QM_LOG="$QM_LOG"
export PATH="${MOCK_DIR}:${PATH}"
export TRUENAS_ISO_DOWNLOAD_DIR TRUENAS_ISO_FILENAME TRUENAS_ISO_URL
export TRUENAS_ISO_SHA256_URL MOCK_SOURCE_IMAGE MOCK_EXPECTED_HASH
export MOCK_QM_LOG SEQUENCE_LOG

reset_logs() {
    : > "$QM_LOG"
    : > "$SEQUENCE_LOG"
}

reset_logs
MOCK_CLUSTER_JSON='[]'
export MOCK_CLUSTER_JSON
prepare_truenas_vm >/dev/null 2>&1

# O checksum oficial precisa preceder qm create, e a criação é apenas a fase 1.
checksum_line="$(grep -n '^checksum ' "$SEQUENCE_LOG" | head -n1 | cut -d: -f1)"
create_line="$(grep -n '^qm create ' "$SEQUENCE_LOG" | head -n1 | cut -d: -f1)"
[[ -n "$checksum_line" && -n "$create_line" && "$checksum_line" -lt "$create_line" ]]
grep -Fq -- 'qm create 9014 --name truenas-ce-2510-install' "$QM_LOG"
grep -Fq -- '--machine q35' "$QM_LOG"
grep -Fq -- '--bios ovmf' "$QM_LOG"
grep -Fq -- '--efidisk0 storage-test:1,efitype=4m,pre-enrolled-keys=0' "$QM_LOG"
grep -Fq -- '--cpu host' "$QM_LOG"
grep -Fq -- '--cores 4' "$QM_LOG"
grep -Fq -- '--memory 16384' "$QM_LOG"
grep -Fq -- '--balloon 0' "$QM_LOG"
grep -Fq -- '--onboot 0' "$QM_LOG"
grep -Fq -- '--scsihw virtio-scsi-pci' "$QM_LOG"
grep -Fq -- '--scsi0 storage-test:32,serial=MANUS-TN-9014' "$QM_LOG"
grep -Fq -- '--net0 virtio,bridge=vmbr1,firewall=1,link_down=1' "$QM_LOG"
grep -Fq -- '--serial0 socket' "$QM_LOG"
grep -Fq -- '--vga std' "$QM_LOG"
grep -Fq -- '--ide2 iso-store:iso/TrueNAS-SCALE-25.10-test.iso,media=cdrom' "$QM_LOG"
grep -Fq -- '--boot order=ide2' "$QM_LOG"
! grep -Fq -- '--boot order=ide2;scsi0' "$QM_LOG"
! grep -Fq -- '--tpmstate0' "$QM_LOG"
! grep -Fq -- '--hostpci' "$QM_LOG"
! grep -Fq -- '--cloud-init' "$QM_LOG"
! grep -Fq -- 'qm start' "$QM_LOG"
! grep -Fq -- 'qm template' "$QM_LOG"

# O nome opcional só pode repetir a identidade configurada; nome divergente
# não deve sequer alcançar o download ou qm create.
reset_logs
set +e
prepare_truenas_vm 9014 other-truenas-name >/dev/null 2>&1
name_rc=$?
set -e
[[ "$name_rc" -ne 0 ]]
! grep -Fq 'qm create' "$QM_LOG"

# A configuração conserva o sufixo G, mas somente GiB inteiros chegam ao qm.
original_boot_disk_size="$TRUENAS_BOOT_DISK_SIZE"
TRUENAS_BOOT_DISK_SIZE='32'
reset_logs
set +e
prepare_truenas_vm >/dev/null 2>&1
invalid_boot_size_rc=$?
set -e
[[ "$invalid_boot_size_rc" -ne 0 ]]
! grep -Fq 'qm create' "$QM_LOG"
TRUENAS_BOOT_DISK_SIZE="$original_boot_disk_size"

# Uma segunda preparação usa o cache somente depois de validá-lo e não baixa a ISO.
reset_logs
prepare_truenas_vm >/dev/null 2>&1
grep -Fq 'checksum https://example.invalid/TrueNAS-SCALE-25.10-test.iso.sha256' "$SEQUENCE_LOG"
! grep -Fq 'image https://example.invalid/TrueNAS-SCALE-25.10-test.iso' "$SEQUENCE_LOG"

# Cache divergente é rejeitado e permanece intacto; nunca há sobrescrita.
printf '%s\n' corrupted > "$ISO_PATH"
reset_logs
set +e
download_truenas_iso >/dev/null 2>&1
cache_rc=$?
set -e
[[ "$cache_rc" -ne 0 ]]
grep -Fxq corrupted "$ISO_PATH"
! grep -Fq 'qm create' "$QM_LOG"
cp -- "$ISO_SOURCE" "$ISO_PATH"

# URL não HTTPS é rejeitada antes de qualquer alteração.
original_iso_url="$TRUENAS_ISO_URL"
TRUENAS_ISO_URL='http://example.invalid/unsafe.iso'
export TRUENAS_ISO_URL
set +e
download_truenas_iso >/dev/null 2>&1
http_rc=$?
set -e
[[ "$http_rc" -ne 0 ]]
TRUENAS_ISO_URL="$original_iso_url"
export TRUENAS_ISO_URL

# Manifesto sem SHA-256 de 64 hex também bloqueia antes de qm create.
rm -f -- "$ISO_PATH"
MOCK_SHA_MODE=invalid
export MOCK_SHA_MODE
reset_logs
set +e
prepare_truenas_vm >/dev/null 2>&1
invalid_checksum_rc=$?
set -e
[[ "$invalid_checksum_rc" -ne 0 ]]
! grep -Fq 'qm create' "$QM_LOG"
unset MOCK_SHA_MODE

# VMID ocupado no inventário global bloqueia a preparação antes de qm create.
reset_logs
printf '%s\n' '[{"vmid":9014,"name":"existing","node":"pve01","type":"qemu"}]' > "${TEST_DIR}/cluster.json"
MOCK_CLUSTER_JSON="$(cat "${TEST_DIR}/cluster.json")"
export MOCK_CLUSTER_JSON
set +e
prepare_truenas_vm >/dev/null 2>&1
collision_rc=$?
set -e
[[ "$collision_rc" -ne 0 ]]
! grep -Fq 'qm create' "$QM_LOG"
MOCK_CLUSTER_JSON='[]'
export MOCK_CLUSTER_JSON

# Configuração mockada da VM preparada para os testes de finalização.
MOCK_VM_CONFIG="name: truenas-ce-2510-install
machine: q35
bios: ovmf
efidisk0: storage-test:vm-9014-disk-0,efitype=4m,pre-enrolled-keys=0,size=4M
cores: 4
memory: 16384
balloon: 0
scsihw: virtio-scsi-pci
scsi0: storage-test:vm-9014-disk-1,size=32G
net0: virtio=BC:24:11:AA:BB:CC,bridge=vmbr1,firewall=1,link_down=1
onboot: 0
ide2: iso-store:iso/TrueNAS-SCALE-25.10-test.iso,media=cdrom
status: stopped
tags: truenas,community-edition,25.10,install,pve8"
MOCK_VM_PRESENT=1
MOCK_VM_STATUS='stopped'
export MOCK_VM_CONFIG MOCK_VM_PRESENT MOCK_VM_STATUS
# shellcheck disable=SC2089,SC2090
printf -v MOCK_CLUSTER_JSON '%s' '[{"vmid":9014,"name":"truenas-ce-2510-install","node":"pve01","type":"qemu"}]'
# shellcheck disable=SC2090
export MOCK_CLUSTER_JSON

# Finalização é fechada por padrão, mesmo com VM válida e sem comandos mutantes.
reset_logs
set +e
finalize_truenas_template 9014 --confirm-installed --confirm-identity-clean >/dev/null 2>&1
default_finalize_rc=$?
set -e
[[ "$default_finalize_rc" -ne 0 ]]
! grep -Fq 'qm set' "$QM_LOG"
! grep -Fq 'qm template' "$QM_LOG"

# Mesmo aprovado, faltas nas declarações explícitas continuam bloqueando.
TRUENAS_FINALIZE_APPROVED=true
export TRUENAS_FINALIZE_APPROVED
reset_logs
set +e
finalize_truenas_template 9014 --confirm-installed >/dev/null 2>&1
missing_declaration_rc=$?
set -e
[[ "$missing_declaration_rc" -ne 0 ]]
! grep -Fq 'qm set' "$QM_LOG"

# A finalização liberada remove a ISO, escolhe o boot disk e só então converte.
reset_logs
finalize_truenas_template 9014 --confirm-installed --confirm-identity-clean >/dev/null 2>&1
grep -Fq 'qm set 9014 --delete ide2' "$QM_LOG"
grep -Fq 'qm set 9014 --boot order=scsi0' "$QM_LOG"
grep -Fq 'qm template 9014' "$QM_LOG"

# A configuração de rede não pode ganhar DHCP durante a finalização.
original_vm_config="$MOCK_VM_CONFIG"
MOCK_VM_CONFIG="${original_vm_config}
ipconfig0: ip=dhcp"
export MOCK_VM_CONFIG
reset_logs
set +e
finalize_truenas_template 9014 --confirm-installed --confirm-identity-clean >/dev/null 2>&1
dhcp_rc=$?
set -e
[[ "$dhcp_rc" -ne 0 ]]
! grep -Fq 'qm set' "$QM_LOG"
MOCK_VM_CONFIG="$original_vm_config"
export MOCK_VM_CONFIG

# O nome efetivo da VM é parte da identidade; um nome diferente bloqueia antes
# de qualquer mutação.
MOCK_VM_CONFIG="${MOCK_VM_CONFIG/name: truenas-ce-2510-install/name: other-truenas-name}"
export MOCK_VM_CONFIG
reset_logs
set +e
finalize_truenas_template 9014 --confirm-installed --confirm-identity-clean >/dev/null 2>&1
wrong_name_rc=$?
set -e
[[ "$wrong_name_rc" -ne 0 ]]
! grep -Fq 'qm set' "$QM_LOG"
MOCK_VM_CONFIG="$original_vm_config"
export MOCK_VM_CONFIG

# ISO errada e disco de dados inesperado falham fechado antes de mutar a VM.
MOCK_VM_CONFIG="${MOCK_VM_CONFIG/iso-store:iso\/TrueNAS-SCALE-25.10-test.iso/iso-store:iso\/other.iso}"
export MOCK_VM_CONFIG
reset_logs
set +e
finalize_truenas_template 9014 --confirm-installed --confirm-identity-clean >/dev/null 2>&1
wrong_iso_rc=$?
set -e
[[ "$wrong_iso_rc" -ne 0 ]]
! grep -Fq 'qm set' "$QM_LOG"

MOCK_VM_CONFIG="${MOCK_VM_CONFIG/ide2: iso-store:iso\/other.iso,media=cdrom/ide2: iso-store:iso\/TrueNAS-SCALE-25.10-test.iso,media=cdrom
scsi1: storage-test:vm-9014-disk-2,size=1T}"
export MOCK_VM_CONFIG
reset_logs
set +e
finalize_truenas_template 9014 --confirm-installed --confirm-identity-clean >/dev/null 2>&1
extra_disk_rc=$?
set -e
[[ "$extra_disk_rc" -ne 0 ]]
! grep -Fq 'qm set' "$QM_LOG"

printf '%s\n' 'TEST_TRUENAS_OK'
