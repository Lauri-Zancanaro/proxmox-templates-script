# Template Ubuntu 20.04 LTS (Focal Fossa)

Este guia descreve o template Ubuntu 20.04 criado pelo script com Cloud-Init. O comando dedicado é `ubuntu-2004`; ele também é incluído nos fluxos `linux` e `all`.

O VMID padrão é `9013` e pode ser alterado em `config.local.env`. Esse valor é apenas uma configuração do script, não uma confirmação de disponibilidade no cluster. O preflight consulta o inventário antes de criar a VM e bloqueia conflitos; o VMID `9012` do Windows Server 2019 e os demais IDs existentes não são alterados.

> **Status de suporte:** o suporte padrão do Ubuntu 20.04 terminou em 31/05/2025; a Canonical informa Ubuntu Pro/ESM até maio de 2030. Confirme a cobertura aplicável ao seu contrato antes de usar o template em produção. [1]

## Configuração local

Copie o exemplo e mantenha os valores específicos do ambiente fora do arquivo versionado:

```bash
cp config.local.env.example config.local.env
chmod 600 config.local.env
```

Exemplo sem senha ou outro segredo embutido. `vmbr1`, `cephfs-lvm` e `cephfs` são somente exemplos; substitua-os pelos nomes realmente existentes no seu ambiente:

```bash
#!/usr/bin/env bash

STORAGE_POOL="cephfs-lvm"
SNIPPETS_STORAGE="cephfs"
BRIDGE_NET="vmbr1"

# Prefira chave SSH; deixe a senha vazia no template.
CI_USER="mecloud360"
CI_PASSWORD=''
CI_SSHKEY="/root/.ssh/id_ed25519.pub"
CI_NETWORK="dhcp"

# Opcional: altere se 9013 não estiver disponível no seu cluster.
VMID_UBUNTU_2004=9013
```

O storage de snippets precisa aceitar o conteúdo `snippets` e ser acessível pelos nós que poderão executar os clones. Não copie valores de pool, bridge ou rede de outro ambiente sem validá-los no seu próprio Proxmox.

## Preflight e criação

Primeiro valide o ambiente sem criar ou remover VMs:

```bash
./proxmox-templates.sh preflight
```

Esse `preflight` é global: verifica todos os IDs configurados e pode reportar os templates existentes como ocupados. Não remova esses templates nem mude seus IDs para fazê-lo passar. Para criar apenas o Ubuntu 20.04, o comando específico abaixo executa suas próprias validações de ambiente e verifica somente o VMID Focal configurado:

```bash
./proxmox-templates.sh ubuntu-2004
```

Os comandos abaixo também incluem o Focal:

```bash
./proxmox-templates.sh linux  # todos os templates Linux
./proxmox-templates.sh all    # Linux e Windows
./proxmox-templates.sh list   # estado dos IDs configurados
```

O template usa os defaults Linux do projeto: **2 vCPUs, 2048 MiB (2 GiB) de memória e disco redimensionado para 32 GiB**, quando a imagem original é menor. A VM é convertida em template e não é iniciada pelo fluxo de criação.

## Verificação SHA-256

Para o Ubuntu 20.04, o script usa a imagem oficial configurada em `URL_UBUNTU_2004` e o manifesto `SHA256SUMS` no mesmo diretório, configurado em `URL_UBUNTU_2004_SHA256SUMS`.

A fonte padrão é a release oficial `20250624`, em `https://cloud-images.ubuntu.com/releases/focal/release/ubuntu-20.04-server-cloudimg-amd64.img`, imagem QCOW2 amd64 com Cloud-Init. A publicação permanece disponível, mas é marcada como fim do suporte regular. [2]

A cada execução do template, o manifesto é baixado novamente por HTTPS, inclusive quando a imagem já está no cache local. O nome `ubuntu-20.04-server-cloudimg-amd64.img` é comparado literalmente com a entrada do manifesto, sem interpretação como glob ou expressão de arquivo. A criação falha fechada antes de `qm create` quando o manifesto não pode ser baixado, não contém um hash SHA-256 válido para esse arquivo ou o hash calculado não corresponde.

Essa validação do `SHA256SUMS` por HTTPS fornece uma verificação de integridade do arquivo. O script **não faz validação GPG automática** e esta etapa não deve ser descrita como autenticação por assinatura GPG. Se a URL da imagem for substituída por um override local, mantenha o manifesto HTTPS correspondente e revise o par de arquivos.

## Clonar e configurar a rede

Exemplo de clone; escolha um VMID de destino livre no seu ambiente:

```bash
qm clone 9013 10013 --name focal-app-01
```

O template deixa `ipconfig0` como `ip=dhcp` por padrão. Isso é apenas metadado para o Cloud-Init solicitar DHCP; não atribui nem garante um endereço IP público utilizável. Antes de iniciar o clone, configure o endereço público e o gateway reais fornecidos pelo seu ambiente:

```bash
qm set 10013 --ipconfig0 ip=<IP_PUBLICO>/<PREFIXO>,gw=<GATEWAY_PUBLICO>
qm set 10013 --sshkeys /root/.ssh/id_ed25519.pub
qm start 10013
```

Substitua todos os placeholders pelos valores autorizados para o clone. Não é seguro inferir o pool público, prefixo, gateway, DNS ou bridge a partir deste repositório; esses valores dependem do ambiente de destino. Pela GUI, faça a mesma configuração na aba **Cloud-Init**, regenere a unidade e só então inicie a VM.

## QEMU Guest Agent

Quando `ENABLE_QEMU_AGENT=true`, a configuração Proxmox do template recebe `agent=enabled=1` e um snippet vendor para instalar `qemu-guest-agent` no primeiro boot do clone. A instalação do pacote depende de rede funcional e de acesso aos repositórios APT naquele primeiro boot. Portanto, habilitar o agente no lado Proxmox não comprova que o pacote já está instalado ou ativo dentro do convidado; valide isso depois que o clone iniciar com conectividade.

Para a primeira inicialização, confirme também que a chave SSH configurada é a correta e que o Cloud-Init conseguiu aplicar os metadados. Em caso de falha, consulte o console e os logs do Cloud-Init no clone antes de alterar o template.

## Referências

[1]: https://ubuntu.com/security/esm "Canonical: Expanded Security Maintenance e ciclo de suporte"
[2]: https://cloud-images.ubuntu.com/releases/focal/release/ "Canonical: Ubuntu 20.04 Focal cloud images, release 20250624"
[3]: https://ubuntu.com/docs/public-images/public-images-how-to/verify-image-checksum/ "Canonical: verificação de checksum e assinatura de imagens"

Para verificação adicional por assinatura, siga o procedimento oficial da Canonical com `SHA256SUMS.gpg` e o keyring Ubuntu Cloud Image, antes da comparação do SHA-256. [3]
