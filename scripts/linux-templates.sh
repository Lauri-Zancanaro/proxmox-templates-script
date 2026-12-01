#!/usr/bin/env bash
# =============================================================================
# linux-templates.sh - Criação de templates Linux com Cloud-Init
# =============================================================================
# Este script contém as funções para download de cloud images e criação de
# templates Linux no Proxmox VE com suporte a Cloud-Init.
#
# Compatibilidade: Proxmox VE 8.x e 9.x
#
# Distribuições suportadas:
#   - Ubuntu 20.04 LTS (Focal Fossa)
#   - Ubuntu 24.04 LTS (Noble Numbat)
#   - Ubuntu 26.04 LTS (Resolute Raccoon)
#   - Debian 12 (Bookworm)
#   - Debian 13 (Trixie)
#   - CentOS Stream 9
#   - Rocky Linux 8
#   - Rocky Linux 9
#   - Oracle Linux 8.10
#   - Oracle Linux 9.8
#
# Referências:
#   - https://pve.proxmox.com/wiki/Cloud-Init_Support
#   - https://pve.proxmox.com/pve-docs/qm.1.html
# =============================================================================

# =============================================================================
# FUNÇÃO PRINCIPAL: Criar template Linux genérico
# =============================================================================
# Argumentos:
#   $1 - VMID do template
#   $2 - Nome do template
#   $3 - URL da cloud image
#   $4 - Tipo de OS (l26 para Linux 2.6+)
#   $5 - Descrição do template
#   $6 - URL HTTPS opcional do manifesto SHA256SUMS
# =============================================================================
verify_image_checksum() {
    local image_path="$1"
    local checksum_url="$2"
    local image_file
    image_file=$(basename "$image_path")

    if [[ "$checksum_url" != https://* ]]; then
        log_error "URL de checksum inválida para '${image_file}': somente HTTPS é aceito."
        return 1
    fi

    local manifest
    if ! manifest=$(wget --https-only -q -O - "$checksum_url"); then
        log_error "Não foi possível baixar o manifesto SHA256SUMS por HTTPS: ${checksum_url}"
        return 1
    fi

    # Comparar o nome do arquivo como valor literal evita interpretar o nome como
    # regex/glob. O manifesto oficial pode usar "arquivo" ou "*arquivo".
    local expected_hash
    if ! expected_hash=$(awk -v target="$image_file" '
        function normalized_name(value) {
            sub(/^\*/, "", value)
            sub(/^\.\//, "", value)
            return value
        }
        length($1) == 64 && $1 !~ /[^[:xdigit:]]/ {
            if (normalized_name($2) == target) {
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
    ' <<< "$manifest"); then
        log_error "SHA256SUMS não contém um hash SHA-256 válido para '${image_file}'."
        return 1
    fi

    local actual_hash
    if ! actual_hash=$(sha256sum -- "$image_path" | awk '{print tolower($1)}'); then
        log_error "Não foi possível calcular o SHA-256 da imagem '${image_file}'."
        return 1
    fi

    if [[ "$actual_hash" != "$expected_hash" ]]; then
        log_error "Checksum SHA-256 divergente para '${image_file}'."
        log_error "Esperado: ${expected_hash}"
        log_error "Obtido:   ${actual_hash}"
        return 1
    fi

    log_info "Checksum SHA-256 validado para '${image_file}'."
    return 0
}

create_linux_template() {
    local vmid="$1"
    local name="$2"
    local image_url="$3"
    local ostype="${4:-l26}"
    local description="${5:-Template criado automaticamente}"
    local checksum_url="${6:-}"

    log_info "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
    log_info "Iniciando criação do template: ${name} (VMID: ${vmid})"
    log_info "Proxmox VE: ${PVE_FULL_VERSION:-N/A} | QEMU: ${QEMU_FULL_VERSION:-N/A}"
    log_info "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"

    # -------------------------------------------------------------------------
    # Passo 1: Verificar e preparar VMID
    # -------------------------------------------------------------------------
    if ! assert_vmid_available "$vmid" "$name"; then
        log_error "Não foi possível preparar o VMID ${vmid}. Pulando '${name}'."
        return 1
    fi

    # -------------------------------------------------------------------------
    # Passo 2: Download da cloud image
    # -------------------------------------------------------------------------
    local image_path
    if ! image_path=$(download_image "$image_url" "$DOWNLOAD_DIR") || [[ -z "$image_path" ]]; then
        log_error "Falha no download da imagem para '${name}'. Pulando."
        return 1
    fi

    local image_file
    image_file=$(basename "$image_path")

    # A validação é feita também para imagens já armazenadas em cache e precisa
    # terminar com sucesso antes de qualquer qm create.
    if [[ -n "$checksum_url" ]] && ! verify_image_checksum "$image_path" "$checksum_url"; then
        log_error "Falha na validação de integridade da imagem para '${name}'. Pulando."
        return 1
    fi

    # -------------------------------------------------------------------------
    # Passo 3: Criar a VM base
    # -------------------------------------------------------------------------
    log_info "[${name}] Criando VM base (VMID: ${vmid})..."

    # Montar o comando base de criação da VM
    local create_args=(
        "$vmid"
        --name "$name"
        --ostype "$ostype"
        --memory "$LINUX_MEMORY"
        --cores "$LINUX_CORES"
        --cpu host
        --net0 "virtio,bridge=${BRIDGE_NET}"
        --description "$description"
        --tags "template,cloud-init,linux,pve${PVE_MAJOR_VERSION:-8}"
    )

    if ! qm create "${create_args[@]}"; then
        log_error "[${name}] Falha ao criar a VM base."
        return 1
    fi

    # -------------------------------------------------------------------------
    # Passo 4: Importar o disco da cloud image (compatível PVE 8/9)
    # -------------------------------------------------------------------------
    if ! import_disk_image "$vmid" "$image_path" "$STORAGE_POOL" "scsi0"; then
        log_error "[${name}] Falha ao importar o disco."
        qm destroy "$vmid" --purge 2>/dev/null
        return 1
    fi

    # -------------------------------------------------------------------------
    # Passo 5: Configurar SCSI controller e boot
    # -------------------------------------------------------------------------
    log_info "[${name}] Configurando hardware (SCSI, boot, serial)..."
    qm set "$vmid" --scsihw virtio-scsi-pci
    qm set "$vmid" --boot order=scsi0 --bootdisk scsi0

    # -------------------------------------------------------------------------
    # Passo 6: Configurar serial console e VGA
    # -------------------------------------------------------------------------
    # A maioria das cloud images requer serial console para funcionar
    # corretamente. Se a imagem não funcionar com serial, remova estas linhas.
    qm set "$vmid" --serial0 socket --vga serial0

    # -------------------------------------------------------------------------
    # Passo 7: Adicionar drive Cloud-Init
    # -------------------------------------------------------------------------
    log_info "[${name}] Adicionando drive Cloud-Init..."
    if ! qm set "$vmid" --ide2 "${STORAGE_POOL}:cloudinit"; then
        log_error "[${name}] Falha ao adicionar drive Cloud-Init."
        qm destroy "$vmid" --purge 2>/dev/null
        return 1
    fi

    # -------------------------------------------------------------------------
    # Passo 8: Habilitar QEMU Guest Agent
    # -------------------------------------------------------------------------
    if [[ "${ENABLE_QEMU_AGENT}" == "true" ]]; then
        log_info "[${name}] Habilitando QEMU Guest Agent..."
        local agent_opts="enabled=1"
        if [[ "${ENABLE_FSTRIM}" == "true" ]]; then
            agent_opts="enabled=1,fstrim_cloned_disks=1"
        fi
        qm set "$vmid" --agent "$agent_opts"

        # Criar snippet Cloud-Init para instalar qemu-guest-agent no primeiro boot
        # Usar storage compartilhado para que o snippet esteja disponível em todos os nós
        local snippet_storage="${SNIPPETS_STORAGE:-${STORAGE_POOL}}"
        local snippet_volume="${snippet_storage}:snippets/qemu-guest-agent.yaml"
        local snippet_file
        if ! snippet_file=$(pvesm path "$snippet_volume" 2>/dev/null); then
            log_error "[${name}] Não foi possível resolver o volume de snippet: ${snippet_volume}"
            qm destroy "$vmid" --purge 2>/dev/null
            return 1
        fi
        local snippets_dir
        snippets_dir=$(dirname "$snippet_file")

        if [[ ! -d "$snippets_dir" ]]; then
            log_info "[${name}] Criando diretório de snippets: ${snippets_dir}"
            mkdir -p "$snippets_dir"
        fi

        if [[ ! -f "$snippet_file" ]]; then
            log_info "[${name}] Criando snippet Cloud-Init para instalar qemu-guest-agent..."
            local snippet_tmp="${snippet_file}.tmp.$$"
            cat > "$snippet_tmp" << 'CLOUDINIT_EOF'
#cloud-config
package_update: true
packages:
  - qemu-guest-agent
runcmd:
  - systemctl enable qemu-guest-agent
  - systemctl start qemu-guest-agent
CLOUDINIT_EOF
            chmod 0644 "$snippet_tmp"
            mv "$snippet_tmp" "$snippet_file"
        fi

        # Aplicar snippet como vendor config via cicustom usando storage compartilhado
        log_info "[${name}] Aplicando snippet cicustom (storage: ${snippet_storage}) para instalação automática do qemu-guest-agent..."
        qm set "$vmid" --cicustom "vendor=${snippet_volume}"
    fi

    # -------------------------------------------------------------------------
    # Passo 9: Configurar Cloud-Init (usuário, senha, rede)
    # -------------------------------------------------------------------------
    log_info "[${name}] Configurando Cloud-Init (usuário, rede)..."
    qm set "$vmid" --ciuser "$CI_USER"

    if [[ -n "$CI_PASSWORD" ]]; then
        qm set "$vmid" --cipassword "$CI_PASSWORD"
    fi

    if [[ -n "$CI_SSHKEY" ]] && [[ -f "$CI_SSHKEY" ]]; then
        log_info "[${name}] Configurando chave SSH: ${CI_SSHKEY}"
        qm set "$vmid" --sshkeys "$CI_SSHKEY"
    fi

    # Configuração de rede
    if [[ "$CI_NETWORK" == "static" ]] && [[ -n "$CI_IP" ]] && [[ -n "$CI_GW" ]]; then
        qm set "$vmid" --ipconfig0 "ip=${CI_IP}/${CI_MASK},gw=${CI_GW}"
        if [[ -n "$CI_DNS" ]]; then
            qm set "$vmid" --nameserver "$CI_DNS"
        fi
        if [[ -n "$CI_SEARCHDOMAIN" ]]; then
            qm set "$vmid" --searchdomain "$CI_SEARCHDOMAIN"
        fi
    else
        qm set "$vmid" --ipconfig0 "ip=dhcp"
    fi

    # -------------------------------------------------------------------------
    # Passo 10: Redimensionar disco (se configurado)
    # -------------------------------------------------------------------------
    if [[ -n "$LINUX_DISK_RESIZE" ]]; then
        # Obter o tamanho atual do disco em bytes para comparar
        local current_size_bytes
        current_size_bytes=$(qm config "$vmid" | grep '^scsi0' | grep -oP 'size=\K[0-9]+[KMGT]?' || echo "0")
        
        # Converter tamanho desejado para número em GB
        local desired_gb
        desired_gb=$(echo "$LINUX_DISK_RESIZE" | grep -oP '^[0-9]+')
        
        # Converter tamanho atual para GB para comparação
        local current_gb=0
        if [[ "$current_size_bytes" =~ ^([0-9]+)G$ ]]; then
            current_gb="${BASH_REMATCH[1]}"
        elif [[ "$current_size_bytes" =~ ^([0-9]+)T$ ]]; then
            current_gb=$(( ${BASH_REMATCH[1]} * 1024 ))
        elif [[ "$current_size_bytes" =~ ^([0-9]+)M$ ]]; then
            current_gb=1  # Menor que 1G, resize seguro
        fi
        
        if [[ "$current_gb" -lt "$desired_gb" ]]; then
            log_info "[${name}] Redimensionando disco de ${current_size_bytes:-desconhecido} para ${LINUX_DISK_RESIZE}..."
            if ! qm disk resize "$vmid" scsi0 "$LINUX_DISK_RESIZE" 2>&1 | tee /dev/stderr; then
                log_warn "[${name}] Falha ao redimensionar disco. Continuando com tamanho atual."
            fi
        else
            log_info "[${name}] Disco atual (${current_size_bytes}) já é >= ${LINUX_DISK_RESIZE}. Pulando resize."
        fi
    fi

    # -------------------------------------------------------------------------
    # Passo 11: Converter para template
    # -------------------------------------------------------------------------
    log_info "[${name}] Convertendo VM para template..."
    if ! qm template "$vmid"; then
        log_error "[${name}] Falha ao converter para template."
        return 1
    fi

    # -------------------------------------------------------------------------
    # Passo 12: Limpeza (opcional)
    # -------------------------------------------------------------------------
    if [[ "${CLEANUP_IMAGES}" == "true" ]]; then
        log_info "[${name}] Removendo imagem baixada: ${image_file}"
        rm -f "$image_path"
    fi

    log_info "[${name}] Template criado com sucesso! (VMID: ${vmid})"
    echo ""
    return 0
}

# =============================================================================
# FUNÇÕES ESPECÍFICAS POR DISTRIBUIÇÃO
# =============================================================================

create_ubuntu_2004_template() {
    create_linux_template \
        "$VMID_UBUNTU_2004" \
        "ubuntu-2004-template" \
        "$URL_UBUNTU_2004" \
        "l26" \
        "Ubuntu 20.04 LTS (Focal Fossa) - Cloud-Init Template | PVE ${PVE_FULL_VERSION:-N/A} | Criado em: $(date '+%Y-%m-%d')" \
        "$URL_UBUNTU_2004_SHA256SUMS"
}

create_ubuntu_2404_template() {
    create_linux_template \
        "$VMID_UBUNTU_2404" \
        "ubuntu-2404-template" \
        "$URL_UBUNTU_2404" \
        "l26" \
        "Ubuntu 24.04 LTS (Noble Numbat) - Cloud-Init Template | PVE ${PVE_FULL_VERSION:-N/A} | Criado em: $(date '+%Y-%m-%d')"
}

create_ubuntu_2604_template() {
    create_linux_template \
        "$VMID_UBUNTU_2604" \
        "ubuntu-2604-template" \
        "$URL_UBUNTU_2604" \
        "l26" \
        "Ubuntu 26.04 LTS (Resolute Raccoon) - Cloud-Init Template | PVE ${PVE_FULL_VERSION:-N/A} | Criado em: $(date '+%Y-%m-%d')"
}

create_debian_12_template() {
    create_linux_template \
        "$VMID_DEBIAN_12" \
        "debian-12-template" \
        "$URL_DEBIAN_12" \
        "l26" \
        "Debian 12 (Bookworm) - Cloud-Init Template | PVE ${PVE_FULL_VERSION:-N/A} | Criado em: $(date '+%Y-%m-%d')"
}

create_debian_13_template() {
    create_linux_template \
        "$VMID_DEBIAN_13" \
        "debian-13-template" \
        "$URL_DEBIAN_13" \
        "l26" \
        "Debian 13 (Trixie) - Cloud-Init Template | PVE ${PVE_FULL_VERSION:-N/A} | Criado em: $(date '+%Y-%m-%d')"
}

create_centos_stream9_template() {
    create_linux_template \
        "$VMID_CENTOS_STREAM_9" \
        "centos-stream9-template" \
        "$URL_CENTOS_STREAM_9" \
        "l26" \
        "CentOS Stream 9 - Cloud-Init Template | PVE ${PVE_FULL_VERSION:-N/A} | Criado em: $(date '+%Y-%m-%d')"
}

create_rocky_8_template() {
    create_linux_template \
        "$VMID_ROCKY_8" \
        "rocky-8-template" \
        "$URL_ROCKY_8" \
        "l26" \
        "Rocky Linux 8 - Cloud-Init Template | PVE ${PVE_FULL_VERSION:-N/A} | Criado em: $(date '+%Y-%m-%d')"
}

create_rocky_9_template() {
    create_linux_template \
        "$VMID_ROCKY_9" \
        "rocky-9-template" \
        "$URL_ROCKY_9" \
        "l26" \
        "Rocky Linux 9 - Cloud-Init Template | PVE ${PVE_FULL_VERSION:-N/A} | Criado em: $(date '+%Y-%m-%d')"
}

create_oracle_8_template() {
    create_linux_template \
        "$VMID_ORACLE_8" \
        "oracle-8-template" \
        "$URL_ORACLE_8" \
        "l26" \
        "Oracle Linux 8.10 (UEK7) - Cloud-Init Template | PVE ${PVE_FULL_VERSION:-N/A} | Criado em: $(date '+%Y-%m-%d')"
}

create_oracle_9_template() {
    create_linux_template \
        "$VMID_ORACLE_9" \
        "oracle-9-template" \
        "$URL_ORACLE_9" \
        "l26" \
        "Oracle Linux 9.8 (UEK7) - Cloud-Init Template | PVE ${PVE_FULL_VERSION:-N/A} | Criado em: $(date '+%Y-%m-%d')"
}

# =============================================================================
# FUNÇÃO: Criar todos os templates Linux
# =============================================================================
create_all_linux_templates() {
    local created=()
    local failed=()

    log_info "Iniciando criação de TODOS os templates Linux..."
    echo ""

    # Ubuntu 20.04
    if create_ubuntu_2004_template; then
        created+=("ubuntu-2004-template (VMID: ${VMID_UBUNTU_2004})")
    else
        failed+=("ubuntu-2004-template (VMID: ${VMID_UBUNTU_2004})")
    fi

    # Ubuntu 24.04
    if create_ubuntu_2404_template; then
        created+=("ubuntu-2404-template (VMID: ${VMID_UBUNTU_2404})")
    else
        failed+=("ubuntu-2404-template (VMID: ${VMID_UBUNTU_2404})")
    fi

    # Ubuntu 26.04
    if create_ubuntu_2604_template; then
        created+=("ubuntu-2604-template (VMID: ${VMID_UBUNTU_2604})")
    else
        failed+=("ubuntu-2604-template (VMID: ${VMID_UBUNTU_2604})")
    fi

    # Debian 12
    if create_debian_12_template; then
        created+=("debian-12-template (VMID: ${VMID_DEBIAN_12})")
    else
        failed+=("debian-12-template (VMID: ${VMID_DEBIAN_12})")
    fi

    # Debian 13
    if create_debian_13_template; then
        created+=("debian-13-template (VMID: ${VMID_DEBIAN_13})")
    else
        failed+=("debian-13-template (VMID: ${VMID_DEBIAN_13})")
    fi

    # CentOS Stream 9
    if create_centos_stream9_template; then
        created+=("centos-stream9-template (VMID: ${VMID_CENTOS_STREAM_9})")
    else
        failed+=("centos-stream9-template (VMID: ${VMID_CENTOS_STREAM_9})")
    fi

    # Rocky Linux 8
    if create_rocky_8_template; then
        created+=("rocky-8-template (VMID: ${VMID_ROCKY_8})")
    else
        failed+=("rocky-8-template (VMID: ${VMID_ROCKY_8})")
    fi

    # Rocky Linux 9
    if create_rocky_9_template; then
        created+=("rocky-9-template (VMID: ${VMID_ROCKY_9})")
    else
        failed+=("rocky-9-template (VMID: ${VMID_ROCKY_9})")
    fi

    # Oracle Linux 8
    if create_oracle_8_template; then
        created+=("oracle-8-template (VMID: ${VMID_ORACLE_8})")
    else
        failed+=("oracle-8-template (VMID: ${VMID_ORACLE_8})")
    fi

    # Oracle Linux 9
    if create_oracle_9_template; then
        created+=("oracle-9-template (VMID: ${VMID_ORACLE_9})")
    else
        failed+=("oracle-9-template (VMID: ${VMID_ORACLE_9})")
    fi

    # Resumo
    echo ""
    log_info "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
    log_info "RESUMO - Templates Linux"
    log_info "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
    log_info "Criados com sucesso: ${#created[@]}"
    for item in "${created[@]}"; do
        log_info "  ✓ ${item}"
    done

    if [[ ${#failed[@]} -gt 0 ]]; then
        log_warn "Falhas: ${#failed[@]}"
        for item in "${failed[@]}"; do
            log_warn "  ✗ ${item}"
        done
    fi

    echo ""

    # shellcheck disable=SC2034
    CREATED_LINUX_TEMPLATES=("${created[@]}")
    # shellcheck disable=SC2034
    FAILED_LINUX_TEMPLATES=("${failed[@]}")
}
