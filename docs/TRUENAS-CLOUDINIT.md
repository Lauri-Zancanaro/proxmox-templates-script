# TrueNAS: preencher pelo Cloud-Init do Proxmox

Use a aba **Cloud-Init** para informar os dados do cliente, sem criar `request.json`. O provisionador lê a mídia NoCloud gerada pelo Proxmox e traduz os parâmetros para o middleware nativo do TrueNAS. Não instala o pacote Cloud-Init dentro do appliance nem executa comandos arbitrários do `user-data`. [1]

Esta integração é nova: testes locais e de CI não substituem uma execução real em novo clone. O template9014 e as VMs existentes não são alterados pela publicação do código. O fluxo continua assistido pelo console.

## Antes de começar

Execute como **root no nó PVE que hospeda o template**. Para o ambiente deste projeto, é `pve-eqx-sp4-02`, cluster DEFENSYS-DC. Use o repositório atualizado e confirme quórum, saúde/capacidade de storage, VMID/IP livres e rede de gerência privada. A bridge pública não deve receber o primeiro acesso com senha provisória.

São necessárias as ferramentas host `python3`, `qm`, `pvesm`, `xorriso`, `qemu-img` e o módulo Python `yaml` fornecido por `python3-yaml`. Verifique as dependências no host; não instale pacotes dentro do TrueNAS. A leitura da mídia aceita arquivo local ou volume RBD resolvido pelo PVE, com imagem raw limitada a 16 MiB.

O contrato inicial de criação exige o volume canônico `storage:vm-<VMID>-cloudinit` de 4 MiB, como no RBD usado neste projeto. Em algumas versões do PVE 8.4, o read-back de `ide0` omite o atributo textual `size=4M`; isso é aceito quando `media=cdrom` e o volid owned estão corretos. A mídia física continua sendo validada como raw de no máximo 16 MiB (e, na retomada excepcional abaixo, exatamente 4 MiB). Volumes de diretório com caminho `VMID/...` e imagens qcow2 não estão incluídos neste fluxo.

Os exemplos usam **VMID 9020**, nome `truenas-cliente01` e bridge `vmbr0`. Eles não foram reservados: ajuste antes de executar. Os endereços `192.0.2.*` são apenas documentação, nunca configuração de produção.

## 1. Criar o clone parado com o drive Cloud-Init

Na pasta do repositório, no Shell do nó:

```bash
VMID=9020
WORK="/root/truenas-provision/$VMID"

python3 scripts/truenas-provision-clone.py create-cloudinit \
  --source-vmid 9014 --vmid "$VMID" --name truenas-cliente01 \
  --bridge vmbr0 --storage cephfs-lvm \
  --iso-volume cephfs:iso/TrueNAS-SCALE-25.10.8.iso \
  --tools-storage cephfs --work-dir "$WORK" --apply
```

Não faça antes um clone pela GUI: este comando cria o full clone e registra sua origem. Ele mantém o link desconectado e `onboot=0`, cria identidades exclusivas e reserva as mídias de instalação/preparação. A fonte continua pristine, desligada e sem administrador predefinido. **Não inicie o clone nesta etapa.**

O `state.json` é gerado automaticamente como registro interno. Você não precisa montá-lo nem editá-lo.

### Retomada excepcional de uma falha de boot do create

Se uma execução antiga de `create-cloudinit` falhar **exatamente** com `ide0 CloudInitDrive deve ser media=cdrom,size=4M`, preserve o `state.json` failed e confirme no nó que a VM nunca foi iniciada. A retomada aceita somente esse registro owned, com source pristine/stopped, target stopped, `boot_guard.never_started=true` e `marker=not_started`, Cloud-Init ainda não congelado e sem request, ISO auxiliar, hash ou outro progresso:

```bash
python3 scripts/truenas-provision-clone.py recover-cloudinit-create \
  --state "$WORK/state.json" --apply --confirm-never-started
```

O comando verifica novamente a source, a ISO oficial, a identidade/rede/discos e o volid Cloud-Init raw de exatamente 4 MiB. Antes da única mutação (`qm set ... --boot order=ide2`), salva o failed record em um backup novo, privado e não sobrescrevível, e registra o read-back. Não reclona, não rekey-a discos, não exporta nem lê seed, não altera a mídia e não força a fase. Se o estado, a configuração, a ISO ou a prova de nunca iniciado divergirem, ele recusa sem mutação. Não use essa operação em VM que já tenha sido bootada nem para adotar um clone existente; preserve o erro, o backup e os logs originais.

## 2. Preencher os campos na interface Proxmox

Abra a **nova VM → Cloud-Init** e preencha:

- **User:** `truenas_admin`.
- **DNS domain:** domínio do cliente, por exemplo `infra.example`.
- **DNS servers:** DNS reais da rede.
- **IP Config net0:** endereço IPv4 estático com prefixo e gateway reais.
- **Password:** opcional. Se preencher, o cadastro administrativo pedirá a senha original por entrada oculta e a conferirá contra o hash da mídia.

O hostname vem do nome real da VM. O provisionador exige o prefixo `truenas-` e o acrescenta se você não informar; por isso, use o nome completo desejado em `--name`, em minúsculas e com no máximo 63 caracteres no total. Não use DHCP, mais de uma interface/domínio, IPv6 ou snippets `cicustom` neste primeiro contrato. Deixe **SSH public key** vazio: chaves SSH e comandos arbitrários no `user-data` são recusados, não executados. O formato inicial é NoCloud, não ConfigDrive2 de Windows.

Salve e clique em **Regenerate Image**. O Proxmox gera o drive virtual com os arquivos NoCloud; o provisionador também o regenera de modo controlado antes da leitura. [1] [2]

### Usar uma senha inicial comum

Para não digitar novamente uma senha a cada cadastro, configure-a **uma única vez no nó**, em arquivo privado. O comando pergunta a senha duas vezes sem exibi-la e cria um arquivo novo com permissão 0600, sem sobrescrever um existente:

```bash
python3 scripts/truenas-provision-cloudinit-admin.py set-initial-password \
  --file /root/.config/truenas/initial-password
```

Deixe **Password** vazio no Cloud-Init se a única origem da senha for esse arquivo. Se preencher a GUI, o valor deve corresponder ao arquivo; caso contrário, a aplicação é recusada. A senha compartilhada não vai para o template, código, ISO auxiliar ou relatórios. Ela é aplicada somente ao criar o primeiro administrador de cada clone.

Uma senha comum permite acesso a todos os clones que ainda a utilizem. Mantenha a configuração inicial na rede privada e **troque a senha pelo TrueNAS antes de entregar ao cliente**. Esta implementação não promete uma troca obrigatória automática no primeiro login. O administrador e a senha original de9019 não são alterados.

## 3. Ler o drive e preparar as mídias

Com a VM ainda parada, volte ao Shell do nó:

```bash
python3 scripts/truenas-provision-clone.py prepare-cloudinit \
  --state "$WORK/state.json" --apply
```

A mídia real é lida sem montagem gravável. O parser só aceita o contrato de configuração suportado e confere a interface pelo MAC. Não interpreta os arquivos como scripts. A senha ou o hash da mídia não são copiados ao manifesto, à ISO auxiliar ou aos logs; somente a classificação e fingerprints de integridade entram nos registros.

A validação de conectividade adota **primeiro DNS informado, porta TCP 53**. Isso não é um campo Cloud-Init nem um teste completo de resolução DNS. Se esse serviço não aceitar TCP 53, informe um endpoint adequado:

```bash
python3 scripts/truenas-provision-clone.py prepare-cloudinit \
  --state "$WORK/state.json" --validation-host 192.0.2.53 \
  --validation-port 53 --apply
```

Use só uma das chamadas acima. Continue apenas após sucesso em `tools_attached`. A configuração e a mídia ficam congeladas por integridade: não altere os campos Cloud-Init, os discos ou o hardware durante as fases seguintes.

## 4. Preparar a identidade antes do primeiro boot instalado

No Shell do nó:

```bash
qm start "$VMID"
```

Abra o Console da nova VM, aguarde a ISO oficial, selecione **2) Shell** ou **2 Shell** e confirme o prompt root. **Não selecione Install/Upgrade.**

Volte ao Shell do nó, na mesma sessão/pasta:

```bash
python3 scripts/truenas-provision-clone.py offline \
  --state "$WORK/state.json" --apply --console-ready
```

Espere `offline_success`, `phase: identity_prepared` e a VM parada. O script remove a ISO oficial e ajusta o boot para `scsi0`. Não repita a personalização em uma VM que já iniciou o sistema instalado. Se falhar, preserve o estado e os logs; não edite `phase` para tentar prosseguir.

## 5. Aplicar a rede e criar o administrador

Inicie novamente somente o clone:

```bash
qm start "$VMID"
```

No menu do TrueNAS, selecione **Open Linux Shell** e confirme o prompt root. No Shell do nó:

```bash
python3 scripts/truenas-provision-clone.py apply-network \
  --state "$WORK/state.json" --apply --console-ready \
  --enable-link --restricted-network
```

`--restricted-network` declara que você preparou a rede privada/restrita; não cria regras de firewall sozinho. Aguarde `network_applied`. Se a shell já estiver observada na serial, acrescente `--serial-shell`.

Para o administrador, a shell root precisa estar observada na serial. Se necessário, somente no prompt root real do **console do clone**, execute a preparação já utilizada pelo projeto:

```bash
stty -F /dev/ttyS0 sane 115200 -echo -ixon -ixoff
exec setsid --wait --ctty bash -i </dev/ttyS0 >/dev/ttyS0 2>&1
```

Volte ao Shell do nó. Para a senha inicial comum configurada no arquivo:

```bash
python3 scripts/truenas-provision-cloudinit-admin.py apply \
  --state "$WORK/state.json" --apply --console-ready --serial-shell \
  --initial-password-file /root/.config/truenas/initial-password
```

Sem `--initial-password-file`, o comando pergunta a senha em entrada oculta somente quando o guest realmente a solicitar. Se o drive tiver hash, ele confere a senha original; não usa o hash como senha literal. Sem senha no drive, a entrada interativa é confirmada duas vezes. O Proxmox pré-calcula hashes por padrão para Linux; não é possível recuperar a senha original do hash. [3]

O cadastro usa `user.setup_local_administrator` nativo, com login `truenas_admin`, sem reset de conta existente, sem senha de root ou SSH habilitados. [4] Um no-op não lê o arquivo nem pede senha. Em falha, preserve o recibo e não repita o cadastro às cegas.

### Releitura após o primeiro boot e reconstrução da mídia

O PVE 8.4 pode reconstruir os bytes do CloudInitDrive quando a VM é iniciada. Por isso, uma releitura pode encontrar `media_sha256` diferente mesmo quando os três arquivos NoCloud suportados continuam semanticamente iguais. Isso **não** permite afirmar que somente timestamps mudaram: neste fluxo não há uma ISO original exportada para essa prova.

`read_cloudinit_seed` primeiro valida estritamente `request` do parser, `cloudinit.request` e `state.request` (iguais entre si), `username`, `password_kind` e o formato da senha. Também conserva todos os guards de ownership/configuração, compara o `media_size` congelado com o tamanho raw atual usando inteiro real (não `bool`) e exige raw sem backing dentro do limite de 16 MiB. Somente se todos esses checks passarem e `password_kind` for `unset` nos dois lados, com `password: null`, a diferença de bytes é classificada como `credential_free_semantic_match`. Hashes ou plaintext continuam exigindo igualdade byte a byte; qualquer senha introduzida, request alterado, tamanho divergente, mídia não-raw/backing, alteração de configuração/integridade ou desvio de ownership é recusado.

O retorno dessa leitura contém apenas em memória `media_validation` (`byte_exact` ou `credential_free_semantic_match`) e `frozen_media_sha256`. A leitura não reescreve `state.json`, `cloudinit.media_sha256` ou `phase`, não chama `qm cloudinit update` e não regenera/adota configuração. O wrapper administrativo consome o objeto em memória e continua limpando sua referência ao terminar; nenhum segredo é gravado como metadado.

## 6. Conferir antes da entrega

Acesse a WebUI pelo IP configurado e entre como `truenas_admin`. Antes de trocar a senha provisória, faça reboot gracioso **somente do clone**, observe novamente a shell root serial e use os verificadores:

```bash
python3 scripts/truenas-provision-clone.py verify-network \
  --state "$WORK/state.json" --console-ready --serial-shell

python3 scripts/truenas-provision-cloudinit-admin.py verify \
  --state "$WORK/state.json" --console-ready --serial-shell
```

O segundo comando pode pedir a senha para autenticar, mas não a redefine. Se estiver usando a senha comum, pode acrescentar `--initial-password-file /root/.config/truenas/initial-password` também ao `verify`. Conclua as verificações, troque a senha provisória pela WebUI e passe ao gerenciamento nativo; a senha alterada não precisa continuar correspondendo ao seed antigo.

Somente depois de concluir o provisionamento, amplie **`scsi1`** para a capacidade contratada. Não altere `scsi0`. Na janela Resize Disk do PVE, o tamanho informado é o acréscimo. Depois de confirmar o tamanho no TrueNAS, configure o pool ZFS no disco identificado por serial `MANUS-TN-DATA-<VMID>`.

Não execute resize ou crie pool durante estas fases. Depois de mudanças externas/resize, não reutilize verificadores baseados no snapshot antigo nem edite o estado para contornar guards. O suporte de dois discos, esta integração Cloud-Init, o resize e o pool ainda requerem homologação real no ambiente antes de produção.

## Referências

[1]: https://pve.proxmox.com/wiki/Cloud-Init_Support "Proxmox — Cloud-Init Support"
[2]: https://cloudinit.readthedocs.io/en/latest/reference/datasources/nocloud.html "Cloud-init — NoCloud data source"
[3]: https://pve.proxmox.com/wiki/Cloud-Init_FAQ "Proxmox — Cloud-Init FAQ"
[4]: https://api.truenas.com/v25.10.0/api_methods_user.setup_local_administrator.html "TrueNAS25.10 — user.setup_local_administrator"
