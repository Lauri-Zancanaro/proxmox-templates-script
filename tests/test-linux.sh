#!/usr/bin/env bash
set -euo pipefail
# O teste fornece os comandos externos usados pelos módulos; não requer Proxmox nem rede.
# shellcheck disable=SC2034

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
MOCK_DIR="$(mktemp -d)"
TEST_DIR="$(mktemp -d)"
trap 'rm -rf "$MOCK_DIR" "$TEST_DIR"' EXIT

cat > "${MOCK_DIR}/pvesh" <<'MOCK'
#!/usr/bin/env bash
if [[ "$1" == get && "$2" == /cluster/resources ]]; then
    printf '%s\n' "${MOCK_CLUSTER_JSON:-[]}"
    exit 0
fi
exit 1
MOCK

cat > "${MOCK_DIR}/pvesm" <<'MOCK'
#!/usr/bin/env bash
if [[ "$1" == path ]]; then
    printf '%s\n' "${MOCK_SNIPPET_FILE}"
    exit 0
fi
exit 1
MOCK

cat > "${MOCK_DIR}/qm" <<'MOCK'
#!/usr/bin/env bash
printf 'qm %s\n' "$*" >> "${MOCK_QM_LOG}"
printf 'qm %s\n' "$*" >> "${MOCK_SEQUENCE_LOG}"
case "$1" in
    create|set|disk|template|destroy)
        exit 0
        ;;
    importdisk)
        printf '%s\n' 'successfully imported disk as unused0: storage-test:vm-9013-disk-0'
        exit 0
        ;;
    config)
        printf '%s\n' 'unused0: storage-test:vm-9013-disk-0'
        printf '%s\n' 'scsi0: storage-test:vm-9013-disk-0,size=8G'
        exit 0
        ;;
    status)
        exit 1
        ;;
    *)
        exit 1
        ;;
esac
MOCK

cat > "${MOCK_DIR}/wget" <<'MOCK'
#!/usr/bin/env bash
url="${!#}"
if [[ "$url" == *SHA256SUMS ]]; then
    printf 'checksum\n' >> "${MOCK_SEQUENCE_LOG}"
    printf 'checksum %s\n' "$url" >> "${MOCK_WGET_LOG}"
    case "${MOCK_SHA_MODE}" in
        success)
            printf '%s  ubuntu-20.04-server-cloudimg-amd64.img\n' "${MOCK_EXPECTED_HASH}"
            ;;
        mismatch)
            printf '%064d  ubuntu-20.04-server-cloudimg-amd64.img\n' 0
            ;;
        missing)
            printf '%s  another-image.img\n' "${MOCK_EXPECTED_HASH}"
            ;;
        invalid)
            printf 'not-a-sha256  ubuntu-20.04-server-cloudimg-amd64.img\n'
            ;;
        *)
            exit 1
            ;;
    esac
    exit 0
fi

output=''
while [[ $# -gt 0 ]]; do
    if [[ "$1" == -O ]]; then
        shift
        output="$1"
    fi
    shift
done
printf 'image %s\n' "$url" >> "${MOCK_WGET_LOG}"
printf 'image\n' >> "${MOCK_SEQUENCE_LOG}"
cp "${MOCK_SOURCE_IMAGE}" "$output"
MOCK

chmod +x "${MOCK_DIR}"/*

# shellcheck source=../config.env
source "${PROJECT_DIR}/config.env"
# shellcheck disable=SC2034
LOG_FILE=""
# shellcheck source=../scripts/utils.sh
source "${PROJECT_DIR}/scripts/utils.sh"
# shellcheck source=../scripts/linux-templates.sh
source "${PROJECT_DIR}/scripts/linux-templates.sh"

# shellcheck disable=SC2034
DOWNLOAD_DIR="${TEST_DIR}/images"
STORAGE_POOL='storage-test'
SNIPPETS_STORAGE='storage-test'
BRIDGE_NET='vmbr1'
CI_PASSWORD=''
CI_SSHKEY="${TEST_DIR}/id_ed25519.pub"
ENABLE_QEMU_AGENT=true
ENABLE_FSTRIM=true
CLEANUP_IMAGES=false
PVE_MAJOR_VERSION=8
PVE_FULL_VERSION='8.0'
MOCK_SNIPPET_FILE="${TEST_DIR}/snippets/qemu-guest-agent.yaml"
MOCK_SOURCE_IMAGE="${TEST_DIR}/ubuntu-20.04-server-cloudimg-amd64.img"
MOCK_QM_LOG="${TEST_DIR}/qm.log"
MOCK_WGET_LOG="${TEST_DIR}/wget.log"
MOCK_SEQUENCE_LOG="${TEST_DIR}/sequence.log"
export PATH="${MOCK_DIR}:${PATH}"
export DOWNLOAD_DIR STORAGE_POOL SNIPPETS_STORAGE BRIDGE_NET CI_PASSWORD CI_SSHKEY
export ENABLE_QEMU_AGENT ENABLE_FSTRIM CLEANUP_IMAGES PVE_MAJOR_VERSION PVE_FULL_VERSION
export MOCK_SNIPPET_FILE MOCK_SOURCE_IMAGE MOCK_QM_LOG MOCK_WGET_LOG MOCK_SEQUENCE_LOG

mkdir -p "$DOWNLOAD_DIR"
printf '%s\n' 'ssh-ed25519 AAAA-test-key test' > "$CI_SSHKEY"
dd if=/dev/zero of="$MOCK_SOURCE_IMAGE" bs=1M count=2 status=none
MOCK_EXPECTED_HASH="$(sha256sum "$MOCK_SOURCE_IMAGE" | awk '{print $1}')"
export MOCK_EXPECTED_HASH

# Mapeamento Focal, novo ID e IDs já existentes permanecem explícitos e estáveis.
[[ "$VMID_UBUNTU_2004" == 9013 ]]
[[ "$VMID_UBUNTU_2404" == 9001 ]]
[[ "$VMID_UBUNTU_2604" == 9009 ]]
[[ "$VMID_WIN_2019" == 9012 ]]
[[ "$URL_UBUNTU_2004" == 'https://cloud-images.ubuntu.com/releases/focal/release/ubuntu-20.04-server-cloudimg-amd64.img' ]]
[[ "$URL_UBUNTU_2004_SHA256SUMS" == 'https://cloud-images.ubuntu.com/releases/focal/release/SHA256SUMS' ]]

(
    create_linux_template() {
        printf '%s\n' "$1" "$2" "$3" "$4" "$5" "$6"
    }

    mapping="$(create_ubuntu_2004_template)"
    grep -Fxq '9013' <<< "$mapping"
    grep -Fxq 'ubuntu-2004-template' <<< "$mapping"
    grep -Fxq "$URL_UBUNTU_2004" <<< "$mapping"
    grep -Fxq 'l26' <<< "$mapping"
    grep -Fxq "$URL_UBUNTU_2004_SHA256SUMS" <<< "$mapping"
)

help_output="$(bash "${PROJECT_DIR}/proxmox-templates.sh" help)"
grep -Fq 'ubuntu-2004' <<< "$help_output"

reset_scenario() {
    rm -f "${DOWNLOAD_DIR}/ubuntu-20.04-server-cloudimg-amd64.img"
    : > "$MOCK_QM_LOG"
    : > "$MOCK_WGET_LOG"
    : > "$MOCK_SEQUENCE_LOG"
    MOCK_CLUSTER_JSON='[]'
    export MOCK_CLUSTER_JSON
}

# VMID ocupado no inventário global falha fechado e não executa qm create.
reset_scenario
# shellcheck disable=SC2089,SC2090
printf -v MOCK_CLUSTER_JSON '%s' '[{"vmid":9013,"name":"existing-vm","node":"pve01","type":"qemu"}]'
# shellcheck disable=SC2090
export MOCK_CLUSTER_JSON
set +e
create_ubuntu_2004_template >/dev/null 2>&1
collision_rc=$?
set -e
[[ "$collision_rc" -ne 0 ]]
! grep -Fq 'qm create' "$MOCK_QM_LOG"

# Manifesto ausente para o nome exato falha antes de criar a VM.
reset_scenario
MOCK_SHA_MODE=missing
export MOCK_SHA_MODE
set +e
create_ubuntu_2004_template >/dev/null 2>&1
missing_rc=$?
set -e
[[ "$missing_rc" -ne 0 ]]
! grep -Fq 'qm create' "$MOCK_QM_LOG"

# Hash divergente também bloqueia a criação.
reset_scenario
MOCK_SHA_MODE=mismatch
export MOCK_SHA_MODE
set +e
create_ubuntu_2004_template >/dev/null 2>&1
mismatch_rc=$?
set -e
[[ "$mismatch_rc" -ne 0 ]]
! grep -Fq 'qm create' "$MOCK_QM_LOG"

# Hash malformado ou falha HTTP devem bloquear a criação antes de qualquer qm.
for failure_mode in invalid download-failure; do
    reset_scenario
    MOCK_SHA_MODE="$failure_mode"
    export MOCK_SHA_MODE
    if create_ubuntu_2004_template >/dev/null 2>&1; then
        echo "ERRO: manifesto ${failure_mode} deveria bloquear criação." >&2
        exit 1
    fi
    [[ ! -s "$MOCK_QM_LOG" ]]
done

# Hash válido permite a criação; o checksum deve aparecer antes de qm create.
reset_scenario
MOCK_SHA_MODE=success
export MOCK_SHA_MODE
create_ubuntu_2004_template >/dev/null 2>&1
checksum_line="$(grep -n '^checksum$' "$MOCK_SEQUENCE_LOG" | head -n1 | cut -d: -f1)"
create_line="$(grep -n '^qm create ' "$MOCK_SEQUENCE_LOG" | head -n1 | cut -d: -f1)"
[[ -n "$checksum_line" && -n "$create_line" && "$checksum_line" -lt "$create_line" ]]
grep -Fq 'qm create 9013 --name ubuntu-2004-template' "$MOCK_QM_LOG"
grep -Fq -- '--net0 virtio,bridge=vmbr1' "$MOCK_QM_LOG"
grep -Fq 'qm set 9013 --scsihw virtio-scsi-pci' "$MOCK_QM_LOG"
grep -Fq 'qm set 9013 --ipconfig0 ip=dhcp' "$MOCK_QM_LOG"
grep -Fq 'qm disk resize 9013 scsi0 32G' "$MOCK_QM_LOG"
grep -Fq 'qm template 9013' "$MOCK_QM_LOG"
! grep -Fq 'qm start' "$MOCK_QM_LOG"

# Imagem em cache ainda exige um novo download HTTPS do manifesto e é revalidada.
: > "$MOCK_QM_LOG"
: > "$MOCK_WGET_LOG"
: > "$MOCK_SEQUENCE_LOG"
create_ubuntu_2004_template >/dev/null 2>&1
grep -Fq 'checksum https://cloud-images.ubuntu.com/releases/focal/release/SHA256SUMS' "$MOCK_WGET_LOG"
! grep -Fq 'image https://cloud-images.ubuntu.com/releases/focal/release/ubuntu-20.04-server-cloudimg-amd64.img' "$MOCK_WGET_LOG"

# Corrupção no arquivo em cache não pode passar pela verificação SHA-256.
printf 'corrupted' >> "${DOWNLOAD_DIR}/ubuntu-20.04-server-cloudimg-amd64.img"
: > "$MOCK_QM_LOG"
if create_ubuntu_2004_template >/dev/null 2>&1; then
    echo 'ERRO: cache corrompido deveria bloquear criação.' >&2
    exit 1
fi
[[ ! -s "$MOCK_QM_LOG" ]]

# Não aceitar manifesto HTTP por override local.
if verify_image_checksum "$MOCK_SOURCE_IMAGE" 'http://example.invalid/SHA256SUMS' >/dev/null 2>&1; then
    echo 'ERRO: checksum HTTP deveria ser rejeitado.' >&2
    exit 1
fi

printf '%s\n' 'TEST_LINUX_OK'
