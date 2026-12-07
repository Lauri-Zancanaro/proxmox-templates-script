# Changelog

Todas as mudanças notáveis neste projeto serão documentadas neste arquivo. O formato é baseado em [Keep a Changelog](https://keepachangelog.com/pt-BR/1.1.0/) e este projeto adere ao [Semantic Versioning](https://semver.org/lang/pt-BR/).

## [Unreleased]

### Adicionado

- Entrada opcional TrueNAS pela mídia NoCloud gerada pelo Proxmox: `create-cloudinit` cria o clone parado para preenchimento da GUI e `prepare-cloudinit` lê o drive real, sem exigir `request.json` do operador. O caminho JSON anterior permanece disponível.
- Leitor estrito de ISO/YAML com correspondência de MAC, IPv4 estático, hostname/domínio/DNS, usuário `truenas_admin`, recusa de comandos não suportados e preservação das fases de identidade/middleware nativos. Não instala Cloud-Init/APT no guest.
- CLI `truenas-provision-cloudinit-admin.py` com entrada oculta e opção de senha inicial comum configurada uma vez em arquivo host0600. Confere a senha original contra o hash NoCloud quando presente, sem copiar senha/hash ao manifesto/ISO auxiliar ou usá-lo como senha literal. Não redefine administrador existente nem altera a senha histórica de9019.
- Testes locais de mídia ISO, parser adversarial, fluxo host e credenciais, integrados ao CI. A integração Cloud-Init ainda requer homologação em novo clone real; os testes históricos de rede/admin não a validam automaticamente.

- Suporte ao template Ubuntu 20.04 LTS (Focal Fossa), com VMID configurável `9013`, comando `ubuntu-2004` e inclusão nos fluxos Linux/all.
- Exemplos sem segredos de `cloudbase-init.conf` e `cloudbase-init-unattend.conf` para o ConfigDrive do Proxmox, validados no Windows Server 2019 da VM 9012 antes do Sysprep.
- Fluxo explícito do TrueNAS Community Edition 25.10: `truenas-2510` prepara a VM de instalação e `finalize-truenas` finaliza somente após as confirmações operacionais; o módulo permanece fora de `all`, `linux` e dos loops de criação.
- Receita operacional do TrueNAS Community Edition 25.10.8 para full clone, serial `MANUS-TN-ID`, ISO auxiliar, personalização offline antes do primeiro boot e auditoria por instância, sem transformar essa etapa em clonagem automática do módulo.
- Novo comando independente `provision-truenas`, com fases plan/prepare/offline/apply-network/verify-network: full clone, manifesto estrito, ISO auxiliar com hashes e bootstrap local nativo `midclt`. A primeira versão usa console assistido; não instala Cloud-Init/APT nem registra hook de boot. A origem aceita boot `scsi0` de 32 GiB + EFI ou esse layout com `scsi1` vazio de 32 GiB; cada clone com dados recebe `MANUS-TN-DATA-<VMID>` sem formatação.
- Guia `docs/TRUENAS-PROVISIONING.md` e testes unitários dos componentes host/guest, integrados ao CI. Testes locais não equivalem a homologação real de rede.
- Novo utilitário independente `scripts/truenas-template-data-disk.py`, com `--apply`/`--verify`, para a operação host específica da base `9014` no nó `pve-eqx-sp4-02` do cluster `DEFENSYS-DC`: acrescenta/verifica somente um `scsi1` vazio de 32 GiB no RBD `vm-data-simple` publicado por `cephfs-lvm`, sem pool, filesystem, mount, formatação, resize, boot ou clone.
- Cobertura do contrato de dados com 14 testes novos em `tests/test-truenas-template-data-disk.py` e 34 testes host-local em `tests/test-truenas-provision.py`; ambos são executados pelo workflow de comportamento do CI, junto aos guards offline.

- CLI administrativa separada `scripts/truenas-provision-admin.py` e guest `scripts/truenas-bootstrap-admin.py`: primeiro `truenas_admin` por instância pelo middleware nativo, senha somente via stdin e recibo `admin-state.json` separado do estado de rede, com testes host/guest e CI.

### Segurança

- A imagem Ubuntu 20.04 é validada contra o manifesto `SHA256SUMS` baixado novamente por HTTPS, inclusive quando está em cache, antes de qualquer `qm create`; não há validação GPG automática.
- A preparação TrueNAS mantém a VM desligada, `onboot=0`, `firewall=1`, `link_down=1` e sem `ipconfig`; o DHCP padrão do guest não alcança a rede enquanto o link permanece desconectado. Não injeta credenciais, não usa Cloud-Init/APT e não cria clones.
- A personalização offline TrueNAS exige JSON com `vmid`, `product_uuid` e `bootdisk_serial`, com `datadisk_serial` opcional, um ou dois discos de 32 GiB conforme o layout da origem, DMI/serial correspondentes, um único vdev no bootpool e os guards pristine/firstboot antes de alterar qualquer estado; o disco de dados permanece sem formatação.
- A sanitização permitida é limitada ao único `ssh_privatekey` legado que corresponde ao blob factory conhecido; não há limpeza ampla, descriptografia presumida de seed nem auditoria com valores privados. `zpool reguid` não é rollback reversível; recriar um clone pristine é o caminho preferível.
- O novo provisionador preserva a origem e a VM parcial em falha, mantém state/audits privados e exige gerência restrita para habilitar só a NIC do clone. Rollback nativo de interface/gateway não inclui DNS/hostname/domínio; a compensação global registra tentativas, confirmações e falhas sem prometer restauração total.
- Os guards do provisionamento e da identidade inicial exigem 32 GiB; resize externo durante qualquer fase protegida invalida guards/estado. O fluxo deve terminar primeiro, o `scsi1` só pode ser ampliado depois conforme contrato operacional ainda pendente e pool/dados só podem ser configurados depois disso.
- O utilitário de disco de dados não é genérico: recusa nó/cluster diferentes de `pve-eqx-sp4-02`/`DEFENSYS-DC` e, antes de alocar, exige storage RBD com pool `vm-data-simple`. A execução de 06/12 usou `cephfs-lvm` somente na base host `9014`; verify/no-op validam a configuração, não a ausência de objetos RBD.

- A etapa administrativa não altera root/SSH/rede/identidade nem reexecuta preparação offline. Recibos attempted/ambiguous bloqueiam novo cadastro; verify com ID aprovado recupera a validação sem reset. No-op reconsulta o guest sem senha. Marcadores de shell evitam falso positivo de eco; cleanup restaura somente ECHO e aguarda ACK fragmentado, sem reaplicar baud/flags completas ou reenviar segredo. Campos/booleans/IDs dos relatórios são validados e falha não substitui um ID previamente confiável.

### Validação real

- Em 04/12/2026, a rotina offline v3 concluiu nos full clones `9015`/`9016` com exit zero/export normal. Primeiro boot e reboot dos dois clones produziram quatro auditorias reais, com 65 critérios de identidade/boot aprovados, chaves/certificados/seeds exclusivos e persistência após reboot.
- A base pré-instalada `9014` foi convertida em template no PVE 8.4.17, sem primeiro boot do SO e sem autenticação predefinida. Na etapa de04/12, clones de teste foram preservados desligados/isolados e a mídia auxiliar antiga desanexada; os dois haviam sido criados antes da conversão.
- Em05/12, o histórico do full clone `9017`, já criado a partir do template convertido, validou bootstrap nativo `success_apply`, segunda aplicação `no_op` sem mudanças e `verify_ok` após reboot, com identidade e rede persistentes. A origem permaneceu inalterada. O teste exigiu recuperações assistidas documentadas; naquele registro, o caminho completo corrigido desde um novo clone ainda não havia sido reexecutado, portanto não homologava execução one-click integral nem autenticação WebUI/NAS de produção.
- O teste integral seguinte em `9018`/commit `0b24cca` foi recusado com segurança antes de boot/offline: o PVE8.4.17/qemu-server8.4.5 sobrescreveu o boot explícito ao anexar CDs. O alvo parcial foi preservado parado/isolado; a correção exigia novo clone para homologação integral. Esse requisito histórico foi atendido pela repetição `9019`, sem reclassificar `9018` como sucesso ou recuperação.
- No código congelado em `ef606e948505406450e2f2dc6b754f1713799970` (`CI47499830238` concluído com sucesso), a repetição integral no full clone pristine `9019`, originado do template `9014`, concluiu `prepare` sem recuperação e executou a preparação offline uma única vez: `offline_success`/`identity_prepared`, RC0, com shutdown da ISO, desanexação de `ide2` e boot final `scsi0` automatizados. O primeiro boot isolado, `success_apply`/`changed=true`, segunda aplicação `no_op`/`changed=false`, reboot gracioso via `systemd-run` e `verify_ok` read-only/`changed=false` foram comprovados; os 18/18 checks de identidade, boot ID, persistência de hostname/kernel/rede/TCP e manutenção passaram. `9014` permaneceu template/stopped/pristine com configuração igual, e os estados históricos de `9017`/`9018` não foram alterados.
- O fluxo de `9019` continua assistido por console (`2) Shell` ou diálogo `2 Shell` na ISO e `7) Open Linux Shell` no sistema instalado), não fully unattended nem one-click. O observador auxiliar expirou aos 150 s por procurar a forma com parêntese; Ctrl-L apenas redesenhou a tela, sem restart ou recuperação. Após os 18 checks, outro auxiliar terminou RC1 por comparar `CommandRunner.strip()` com snapshot bruto com newline; diagnóstico read-only na mesma forma provou igualdade bruta exata, o log foi preservado e o fechamento foi RC0, sem editar state nem reexecutar verify/offline/reboot. Avisos auxiliares de console/Samba/IPA e rebuild de initramfs permanecem transparentes, não mascarados.
- O resultado de `9019` não homologa cadastro de administrador, WebUI autenticada, pools/dados/shares, resolução DNS end-to-end, upgrades, PVE9 ou NAS de produção; não introduz Cloud-Init, APT, alteração de host network, Ceph ou HA.
- Em06/12/2026, etapa administrativa separada no9019: cadastro nativo único `truenas_admin`/user_id70/uid950; senha exclusiva original, FULL_ADMIN e Dashboard validados antes/depois de um reboot gracioso nativo. A primeira pós-checagem falhou no parser dos privilégios (`$set` no wire, `set` Python no cliente), recuperada por verify, sem novo setup/reset. O primeiro no-op falhou antes do guest por handshake serial; shell root foi diagnosticada ainda viva e apenas essa sessão fixada foi liberada por SIGHUP, sem reboot/serviços/contas. Depois de redireção assistida com `setsid --wait --ctty bash -i` e cleanup seletivo de ECHO/ACK, no-op sem senha e verify seguinte passaram RC0/changedfalse. Nove grupos de persistência/preservação passaram, console retornou ao menu, rootpassword e SSH continuaram desabilitados.32guestadmin/15hostadmin+regressões passaram. A frase acima sobre não homologar administrador descreve a etapa de05/12, superada apenas neste escopo administrativo; NAS/dados/shares/TLS confiável/2FA/upgrades e execução unattended continuam não homologados.
- A operação host de 06/12 acrescentou o volume `base-9014-disk-2` como `scsi1` vazio de 32 GiB à base `9014`, com serial `MANUS-TN-DATA-9014`, preservando boot `scsi0` + EFI e o estado `stopped`/`pristine`/`template`. Não houve pool/filesystem/mount/resize/boot/clone novo; isso não é homologação E2E de duas unidades nem define o tamanho final.
- Os resultados históricos de rede/admin em `9017`/`9019` usaram a fonte boot + EFI de um disco, antes dessa operação de 06/12; não devem ser reclassificados como validação do fluxo com dois discos.

### Alterado

- A documentação TrueNAS deixou de dizer que não existe personalização: distingue a preparação/finalização do módulo dos utilitários offline executados pelo operador e proíbe o caminho Clone GUI → boot direto.
- O finalizador exige o conjunto de tags `truenas;community-edition;25.10;install;pve8`, independentemente da ordem, e aceita o nome operacional mediante override explícito.

### Corrigido

- O fluxo Windows deixou de assumir `local:iso`: o storage das ISOs agora é configurado por `WINDOWS_ISO_STORAGE`, usado para anexar e remover o ISO `autounattend` corretamente.
- O boot disk TrueNAS conserva `TRUENAS_BOOT_DISK_SIZE=32G` na configuração, mas converte o valor validado para GiB numéricos (`storage:32`) antes de `qm create`; a finalização também aceita a forma realista `virtio=MAC,bridge=...` e exige a identidade `TRUENAS_VM_NAME` exata.
- A preparação TrueNAS usa boot exclusivo no instalador ISO, sem fallback automático para o SO. Mount namespace privado, chroot completo e Python instalado corrigiram a reconstrução real de initramfs/GRUB; cleanup falho invalida a preparação.
- O auditor aceita literais Python `True`/`False`/`None` retornados por `midclt`, além de JSON. O comparador das quatro auditorias e seus testes positivos/negativos foram integrados ao repositório e ao CI.
- O provisionador trata bridge herdada no primeiro snapshot do clone, coleta a linha completa do retorno serial, usa shutdown ACPI gracioso e respeita o sufixo de VMID acrescentado pela receita offline à auditoria. O bootstrap aceita a versão escalar sem aspas do `midclt` real e inclui a causa da falha no JSON de auditoria.
- A anexação de CDs agora mantém o clone parado, valida estritamente somente os dois CDs e o append transitório de boot esperado, e fixa `order=ide2` em comando separado. A ordem dos parâmetros processados pelo PVE pode sobrescrever `--boot` enviado junto com novos CDs; mocks devem reproduzir essa semântica, não presumir a ordem da CLI. Falhas/interrupções permanecem sem recuperação automática nem partida do alvo parcial.
- O caminho de host das ISOs é resolvido por `pvesm path`, mantendo `DOWNLOAD_DIR` alinhado ao storage configurado.
- A ordem das mídias Windows foi corrigida para manter a ISO VirtIO em `ide1`/`E:` e o `autounattend` em `ide2`; o Windows PE agora carrega somente `vioscsi`, evitando a falha `Windows Setup could not install one or more boot-critical drivers`.
- O `DiskConfiguration` UEFI deixou de tentar modificar a partição MSR; a partição Windows agora usa ordem 2, letra `C:` e o layout recomendado pela Microsoft, evitando o cancelamento da instalação na etapa de particionamento.
- O driver boot-critical `vioscsi` agora é incorporado ao ISO de configuração em `$WinPEDriver$`, que o Windows Setup descobre em qualquer unidade; o instalador VirtIO do primeiro logon também é localizado dinamicamente, eliminando a dependência de letras `E:`/`F:`.
- O comando de primeiro logon usa os argumentos suportados pelo bundle VirtIO (`/install /quiet /norestart`) e verifica o código de saída; os argumentos anteriores do InstallShield não instalaram o Guest Agent no teste real do Windows Server 2019.

## [1.6.0] - 2026-09-29

### Adicionado

- Suporte ao Windows Server 2019 Evaluation com o comando `./proxmox-templates.sh win-2019`.
- VMID padrão `9012` e nome `win-server-2019-template`.
- Geração de `autounattend.xml` usando os drivers VirtIO `2k19` para SCSI, rede, balloon e storage.
- Cobertura automatizada para o mapeamento `Windows Server 2019 -> ostype=win10 -> VirtIO 2k19`.

### Alterado

- O fluxo `windows` e o preflight global agora incluem Windows Server 2019, 2022 e 2025.
- A documentação Windows e o guia de testes foram atualizados para as três versões suportadas.

### Referências técnicas

- Proxmox Wiki: `Windows 2019 guest best practices`.
- Proxmox Forum: implementação comunitária de templates 2019/2022/2025 com Cloudbase-Init.

## [1.5.0] - 2026-09-28

### Adicionado

- Arquivo `config.local.env.example` para manter configurações e credenciais específicas do cluster fora do Git.
- Comando `preflight` somente leitura para validar PVE, storages, conteúdo `snippets`, bridge e VMIDs.
- Validação de storage ativo e resolução do caminho de snippets por volume ID completo (`<storage>:snippets/<arquivo>`).
- Testes automatizados para inventário cluster-wide, storage de snippets, importação RBD e segurança do fluxo Windows.

### Alterado

- A importação de disco agora anexa o volume real registrado como `unused0`, sem assumir o nome interno do volume RBD.
- O script carrega opcionalmente `config.local.env` após `config.env`.
- Configurações específicas do cluster e credenciais passam a residir em `config.local.env`, evitando conflitos de `git pull` no arquivo versionado.

### Segurança

- O script não remove VMs ou templates existentes; qualquer VMID ocupado no inventário global do cluster bloqueia a execução antes da criação.
- O inventário global precisa ser um JSON válido; falhas ou respostas inválidas bloqueiam a execução.
- `config.local.env` foi adicionado ao `.gitignore` para evitar vazamento de credenciais e conflitos em `git pull`.
- O ISO `autounattend` e os arquivos temporários com a senha Windows em texto claro são removidos ao finalizar o template.
- Durante a instalação Windows, o ISO `autounattend` continua sensível e deve usar credencial temporária exclusiva até a finalização.
- `finalize-windows` valida VMID, nome, conjunto exato de tags, volume ISO esperado e estado antes de modificar uma VM.
- XML e ISO do `autounattend` são criados com permissões restritivas, e valores de credenciais recebem escape XML.

### Corrigido

- Corrigida a lógica de instalação do pacote `genisoimage` quando a dependência Windows não está presente.

## [1.4.0] - 2026-08-12

### Adicionado

**Suporte a Oracle Linux 8.10 e 9.8:** Adicionados dois novos templates para Oracle Linux, utilizando as cloud images oficiais KVM da Oracle (yum.oracle.com). Os templates utilizam VMIDs 9010 (OL8) e 9011 (OL9), kernel UEK7 e seguem o mesmo padrão de configuração dos demais templates Linux.

- **Oracle Linux 8.10** (VMID 9010): `OL8U10_x86_64-kvm-b287.qcow2`
- **Oracle Linux 9.8** (VMID 9011): `OL9U8_x86_64-kvm-b293.qcow2`
- Novos comandos: `./proxmox-templates.sh oracle-8` e `./proxmox-templates.sh oracle-9`

## [1.3.3] - 2026-04-29

### Corrigido

**Correção do erro 'volume local:snippets/qemu-guest-agent.yaml does not exist' ao clonar templates:** O snippet Cloud-Init para instalação do qemu-guest-agent era armazenado no storage `local`, que é específico de cada nó. Em clusters multi-nó, ao clonar o template em outro nó, o snippet não era encontrado. Agora o snippet é armazenado no storage compartilhado configurado em `SNIPPETS_STORAGE`, garantindo disponibilidade em todos os nós do cluster.

### Adicionado

**Nova variável `SNIPPETS_STORAGE` no config.env:** Permite configurar qual storage compartilhado será usado para armazenar os snippets Cloud-Init. O storage deve ter o content type `snippets` habilitado; ao alterá-lo, preserve os demais tipos de conteúdo já configurados.

## [1.3.2] - 2026-04-28

### Corrigido

**Correção do erro 'shrinking disks is not supported' no PVE 9.x:** O script tentava redimensionar o disco para o tamanho configurado em `LINUX_DISK_RESIZE` sem verificar se o disco atual já era maior. No PVE 9.x, o `qm disk resize` retorna erro fatal ao tentar diminuir um disco. Agora o script obtém o tamanho atual do disco via `qm config`, compara com o tamanho desejado e só executa o resize se o disco atual for menor.

### Alterado

**Tamanho padrão de disco aumentado de 8G para 32G:** O valor padrão de `LINUX_DISK_RESIZE` no `config.env` foi aumentado de 8G para 32G, pois várias cloud images (CentOS, Rocky) já possuem discos virtuais maiores que 8G.

## [1.3.1] - 2026-04-28

### Corrigido

**Correção crítica na função download_image (wget poluindo stdout):** O comando wget usava `2>&1` que redirecionava a barra de progresso (stderr) para stdout. Quando a função era chamada via `image_path=$(download_image ...)`, toda a barra de progresso era capturada junto com o caminho do arquivo, causando `Argument list too long` no `basename` e falha na validação do arquivo com `-f`. Removido o `2>&1` para manter stdout limpo.

**Correção na função import_disk_image (output do qm importdisk):** O output do `qm importdisk` agora é capturado em variável e redirecionado para stderr, evitando poluição do stdout. Em caso de falha, o output completo do comando é exibido no log de erro para facilitar o diagnóstico.

## [1.3.0] - 2026-04-28

### Adicionado

**Suporte ao Ubuntu 26.04 LTS (Resolute Raccoon):** Adicionado novo template para a versão mais recente do Ubuntu Server LTS, lançada pela Canonical em abril de 2026. A cloud image é obtida de `https://cloud-images.ubuntu.com/resolute/current/resolute-server-cloudimg-amd64.img`. O template utiliza VMID 9009 e segue o mesmo padrão de configuração dos demais templates Linux (Cloud-Init, qemu-guest-agent via cicustom, VirtIO SCSI).

## [1.2.0] - 2026-04-28

### Adicionado

**Instalação automática do qemu-guest-agent nos templates Linux:** O script agora cria um snippet Cloud-Init (`/var/lib/vz/snippets/qemu-guest-agent.yaml`) e o aplica via `--cicustom vendor=local:snippets/qemu-guest-agent.yaml`. Isso garante que o pacote `qemu-guest-agent` seja instalado e habilitado automaticamente no primeiro boot de qualquer VM clonada a partir dos templates Linux. Anteriormente, o script apenas habilitava a opção `--agent enabled=1` na configuração da VM (lado Proxmox), mas o pacote não era instalado dentro do sistema operacional, resultando no agente inativo.

## [1.1.4] - 2026-04-27

### Corrigido

**Display configurado como QXL (SPICE) ao invés de VNC:** O script usava `--vga qxl` que requer SPICE client para acesso ao console. Alterado para `--vga std` que é compatível com o **noVNC** integrado na Web UI do Proxmox, eliminando a necessidade de software adicional para acessar o console das VMs Windows.

## [1.1.3] - 2026-04-27

### Corrigido

**Interface serial ausente nos templates Windows:** A criação de VMs Windows não incluía as portas seriais (`--serial0 socket` e `--serial1 socket`). Elas foram adicionadas para logging e diagnóstico do Cloudbase-Init em COM1/COM2. O recebimento de metadados continua sendo feito pelo drive Cloud-Init/ConfigDrive.

## [1.1.2] - 2026-04-23

### Corrigido

**Logs poluindo stdout e quebrando captura de retorno de funções:** A função `log()` enviava mensagens para stdout, o que causava a contaminação da variável `image_path` quando `download_image()` era chamada via command substitution `$(...)`. O resultado era que o caminho do arquivo ficava precedido por linhas de log, fazendo com que o teste `-f` (arquivo existe) falhasse com `Arquivo de imagem não encontrado`. A correção redireciona toda a saída de log para **stderr** (`>&2`), mantendo o stdout limpo para retornos de funções.

## [1.1.1] - 2026-04-23

### Corrigido

**Importação de disco em storage RBD/Ceph:** Corrigido o erro `scsi0: invalid format - missing key in comma-separated list property` que impedia a criação de todos os templates Linux. A função `import_disk_image()` foi reescrita para usar o comando `qm importdisk` (universal e compatível com todos os tipos de storage: RBD, LVM, ZFS, NFS, etc.) seguido de `qm set` para anexar o disco, substituindo a sintaxe `import-from` do `qm set` que falhava em storages RBD/Ceph no PVE 9.x.

### Adicionado

**Validação de imagem pré-importação:** Antes de importar o disco, o script agora verifica se o arquivo de imagem existe e se o tamanho é superior a 1MB, detectando downloads corrompidos ou incompletos antes de tentar a importação.

## [1.1.0] - 2026-04-23

### Adicionado

**Compatibilidade com Proxmox VE 8.x e 9.x:** Detecção automática da versão do Proxmox VE e QEMU em tempo de execução. O script identifica a versão do PVE (major/minor) e do QEMU, ajustando automaticamente os comandos e parâmetros utilizados. A função `pve_version_ge()` permite comparação de versões em qualquer ponto do código.

**Importação de disco inteligente:** Nova função `import_disk_image()` que utiliza o método `import-from` do `qm set` (disponível a partir do PVE 8.1) ou o método legado `qm importdisk` (para PVE 8.0), garantindo compatibilidade total com todas as versões suportadas.

**Validação de storages descontinuados:** O script agora verifica se o storage configurado é do tipo GlusterFS (removido no PVE 9) e emite um erro informativo antes de tentar criar templates.

**Comando `version`:** Novo comando que exibe a versão do PVE e QEMU detectados, além do método de importação de disco que será utilizado.

**Tags dinâmicas:** Os templates criados agora incluem uma tag com a versão do PVE (ex: `pve8`, `pve9`) para facilitar a identificação.

### Corrigido

**ShellCheck CI/CD:** Todos os warnings do ShellCheck (SC2034, SC2231) foram corrigidos. O workflow do GitHub Actions agora passa com sucesso em todos os scripts. As variáveis globais compartilhadas entre módulos receberam a diretiva `shellcheck disable=SC2034`, e a geração do `autounattend.xml` foi reescrita sem uso de `sed` intermediário.

### Alterado

O banner, o resumo de configuração e a documentação foram atualizados para refletir a compatibilidade com Proxmox VE 8.x e 9.x. A URL do repositório foi corrigida para `Lauri-Zancanaro/proxmox-templates-script`.

## [1.0.0] - 2026-04-23

### Adicionado

Lançamento inicial do projeto com as seguintes funcionalidades:

**Templates Linux (Cloud-Init):** Suporte completo para criação automatizada de templates para Ubuntu 24.04 LTS (Noble Numbat), Debian 12 (Bookworm), Debian 13 (Trixie), CentOS Stream 9, Rocky Linux 8 e Rocky Linux 9. Cada template é criado com download automático da cloud image oficial, importação do disco, configuração de hardware otimizado (VirtIO SCSI, QEMU Guest Agent, serial console) e injeção de credenciais via Cloud-Init.

**Templates Windows Server (Cloudbase-Init):** Suporte semi-automatizado para criação de templates Windows Server 2022 e Windows Server 2025. O script gera automaticamente o arquivo `autounattend.xml` para instalação desatendida, configura hardware otimizado para Windows (q35, OVMF/UEFI, TPM 2.0, Secure Boot) e fornece instruções detalhadas para os passos manuais restantes (Cloudbase-Init e Sysprep).

**Configuração Centralizada:** Arquivo `config.env` com todas as variáveis configuráveis, incluindo storage pool, bridge de rede, credenciais Cloud-Init, mapeamento de VMIDs e URLs das cloud images.

**Tratamento de Erros:** Validação de dependências, verificação de existência do storage pool, checagem de VMIDs em uso, retry automático para downloads e logging com timestamps e níveis de severidade.

**CI/CD:** Workflow do GitHub Actions com ShellCheck para análise estática de todos os scripts bash a cada push ou pull request.
