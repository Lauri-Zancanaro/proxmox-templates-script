# Proxmox VE Template Scripts

Um conjunto de scripts profissionais e modulares para a criação de templates de Máquinas Virtuais (VMs) no Proxmox VE. Este projeto suporta múltiplas distribuições Linux (utilizando Cloud-Init), Windows Server (utilizando Cloudbase-Init) e um fluxo manual separado para TrueNAS Community Edition. O fluxo TrueNAS não deve ser confundido com instalação automática, clonagem automática ou configuração automática da WebUI.

## Compatibilidade

Este script foi atualizado e testado para garantir compatibilidade total com as versões mais recentes do Proxmox VE:
*   **Proxmox VE 8.x** (QEMU 9.x)
*   **Proxmox VE 9.x** (QEMU 10.x) [3]

O script detecta automaticamente a versão do Proxmox e do QEMU instalados, ajustando comandos e parâmetros (como o método de importação de discos e validação de storages descontinuados como GlusterFS) para garantir a execução correta em cada ambiente.

## Funcionalidades

O script orquestra o download, configuração de hardware, injeção de credenciais e conversão em template para os seguintes Sistemas Operacionais:

| Sistema Operacional | VMID Padrão | Método de Automação | Formato da Imagem |
|---------------------|-------------|---------------------|-------------------|
| Ubuntu 20.04 LTS    | 9013        | Cloud-Init          | .img (qcow2)      |
| Ubuntu 24.04 LTS    | 9001        | Cloud-Init          | .img (qcow2)      |
| Ubuntu 26.04 LTS    | 9009        | Cloud-Init          | .img (qcow2)      |
| Debian 12           | 9002        | Cloud-Init          | .qcow2            |
| Debian 13           | 9003        | Cloud-Init          | .qcow2            |
| CentOS Stream 9     | 9004        | Cloud-Init          | .qcow2            |
| Rocky Linux 8       | 9005        | Cloud-Init          | .qcow2            |
| Rocky Linux 9       | 9006        | Cloud-Init          | .qcow2            |
| Oracle Linux 8.10   | 9010        | Cloud-Init          | .qcow2            |
| Oracle Linux 9.8    | 9011        | Cloud-Init          | .qcow2            |
| Windows Server 2019 | 9012        | Cloudbase-Init      | Instalação ISO    |
| Windows Server 2022 | 9007        | Cloudbase-Init      | Instalação ISO    |
| Windows Server 2025 | 9008        | Cloudbase-Init      | Instalação ISO    |
| TrueNAS CE 25.10   | 9014        | ISO/manual + gate   | Instalação ISO    |

## Arquitetura do Projeto

A solução foi projetada de forma modular para facilitar a manutenção e escalabilidade:

*   **`proxmox-templates.sh`**: O script principal (entrypoint) que orquestra a execução.
*   **`config.env`**: Configuração padrão versionada, sem credenciais reais.
*   **`config.local.env`**: Overrides do ambiente e credenciais locais; é ignorado pelo Git.
*   **`scripts/utils.sh`**: Funções utilitárias de log, detecção de versão PVE, validação e tratamento de erros.
*   **`scripts/linux-templates.sh`**: Lógica de criação para templates Linux.
*   **`scripts/windows-templates.sh`**: Lógica de criação para templates Windows Server.
*   **`scripts/truenas-templates.sh`**: Preparação e finalização explícitas de uma base TrueNAS, sem Cloud-Init/APT, sem credenciais automáticas e sem criação automática de clones.
*   **`scripts/truenas-personalize-offline.sh`** e **`scripts/truenas-audit-identity.py`**: personalização offline e auditoria por instância, executadas pelo operador a partir de uma ISO auxiliar conforme a receita dedicada.
*   **`scripts/truenas-template-data-disk.py`**: utilitário separado e estreitamente guardado para acrescentar/verificar o disco de dados vazio da base `9014`; não cria pool, filesystem, mount, resize, boot ou clone.

## Pré-requisitos

1.  Um nó ou cluster rodando **Proxmox VE 8.x ou 9.x**.
2.  Acesso root ao shell do Proxmox.
3.  Conexão com a internet para o download das cloud images e pacotes.
4.  Espaço em disco suficiente no storage pool configurado.

## Como Usar

### 1. Clonar e Configurar

Clone o repositório diretamente no seu servidor Proxmox:

```bash
git clone https://github.com/Lauri-Zancanaro/proxmox-templates-script.git
cd proxmox-templates-script
```

Crie o arquivo de configuração local e edite-o para adequar ao seu ambiente:

```bash
cp config.local.env.example config.local.env
chmod 600 config.local.env
nano config.local.env
```

> Não grave senhas reais em `config.env`. O arquivo `config.local.env` é ignorado pelo Git e evita conflitos durante `git pull`.

**Principais variáveis a revisar:**
*   `STORAGE_POOL`: O nome do storage onde os discos serão alocados (ex: `local-lvm`, `cephfs-lvm`, `local-zfs`).
*   `BRIDGE_NET`: A interface de rede do Proxmox (ex: `vmbr0`).
*   `WINDOWS_ISO_STORAGE`: O storage que publica as ISOs como `<storage>:iso/<arquivo>` (ex: `local`). Deve corresponder ao diretório `DOWNLOAD_DIR`.
*   `CI_USER` e `CI_PASSWORD`: Credenciais padrão que serão injetadas via Cloud-Init.
*   `SNIPPETS_STORAGE`: Storage compartilhado que suporta o conteúdo `snippets`.

### 2. Verificar Ambiente

Antes de iniciar, você pode verificar se o script detecta corretamente a versão do seu Proxmox:

```bash
./proxmox-templates.sh version
./proxmox-templates.sh preflight
```

O comando `preflight` valida versão, storages, conteúdo `snippets`, bridge e VMIDs sem criar ou remover VMs.

### 3. Executar a Criação de Templates Linux

Para criar todos os templates Linux suportados de uma só vez, somente após o `preflight` concluir sem conflitos:

```bash
./proxmox-templates.sh linux
```

Para criar um template específico (exemplo: apenas Ubuntu 24.04):

```bash
./proxmox-templates.sh ubuntu-2404
```

Para Ubuntu 20.04/Focal, com verificação SHA-256 antes da criação:

```bash
./proxmox-templates.sh ubuntu-2004
```

### 4. Executar a Criação de Templates Windows Server

A criação de templates Windows é um processo **semi-automatizado**, pois a Microsoft não fornece imagens Cloud prontas. O script automatiza grande parte do processo gerando um arquivo `autounattend.xml` [4].

> Para um guia completo e detalhado com todas as etapas, configuração do Cloudbase-Init, Sysprep e troubleshooting, consulte a documentação dedicada: **[docs/WINDOWS-TEMPLATES.md](docs/WINDOWS-TEMPLATES.md)**.

**Resumo dos passos:**
1.  Baixe manualmente a ISO de avaliação do Windows Server desejado (2019, 2022 ou 2025) do Microsoft Evaluation Center.
2.  Coloque a ISO no diretório definido por `DOWNLOAD_DIR` (padrão: `/var/lib/vz/template/iso/`). O nome do arquivo deve conter o ano (`2019`, `2022` ou `2025`). Configure `WINDOWS_ISO_STORAGE` para o storage que publica esse diretório no Proxmox.
3.  Execute o script:
    ```bash
    ./proxmox-templates.sh win-2019
    ./proxmox-templates.sh win-2022
    ```
4.  O script criará a VM e anexará a ISO do Windows, a ISO de drivers VirtIO e a ISO do `autounattend.xml` gerada automaticamente.
5.  Inicie a VM no Proxmox e abra o console. A instalação do Windows ocorrerá de forma autônoma.
6.  Após o Windows iniciar e o script de pós-instalação (que instala os drivers VirtIO) concluir, instale manualmente o [Cloudbase-Init](https://cloudbase.it/cloudbase-init/) e execute o Sysprep (`/generalize /oobe /shutdown`).
7.  Quando a VM desligar, finalize a conversão para template:
    ```bash
    ./proxmox-templates.sh finalize-windows 9012  # Windows Server 2019
    ```

### 5. Preparar uma base TrueNAS Community Edition 25.10.8

O TrueNAS tem requisitos maiores de CPU e RAM que os templates Ubuntu deste
projeto: o default é **4 vCPUs e 16 GiB**, contra 2 vCPUs e 2 GiB no Ubuntu.
Ele não usa Cloud-Init nem APT neste fluxo. A preparação é deliberadamente
separada de `all`, `linux` e dos loops de criação.

```bash
# Baixa/verifica a ISO 25.10.8 e cria somente a VM desligada de instalação.
./proxmox-templates.sh truenas-2510
```

Use o console Proxmox para instalar manualmente no boot disk de 32 GiB, com EFI separada.
A base começa com `onboot=0`, `firewall=1`, `link_down=1` e sem
`ipconfig`; o DHCP padrão do guest não alcança a rede com o link desconectado.
Ela deve permanecer sem primeiro boot do sistema instalado,
sem autenticação/usuário administrativo (`auth=None`) e sem configuração
inicial da WebUI. Desligue a ISO antes de qualquer boot normal da base.

O módulo `truenas-2510` instala somente a base com boot + EFI. Depois da
finalização, a operação host separada de 06/12/2026 acrescentou à base
`9014` o `scsi1` vazio de 32 GiB no storage `cephfs-lvm` (RBD, pool
`vm-data-simple`), serial `MANUS-TN-DATA-9014` e volume
`base-9014-disk-2`. `scsi0`/EFI continuam com o boot de 32 GiB e a VM
permanece `stopped`, `pristine` e `template`. Essa operação não criou pool,
filesystem ou mount, não formatou o disco, não redimensionou nada e não criou
clone; veja o utilitário restrito e a sequência obrigatória no guia de
[provisionamento](docs/TRUENAS-PROVISIONING.md).

Para cada instância, faça um **full clone** e siga a receita de
[docs/TRUENAS-PROVISIONING.md](docs/TRUENAS-PROVISIONING.md):
serial único `MANUS-TN-ID` no `scsi0` sem trocar as opções do volume, e, quando
a origem tiver `scsi1`, serial de dados `MANUS-TN-DATA-<VMID>` sem formatá-lo;
SMBIOS/MAC novos verificados, ISO oficial em `ide2`, ISO auxiliar criada na
etapa de preparação no nó PVE em `ide3`, parâmetros por JSON ou pela
[entrada NoCloud](docs/TRUENAS-CLOUDINIT.md) e personalização offline antes do
primeiro boot. Não use **Clone GUI → boot direto**. O módulo `truenas-2510`
não cria o clone e não instala o sistema automaticamente. O novo provisionador
abaixo coordena a clonagem e o bootstrap de uma base já pré-instalada. Ele
aceita a origem em um destes layouts: boot `scsi0` de 32 GiB + EFI, ou esse
mesmo layout mais `scsi1` vazio de 32 GiB.

Em 04/12/2026, a base pré-instalada `9014` foi finalizada em template no
Proxmox VE 8.4.17. Os full clones `9015`/`9016` receberam preparação offline
v3 e passaram por primeiro boot e reboot: quatro auditorias e 65 critérios
de identidade/boot aprovados. As chaves e identidades ficaram exclusivas por
clone e persistiram após reboot. Os clones foram preservados desligados e
isolados. Avisos auxiliares de console/Samba/IPA e limites de validação estão
registrados no guia; isso não homologa NAS de produção, upgrades ou PVE 9.

Em 06/12/2026, somente a operação host da base `9014` foi atualizada com o
`scsi1` vazio descrito acima. Isso não é um teste E2E de duas unidades: os
testes reais históricos de rede/admin (`9017` e `9019`) usaram a fonte boot +
EFI de um disco. O tamanho final do disco de dados ainda não foi definido nem
há resize homologado.

Para novas bases, somente depois dos testes reais e da revisão operacional,
execute a finalização:

```bash
TRUENAS_FINALIZE_APPROVED=true \
  ./proxmox-templates.sh finalize-truenas 9014 \
  --confirm-installed --confirm-identity-clean
```

As flags são afirmações operacionais do operador, não uma solicitação de nova
aprovação no Manus e não substituem a auditoria. O finalizador remove a ISO
esperada, ajusta o boot e converte somente a VM autorizada em template; não
inicia VMs, injeta credenciais, configura WebUI ou cria clones.

Para conferir a operação host já registrada na base `9014` (somente no nó
autorizado), use o utilitário separado:

```bash
python3 scripts/truenas-template-data-disk.py \
  --vmid 9014 --storage cephfs-lvm --verify
```

Esse utilitário é específico de `DEFENSYS-DC`/`pve-eqx-sp4-02` e do storage
RBD `vm-data-simple`; não o reutilize em outros clusters.

### 6. Provisionar um clone TrueNAS com rede e hostname

Use `./proxmox-templates.sh provision-truenas` para o fluxo explícito
**full clone + identidade offline + script nativo `midclt`**. As fases são
`plan`, `prepare`, `offline`, `apply-network` e `verify-network`; alterações
exigem `--apply`. A primeira versão exige abertura do shell Linux no console
por fase, não é Cloud-Init nem um hook de boot. A base permanece intacta.

O [guia de provisionamento](docs/TRUENAS-PROVISIONING.md) contém o pedido JSON,
comandos completos, pré-checagens, guards, gerência restrita, rollback de
interface com compensação explícita de DNS/hostname/domínio e verificação
após reboot. Testes locais não substituem homologação real de rede.

Como alternativa ao JSON manual, o [guia de entrada Cloud-Init](docs/TRUENAS-CLOUDINIT.md)
usa `create-cloudinit` para criar o clone parado com o drive do PVE e
`prepare-cloudinit` para ler a mídia NoCloud real após preencher a aba da GUI.
O fluxo mantém identidade offline antes do primeiro boot e aplicação pelo
middleware TrueNAS: não instala Cloud-Init no appliance. Uma CLI administrativa
separada aceita entrada oculta ou senha inicial comum em arquivo privado 0600,
sem senha fixa no código/template e sem usar o hash do PVE como senha literal.
Essa integração é nova e tem testes locais/CI; ainda requer homologação em
novo clone real, sem alterar os resultados históricos abaixo.

Em05/12/2026, o novo full clone9017 validou `success_apply`, `no_op` e
`verify_ok` após reboot, com identidade/rede persistentes e origem intacta.
Houve recuperações assistidas documentadas; naquele registro o fluxo corrigido
ainda não tinha sido repetido integralmente. A repetição posterior9019 concluiu
as fases sem recuperação, mas continuou assistida por console e não one-click.

O provisionamento deve ser concluído inteiro com os guards de 32 GiB intactos.
Só depois do full clone/provisionamento completo se pode ampliar `scsi1`,
conforme contrato operacional ainda pendente; somente depois desse resize
externo se configura pool/dados. Resize durante `prepare`, `offline`,
`apply-network`, `verify-network` ou outra fase protegida invalida guards e
estado. Não trate isso como autorização para qualquer tamanho.

## Utilizando os Templates Criados

Após a criação, você pode clonar rapidamente novas VMs a partir dos templates.
As instruções genéricas abaixo são somente para os templates Linux/Windows.
Para TrueNAS, siga a receita operacional dedicada; o clone precisa de serial
de boot e, quando houver `scsi1`, serial de dados, identidade e personalização
offline antes do primeiro boot. Não use
**Clone GUI → boot direto** para TrueNAS.

**Via Interface Web (GUI):**
1. Clique com o botão direito no template desejado e selecione "Clone".
2. Escolha "Linked Clone" (rápido, economiza espaço) ou "Full Clone".
3. Vá na aba "Cloud-Init" da nova VM, ajuste IP, chaves SSH e clique em "Regenerate Image".
4. Inicie a VM.

**Via Linha de Comando (CLI):**
```bash
# Clonar a VM (ex: clonando o template 9001 para a nova VM 100)
qm clone 9001 100 --name meu-novo-servidor

# Configurar IP e Gateway via Cloud-Init
qm set 100 --ipconfig0 ip=10.0.0.50/24,gw=10.0.0.1

# Configurar chave SSH (recomendado para produção)
qm set 100 --sshkeys ~/.ssh/id_rsa.pub

# Iniciar a VM
qm start 100
```

## Boas Práticas Implementadas

Este script incorpora diversas boas práticas consolidadas:
*   **Hardware Otimizado:** Utiliza `virtio-scsi-pci` (ou `virtio-scsi-single`) para máxima performance de I/O [1].
*   **QEMU Guest Agent:** Habilitado por padrão nos templates Linux/Windows que o utilizam; o fluxo TrueNAS não instala nem habilita o agente.
*   **Thin Provisioning:** Ativação do parâmetro `discard=on` no disco e `fstrim_cloned_disks=1` no Guest Agent para recuperar espaço em disco.
*   **Windows Server 2019:** Usa `ostype=win10` e os drivers VirtIO `2k19`, conforme as boas práticas oficiais do Proxmox [4].
*   **Segurança Windows:** Configuração automática de TPM 2.0, UEFI (OVMF) e Secure Boot para templates Windows Server.
*   **Compatibilidade Multi-versão:** Importação universal com `qm importdisk` em PVE 8.x/9.x, usando o volume real retornado pelo Proxmox.
*   **Tratamento de Erros:** Validação de dependências, storage ativo, conteúdo `snippets`, bridge e VMIDs antes da execução.
*   **Proteção contra destruição:** O script nunca remove VMs ou templates existentes; qualquer VMID ocupado bloqueia a criação antes da primeira alteração.

## Versões e Changelog

Atualmente o projeto está na versão **v1.6.0**.

Para ver o histórico completo de alterações, novas funcionalidades e correções de bugs de cada versão, consulte o arquivo **[CHANGELOG.md](CHANGELOG.md)**.

As versões são publicadas utilizando o padrão de [Versionamento Semântico](https://semver.org/lang/pt-BR/). Você pode acompanhar as [Releases oficiais no GitHub](https://github.com/Lauri-Zancanaro/proxmox-templates-script/releases) para baixar versões estáveis específicas.

## CI/CD e Versionamento

Este projeto inclui um workflow do GitHub Actions (`.github/workflows/shellcheck.yml`) que executa automaticamente o `shellcheck` em todos os scripts `.sh` a cada push ou pull request, garantindo a qualidade e segurança do código bash. Todos os scripts são validados para rodar sem warnings ou erros.

## Documentação Adicional

| Documento | Descrição |
|-----------|----------|
| [docs/UBUNTU-2004-TEMPLATE.md](docs/UBUNTU-2004-TEMPLATE.md) | Guia do template Ubuntu 20.04, checksum, Cloud-Init e clonagem |
| [docs/WINDOWS-TEMPLATES.md](docs/WINDOWS-TEMPLATES.md) | Guia completo para criação de templates Windows Server (Cloudbase-Init, Sysprep, troubleshooting) |
| [docs/TRUENAS-COMMUNITY-EDITION-25.10.md](docs/TRUENAS-COMMUNITY-EDITION-25.10.md) | Fluxo TrueNAS 25.10, base manual, isolamento, identidade e finalização |
| [docs/TRUENAS-PROVISIONING.md](docs/TRUENAS-PROVISIONING.md) | Provisionador full clone + midclt, disco de dados opcional, rede por manifesto, console assistido e resultados reais |
| [docs/TESTING_GUIDE.md](docs/TESTING_GUIDE.md) | Guia de pré-flight, homologação, clone e validação segura antes do deploy |

## Referências

[1] Proxmox VE Documentation: "qm(1) - QEMU/KVM Virtual Machine Manager". Disponível em: https://pve.proxmox.com/pve-docs/qm.1.html
[2] Proxmox Wiki: "Cloud-Init Support". Disponível em: https://pve.proxmox.com/wiki/Cloud-Init_Support
[3] Proxmox Wiki: "Roadmap - Proxmox VE 9.0". Disponível em: https://pve.proxmox.com/wiki/Roadmap#9.0-known-issues
[4] Proxmox Wiki: "Windows 2019 guest best practices". Disponível em: https://pve.proxmox.com/wiki/Windows_2019_guest_best_practices
[5] Proxmox Forum: "Proxmox Packer templates for Windows Server 2019/2022/2025". Disponível em: https://forum.proxmox.com/threads/proxmox-packer-templates-for-windows-server-2019-2022-2025-%E2%80%94-cloudbase-init-ansible-openssh-repo-overview.185227/
