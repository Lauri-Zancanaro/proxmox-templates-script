#!/usr/bin/env bash
# =============================================================================
# truenas-templates.sh - Preparação segura de VM TrueNAS Community Edition
# =============================================================================
# Este módulo implementa somente o fluxo de duas fases:
#   1. baixar/verificar a ISO e criar uma VM vazia de instalação;
#   2. finalizar uma VM instalada somente após confirmações explícitas.
#
# O módulo não instala o TrueNAS, não configura credenciais, não usa Cloud-Init,
# snippets, APT, fstrim, PCI passthrough ou discos de dados, e nunca cria clones.
# Deve ser carregado depois de config.env/config.local.env e scripts/utils.sh.
# =============================================================================

# Defaults deliberadamente locais ao módulo. A integração pode sobrescrevê-los
# em config.local.env sem adicionar o TrueNAS ao fluxo "all".
TRUENAS_VM_ID="${TRUENAS_VM_ID:-9014}"
TRUENAS_VM_NAME="${TRUENAS_VM_NAME:-truenas-ce-2510-install}"
TRUENAS_CORES="${TRUENAS_CORES:-4}"
TRUENAS_MEMORY="${TRUENAS_MEMORY:-16384}"
TRUENAS_BOOT_DISK_SIZE="${TRUENAS_BOOT_DISK_SIZE:-32G}"
TRUENAS_ISO_STORAGE="${TRUENAS_ISO_STORAGE:-${WINDOWS_ISO_STORAGE:-local}}"
TRUENAS_ISO_DOWNLOAD_DIR="${TRUENAS_ISO_DOWNLOAD_DIR:-${DOWNLOAD_DIR:-/var/lib/vz/template/iso}}"
TRUENAS_ISO_URL="${TRUENAS_ISO_URL:-https://download.sys.truenas.net/TrueNAS-SCALE-Goldeye/25.10.8/TrueNAS-SCALE-25.10.8.iso}"
TRUENAS_ISO_SHA256_URL="${TRUENAS_ISO_SHA256_URL:-https://download.sys.truenas.net/TrueNAS-SCALE-Goldeye/25.10.8/TrueNAS-SCALE-25.10.8.iso.sha256}"
# Este gate não é uma credencial. O valor padrão é fechado e só pode ser
# habilitado pela integração após aprovação do processo de identidade.
TRUENAS_FINALIZE_APPROVED="${TRUENAS_FINALIZE_APPROVED:-false}"

# =============================================================================
# Helpers de configuração e identificação
# =============================================================================

truenas_iso_filename() {
    local filename="${TRUENAS_ISO_FILENAME:-${TRUENAS_ISO_URL##*/}}"

    if [[ -z "$filename" || "$filename" == */* || "$filename" == "." ||
          "$filename" == ".." || "$filename" != *.iso ]]; then
        log_error "[truenas] Nome de ISO inválido; use somente um nome .iso sem caminhos."
        return 1
    fi

    printf '%s\n' "$filename"
}

truenas_iso_volume() {
    local filename="$1"
    local storage="${TRUENAS_ISO_STORAGE:-${WINDOWS_ISO_STORAGE:-local}}"

    if [[ -z "$filename" || "$filename" == */* || -z "$storage" ]]; then
        return 1
    fi

    printf '%s:iso/%s\n' "$storage" "$filename"
}

# Resolve o host path pelo utilitário do Proxmox. O fallback existe para testes
# isolados e para ambientes em que pvesm ainda não resolve o volume ausente.
truenas_iso_host_path() {
    local volume="$1"
    local filename="${volume##*/}"
    local fallback_dir="${TRUENAS_ISO_DOWNLOAD_DIR:-${DOWNLOAD_DIR:-/var/lib/vz/template/iso}}"

    if [[ -z "$volume" || -z "$filename" || "$filename" == "$volume" ||
          "$filename" == */* ]]; then
        return 1
    fi

    if command -v pvesm &>/dev/null; then
        local resolved
        if resolved=$(pvesm path "$volume" 2>/dev/null) && [[ -n "$resolved" ]]; then
            printf '%s\n' "$resolved"
            return 0
        fi
    fi

    printf '%s/%s\n' "$fallback_dir" "$filename"
}

truenas_validate_sha256() {
    local value="${1:-}"

    [[ "$value" =~ ^[[:xdigit:]]{64}$ ]]
}

truenas_boot_disk_gib() {
    local size="${TRUENAS_BOOT_DISK_SIZE:-}"

    if [[ ! "$size" =~ ^([1-9][0-9]*)G$ ]]; then
        log_error "[truenas] Tamanho do boot disk deve ser um número inteiro em GiB com sufixo G: ${size}"
        return 1
    fi

    printf '%s\n' "${BASH_REMATCH[1]}"
}

# Extrai o hash oficial tanto do formato bare-hash publicado pelo CDN como do
# formato tradicional "hash  nome.iso". Nunca aceita um valor que não seja
# exatamente um SHA-256 hexadecimal de 64 caracteres.
truenas_checksum_from_document() {
    local document="$1"
    local image_file="$2"
    local expected_hash

    if ! expected_hash=$(awk -v target="$image_file" '
        function normalized_name(value) {
            sub(/^\*/, "", value)
            sub(/^\.\//, "", value)
            return value
        }
        {
            if (length($1) == 64 && $1 !~ /[^[:xdigit:]]/ &&
                (NF == 1 || normalized_name($2) == target)) {
                print tolower($1)
                found = 1
                exit
            }
        }
        END {
            if (!found) {
                exit 1
            }
        }
    ' <<< "$document"); then
        log_error "[truenas] O checksum oficial não contém SHA-256 válido para '${image_file}'."
        return 1
    fi

    if ! truenas_validate_sha256 "$expected_hash"; then
        log_error "[truenas] O checksum extraído não é um SHA-256 hexadecimal de 64 caracteres."
        return 1
    fi

    printf '%s\n' "$expected_hash"
}

truenas_expected_iso_sha256() {
    local image_file="$1"
    local configured_hash="${TRUENAS_ISO_SHA256:-}"
    local checksum_url="${TRUENAS_ISO_SHA256_URL:-}"
    local document expected_hash

    if [[ -n "$configured_hash" ]]; then
        if ! truenas_validate_sha256 "$configured_hash"; then
            log_error "[truenas] TRUENAS_ISO_SHA256 deve conter exatamente 64 hexadecimais."
            return 1
        fi
        printf '%s\n' "${configured_hash,,}"
        return 0
    fi

    if [[ "$checksum_url" != https://* ]]; then
        log_error "[truenas] A URL do checksum da ISO deve usar HTTPS."
        return 1
    fi

    if ! document=$(wget --https-only -q -O - "$checksum_url"); then
        log_error "[truenas] Não foi possível baixar o checksum oficial por HTTPS."
        return 1
    fi

    if ! expected_hash=$(truenas_checksum_from_document "$document" "$image_file"); then
        return 1
    fi

    printf '%s\n' "$expected_hash"
}

truenas_verify_iso_file() {
    local image_path="$1"
    local image_file="${2:-$(basename "$image_path")}"
    local expected_hash actual_hash

    if [[ ! -f "$image_path" ]]; then
        log_error "[truenas] ISO não encontrada para validação: ${image_path}"
        return 1
    fi

    if ! expected_hash=$(truenas_expected_iso_sha256 "$image_file"); then
        return 1
    fi
    if ! actual_hash=$(sha256sum -- "$image_path" | awk '{print tolower($1)}'); then
        log_error "[truenas] Não foi possível calcular o SHA-256 da ISO '${image_file}'."
        return 1
    fi

    if [[ "$actual_hash" != "$expected_hash" ]]; then
        log_error "[truenas] SHA-256 divergente para '${image_file}'; cache/download rejeitado."
        log_error "[truenas] Esperado: ${expected_hash}"
        log_error "[truenas] Obtido:   ${actual_hash}"
        return 1
    fi

    log_info "[truenas] SHA-256 oficial validado para '${image_file}'."
    return 0
}

# Download atômico no mesmo diretório: um arquivo já existente nunca é
# sobrescrito, mesmo quando está divergente ou quando surge durante o download.
download_truenas_iso() {
    local image_file volume image_path temp_path

    if [[ "$TRUENAS_ISO_URL" != https://* ]]; then
        log_error "[truenas] A URL da ISO deve usar HTTPS."
        return 1
    fi

    if ! image_file=$(truenas_iso_filename) ||
       ! volume=$(truenas_iso_volume "$image_file") ||
       ! image_path=$(truenas_iso_host_path "$volume"); then
        log_error "[truenas] Não foi possível resolver o volume da ISO no storage configurado."
        return 1
    fi

    if [[ -e "$image_path" || -L "$image_path" ]]; then
        log_info "[truenas] ISO em cache encontrada: ${image_path}"
        if ! truenas_verify_iso_file "$image_path"; then
            log_error "[truenas] Cache divergente; a ISO existente não será sobrescrita."
            return 1
        fi
        printf '%s\n' "$image_path"
        return 0
    fi

    if ! mkdir -p "$(dirname "$image_path")"; then
        log_error "[truenas] Não foi possível criar o diretório da ISO: $(dirname "$image_path")"
        return 1
    fi

    if ! temp_path=$(mktemp "${image_path}.part.XXXXXX"); then
        log_error "[truenas] Não foi possível criar arquivo temporário para a ISO."
        return 1
    fi

    log_info "[truenas] Baixando ISO por HTTPS para arquivo temporário."
    if ! wget --https-only -q -O "$temp_path" "$TRUENAS_ISO_URL"; then
        rm -f -- "$temp_path"
        log_error "[truenas] Download HTTPS da ISO falhou."
        return 1
    fi

    if ! truenas_verify_iso_file "$temp_path" "$image_file"; then
        rm -f -- "$temp_path"
        log_error "[truenas] Download rejeitado antes de entrar no cache."
        return 1
    fi

    if [[ -e "$image_path" || -L "$image_path" ]]; then
        rm -f -- "$temp_path"
        log_error "[truenas] A ISO apareceu no cache durante o download; nada foi sobrescrito."
        return 1
    fi

    # ln não substitui um destino existente e o temporário está no mesmo
    # diretório, portanto a publicação não pode sobrescrever cache concorrente.
    if ! ln -- "$temp_path" "$image_path"; then
        rm -f -- "$temp_path"
        log_error "[truenas] Não foi possível publicar a ISO sem sobrescrever o cache."
        return 1
    fi
    rm -f -- "$temp_path"
    chmod 0644 -- "$image_path" 2>/dev/null || true

    log_info "[truenas] ISO verificada e armazenada: ${image_path}"
    printf '%s\n' "$image_path"
}

truenas_validate_vm_name() {
    local name="${1:-}"

    if [[ -z "$name" || "$name" == *[[:space:]]* ]]; then
        log_error "[truenas] Nome de VM inválido."
        return 1
    fi
}

truenas_validate_prepare_settings() {
    local vmid="$1"

    if [[ ! "$vmid" =~ ^[0-9]+$ || "$vmid" -le 0 ]]; then
        log_error "[truenas] VMID inválido: ${vmid}"
        return 1
    fi
    if [[ ! "$TRUENAS_CORES" =~ ^[1-9][0-9]*$ ||
          ! "$TRUENAS_MEMORY" =~ ^[1-9][0-9]*$ ]]; then
        log_error "[truenas] CPU/RAM devem ser números positivos."
        return 1
    fi
    if ! truenas_boot_disk_gib >/dev/null; then
        return 1
    fi
    if [[ "$TRUENAS_CORES" != 4 || "$TRUENAS_MEMORY" != 16384 ||
          "$TRUENAS_BOOT_DISK_SIZE" != 32G ]]; then
        log_warn "[truenas] Recursos sobrescritos: cores=${TRUENAS_CORES}, memory=${TRUENAS_MEMORY}, boot=${TRUENAS_BOOT_DISK_SIZE}."
    fi
}

truenas_check_environment() {
    local vmid="$1"
    local iso_storage="${TRUENAS_ISO_STORAGE:-${WINDOWS_ISO_STORAGE:-local}}"

    if ! check_storage "$STORAGE_POOL"; then
        return 1
    fi
    if [[ "$iso_storage" != "$STORAGE_POOL" ]] && ! check_storage "$iso_storage"; then
        return 1
    fi
    if ! check_bridge "$BRIDGE_NET"; then
        return 1
    fi
    if ! assert_vmid_available "$vmid" "$TRUENAS_VM_NAME"; then
        return 1
    fi
}

# =============================================================================
# Fase 1: preparar VM de instalação (não cria template nem inicia a VM)
# =============================================================================

prepare_truenas_vm() {
    local vmid="${1:-$TRUENAS_VM_ID}"
    local requested_name="${2:-$TRUENAS_VM_NAME}"
    local iso_path iso_file iso_volume

    if [[ "$#" -gt 2 ]]; then
        log_error "[truenas] Uso: prepare_truenas_vm [VMID] [NOME]"
        return 2
    fi
    if [[ "$requested_name" != "$TRUENAS_VM_NAME" ]]; then
        log_error "[truenas] O nome de preparação deve ser exatamente TRUENAS_VM_NAME: ${TRUENAS_VM_NAME}"
        return 1
    fi
    if ! truenas_validate_prepare_settings "$vmid"; then
        return 1
    fi
    if ! truenas_validate_vm_name "$TRUENAS_VM_NAME"; then
        return 1
    fi

    log_info "[truenas] Preparando VM de instalação ${TRUENAS_VM_NAME} (VMID: ${vmid})."
    if ! truenas_check_environment "$vmid"; then
        log_error "[truenas] Pré-flight falhou; nenhuma VM foi criada."
        return 1
    fi
    if ! iso_path=$(download_truenas_iso); then
        return 1
    fi
    iso_file=$(basename "$iso_path")
    if ! iso_volume=$(truenas_iso_volume "$iso_file"); then
        log_error "[truenas] Não foi possível montar o volume Proxmox da ISO."
        return 1
    fi

    # Somente o boot disk é criado. A capacidade de dados deve ser planejada e
    # adicionada separadamente pelo responsável operacional, se autorizada.
    if ! qm create "$vmid" \
        --name "$TRUENAS_VM_NAME" \
        --ostype l26 \
        --machine q35 \
        --bios ovmf \
        --efidisk0 "${STORAGE_POOL}:1,efitype=4m,pre-enrolled-keys=0" \
        --cpu host \
        --cores "$TRUENAS_CORES" \
        --memory "$TRUENAS_MEMORY" \
        --balloon 0 \
        --onboot 0 \
        --scsihw virtio-scsi-pci \
        --scsi0 "${STORAGE_POOL}:$(truenas_boot_disk_gib),serial=MANUS-TN-${vmid}" \
        --net0 "virtio,bridge=${BRIDGE_NET},firewall=1,link_down=1" \
        --serial0 socket \
        --vga std \
        --ide2 "${iso_volume},media=cdrom" \
        --boot 'order=ide2' \
        --description "TrueNAS Community Edition 25.10 installation VM; install manually before finalization." \
        --tags "truenas,community-edition,25.10,install,pve${PVE_MAJOR_VERSION:-8}"; then
        log_error "[truenas] Falha ao criar a VM de instalação ${vmid}."
        return 1
    fi

    log_info "[truenas] VM ${vmid} criada sem iniciar e sem converter para template."
    log_info "[truenas] Próxima fase: instalação manual pelo console Proxmox; nenhuma credencial é gerada por este módulo."
    log_info "[truenas] Após instalar, desligue a VM e use o finalizador somente com as confirmações exigidas."
    return 0
}

# Aliases explícitos para a integração da CLI sem adicionar o módulo ao "all".
prepare_truenas_template() {
    prepare_truenas_vm "$@"
}

create_truenas_template() {
    prepare_truenas_vm "$@"
}

# =============================================================================
# Fase 2: finalizar somente após instalação e identidade confirmadas
# =============================================================================

truenas_expected_tags() {
    printf '%s\n' truenas community-edition 25.10 install "pve${PVE_MAJOR_VERSION:-8}" |
        LC_ALL=C sort -u | paste -sd';' -
}

truenas_normalized_tags() {
    local tags="$1"
    tr ',;' '\n' <<< "$tags" |
        sed '/^[[:space:]]*$/d' |
        LC_ALL=C sort -u | paste -sd';' -
}

truenas_config_has_required_hardware() {
    local vm_config="$1"

    grep -q '^machine: q35$' <<< "$vm_config" || return 1
    grep -q '^bios: ovmf$' <<< "$vm_config" || return 1
    grep -q "^cores: ${TRUENAS_CORES}$" <<< "$vm_config" || return 1
    grep -q "^memory: ${TRUENAS_MEMORY}$" <<< "$vm_config" || return 1
    grep -q '^balloon: 0$' <<< "$vm_config" || return 1
    grep -Eq '^scsihw: virtio-scsi-(pci|single)$' <<< "$vm_config" || return 1
    grep -q "^scsi0: ${STORAGE_POOL}:.*size=${TRUENAS_BOOT_DISK_SIZE}" <<< "$vm_config" || return 1
    grep -q "^efidisk0: ${STORAGE_POOL}:" <<< "$vm_config" || return 1
    grep -Eq "^net0: virtio(=[^,[:space:]]+)?,bridge=${BRIDGE_NET}(,|$)" <<< "$vm_config" || return 1
    grep -Eq '^net0: .*,firewall=1(,|$)' <<< "$vm_config" || return 1
    grep -Eq '^net0: .*,link_down=1(,|$)' <<< "$vm_config" || return 1
    grep -q '^onboot: 0$' <<< "$vm_config" || return 1
    if grep -Eq '^ipconfig[0-9]+:' <<< "$vm_config"; then
        return 1
    fi
    if grep -q '^efidisk0: .*pre-enrolled-keys=1' <<< "$vm_config"; then
        return 1
    fi
    if grep -q '^tpmstate[0-9]*: ' <<< "$vm_config" ||
       grep -q '^hostpci[0-9]*: ' <<< "$vm_config"; then
        return 1
    fi
}

truenas_config_has_only_expected_disks() {
    local vm_config="$1"
    local disk_key
    local disk_keys=()

    mapfile -t disk_keys < <(awk -F: '/^(scsi|sata|virtio|ide|efidisk|tpmstate|hostpci)[0-9]+:/{print $1}' <<< "$vm_config")
    for disk_key in "${disk_keys[@]}"; do
        case "$disk_key" in
            scsi0|efidisk0|ide2) ;;
            *)
                log_error "[truenas] Disco/dispositivo não autorizado na VM: ${disk_key}"
                return 1
                ;;
        esac
    done
}

# Flags obrigatórias são declarações operacionais, não automação de instalação:
# o chamador precisa afirmar que instalou e que o procedimento de identidade foi
# executado/revisado fora deste módulo.
finalize_truenas_template() {
    local vmid="${1:-}"
    local confirm_installed=false
    local confirm_identity_clean=false
    local arg
    local expected_name="${TRUENAS_VM_NAME}"
    local inventory_rc=0 vm_config status_output status vm_name
    local vm_tags normalized_tags expected_tags
    local ide2_config ide2_volume expected_iso_volume
    local disk_key
    local disk_keys=()

    if [[ -z "$vmid" ]]; then
        log_error "[truenas] Uso: finalize_truenas_template <VMID> --confirm-installed --confirm-identity-clean"
        return 2
    fi
    shift || true
    while [[ "$#" -gt 0 ]]; do
        arg="$1"
        case "$arg" in
            --confirm-installed) confirm_installed=true ;;
            --confirm-identity-clean) confirm_identity_clean=true ;;
            *)
                log_error "[truenas] Opção de finalização desconhecida: ${arg}"
                return 2
                ;;
        esac
        shift
    done

    if [[ "$TRUENAS_FINALIZE_APPROVED" != true ]]; then
        log_error "[truenas] Finalização bloqueada: TRUENAS_FINALIZE_APPROVED não está true."
        log_error "[truenas] O processo de identidade precisa ser aprovado pela integração antes de habilitar este gate."
        return 1
    fi
    if [[ "$confirm_installed" != true || "$confirm_identity_clean" != true ]]; then
        log_error "[truenas] Finalização bloqueada: confirme instalação e identidade com as duas flags explícitas."
        return 1
    fi
    if [[ "$vmid" != "$TRUENAS_VM_ID" ]]; then
        log_error "[truenas] VMID ${vmid} não corresponde ao VMID TrueNAS configurado (${TRUENAS_VM_ID})."
        return 1
    fi

    if ! truenas_validate_prepare_settings "$vmid"; then
        return 1
    fi
    if ! truenas_validate_vm_name "$expected_name"; then
        return 1
    fi

    cluster_vmid_exists "$vmid" || inventory_rc=$?
    case "$inventory_rc" in
        0) ;;
        1)
            log_error "[truenas] VMID ${vmid} não existe no inventário global do cluster."
            return 1
            ;;
        *)
            log_error "[truenas] Inventário global indisponível ou inválido; finalização bloqueada."
            return 1
            ;;
    esac

    if ! qm status "$vmid" &>/dev/null; then
        log_error "[truenas] VM ${vmid} não está disponível no nó atual."
        return 1
    fi
    if ! vm_config=$(qm config "$vmid" 2>/dev/null); then
        log_error "[truenas] Não foi possível ler a configuração da VM ${vmid}."
        return 1
    fi
    if grep -q '^template: 1$' <<< "$vm_config"; then
        log_error "[truenas] VM ${vmid} já é um template."
        return 1
    fi
    vm_name=$(awk -F': ' '/^name:/{print $2; exit}' <<< "$vm_config")
    if [[ "$vm_name" != "$expected_name" ]]; then
        log_error "[truenas] Nome inesperado; esperado '${expected_name}'."
        return 1
    fi

    vm_tags=$(awk -F': ' '/^tags:/{print $2; exit}' <<< "$vm_config")
    normalized_tags=$(truenas_normalized_tags "$vm_tags")
    expected_tags=$(truenas_expected_tags)
    if [[ "$normalized_tags" != "$expected_tags" ]]; then
        log_error "[truenas] Tags inesperadas; a identidade da VM não foi confirmada."
        return 1
    fi
    if ! truenas_config_has_required_hardware "$vm_config" ||
       ! truenas_config_has_only_expected_disks "$vm_config"; then
        log_error "[truenas] Hardware/discos não correspondem à preparação TrueNAS segura."
        return 1
    fi

    if ! status_output=$(qm status "$vmid" 2>/dev/null); then
        log_error "[truenas] Não foi possível consultar o estado da VM ${vmid}."
        return 1
    fi
    status=$(awk '{print $2}' <<< "$status_output")
    if [[ "$status" != stopped ]]; then
        log_error "[truenas] VM ${vmid} precisa estar desligada; status atual: ${status:-desconhecido}."
        return 1
    fi

    # Se a ISO ainda estiver anexada, só a mídia esperada é aceita. Se o
    # operador já a removeu após a instalação, a ausência também é aceitável.
    ide2_config=$(awk -F': ' '/^ide2:/{print $2; exit}' <<< "$vm_config")
    if [[ -n "$ide2_config" ]]; then
        ide2_volume="${ide2_config%%,*}"
        if ! expected_iso_volume=$(truenas_iso_volume "${TRUENAS_ISO_FILENAME:-${TRUENAS_ISO_URL##*/}}") ||
           [[ "$ide2_volume" != "$expected_iso_volume" ]]; then
            log_error "[truenas] A mídia ide2 não corresponde à ISO TrueNAS esperada."
            return 1
        fi
    fi

    log_info "[truenas] Declarações e checagens aprovadas; removendo somente a mídia de instalação."
    if [[ -n "$ide2_config" ]] && ! qm set "$vmid" --delete ide2; then
        log_error "[truenas] Falha ao remover a ISO de instalação."
        return 1
    fi
    if ! qm set "$vmid" --boot order=scsi0; then
        log_error "[truenas] Falha ao configurar boot no disco TrueNAS."
        return 1
    fi
    if ! qm template "$vmid"; then
        log_error "[truenas] Falha ao converter VM ${vmid} em template."
        return 1
    fi

    log_info "[truenas] Template TrueNAS finalizado: VMID ${vmid}. Nenhum clone foi criado."
    return 0
}

finalize_truenas_vm() {
    finalize_truenas_template "$@"
}
