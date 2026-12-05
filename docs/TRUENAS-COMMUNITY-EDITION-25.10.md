# TrueNAS Community Edition 25.10.8 — base pré-instalada e clones personalizados

O fluxo mantém a base instalada **sem primeiro boot do sistema operacional**, sem administrador predefinido e sem discos de dados. Cada full clone deve receber a personalização offline antes de iniciar o TrueNAS instalado. **Não usar Clone → boot direto.** A customização é experimental, não um procedimento oficial de generalização do TrueNAS.

## Componentes

`scripts/truenas-templates.sh` prepara o hardware e verifica a ISO; não instala o SO nem cria clones automaticamente. A CLI principal oferece:

```bash
./proxmox-templates.sh truenas-2510
TRUENAS_FINALIZE_APPROVED=true ./proxmox-templates.sh finalize-truenas 9014 \
  --confirm-installed --confirm-identity-clean
```

O primeiro comando cria somente a VM de instalação desligada. O segundo remove a ISO esperada, configura boot em `scsi0` e converte a base em template após conferir configuração e declarações operacionais. As flags não executam limpeza nem comprovam a identidade interna do guest. TrueNAS não participa de `all` ou dos loops Linux.

`scripts/truenas-personalize-offline.sh` prepara **cada clone** dentro do ISO/rescue. `scripts/truenas-audit-identity.py` coleta evidência de identidade e configuração depois do boot, sem imprimir senhas, private keys ou seed de criptografia.

## Hardware e ISO

Defaults: VMID `9014`, nome `truenas-ce-2510-install`, 4 vCPU `host`, 16 GiB fixos, balloon `0`, um boot disk SCSI de 32 GiB, `q35`, OVMF sem chaves de Secure Boot pré-inscritas, VirtIO-SCSI, rede VirtIO, `onboot=0`, `firewall=1` e `link_down=1`. O finalizador aceita `virtio-scsi-pci` e `virtio-scsi-single`. O módulo não adiciona Cloud-Init, snippets, TPM, passthrough ou discos de dados.

Na preparação, o boot é exclusivamente `order=ide2`, sem fallback para o sistema instalado. Somente a finalização configura `order=scsi0` na base.

Tags exigidas pelo finalizador, independentemente da ordem:

```text
truenas;community-edition;25.10;install;pve8
```

O nome precisa corresponder exatamente a `TRUENAS_VM_NAME`. Para uma base com nome diferente, definir o override em `config.local.env` e usar as tags esperadas no recurso próprio. A disponibilidade do VMID é consultada no inventário global, evitando substituir recursos existentes.

A ISO fixada é `TrueNAS-SCALE-25.10.8.iso`, publicada em:

```text
https://download.sys.truenas.net/TrueNAS-SCALE-Goldeye/25.10.8/TrueNAS-SCALE-25.10.8.iso
https://download.sys.truenas.net/TrueNAS-SCALE-Goldeye/25.10.8/TrueNAS-SCALE-25.10.8.iso.sha256
```

SHA-256 validado nesta implementação: `af5c8cea73d6258429aa0cad4b1a30732bd85db36b1ce9ce14a55be8f419d7bc`. O módulo obtém o checksum por HTTPS e revalida o cache. Arquivo divergente não é removido nem sobrescrito. A instalação oficial recomenda UEFI, Secure Boot desabilitado e verificação da imagem [1].

Variáveis relevantes em `config.local.env`:

```bash
TRUENAS_VM_ID=9014
TRUENAS_VM_NAME="truenas-ce-2510-install"
TRUENAS_CORES=4
TRUENAS_MEMORY=16384
TRUENAS_BOOT_DISK_SIZE="32G"
TRUENAS_ISO_STORAGE="local"
TRUENAS_ISO_DOWNLOAD_DIR="/var/lib/vz/template/iso"
# BRIDGE_NET e STORAGE_POOL devem corresponder ao destino escolhido.
```

O storage e o diretório ISO devem representar a mesma área. A bridge configurada não implica que a rede seja segura: o guest TrueNAS pode tentar DHCP por padrão, mas `link_down=1` impede acesso durante bootstrap.

## Instalar a base sem primeiro boot

Iniciar somente o instalador ISO, conferir o único disco de 32 GiB e concluir a instalação. A instalação apaga o disco escolhido [1]. Usar a opção de configuração posterior pela WebUI, sem definir administrador/senha comum na base. Na instalação programática oficial, o equivalente usado nos testes é `authentication=None`.

Ao terminar, **desligar pelo próprio ambiente ISO**, antes de qualquer boot do TrueNAS instalado. Não configurar WebUI, importar pools, criar usuários, shares ou gerar identidade de serviço na base. A personalização e os boots de teste são realizados nos clones; a base permanece pristine e desligada.

## Guards e personalização offline

O script exige `--input` com um JSON contendo exatamente:

```json
{"vmid":9015,"product_uuid":"UUID_REAL_DO_CLONE","bootdisk_serial":"MANUS-TN-9015"}
```

Usar o UUID real obtido de `qm config <VMID>` ou `/sys/class/dmi/id/product_uuid`. O serial do boot disk deve ser `MANUS-TN-<VMID>` e coincidir com o valor visto pelo guest. UUID e serial não podem ser copiados da base.

A VM está **ligada no ISO**, mas o SO instalado não está em execução. O script verifica um único disco `TYPE=disk` de exatamente 32 GiB, uma ESP e uma partição ZFS do disco aprovado, um único vdev do `boot-pool`, bootfs `boot-pool/ROOT/25.10.8`, root originalmente `readonly=on` e snapshot `@pristine`. O pool não pode estar previamente importado.

Devem existir `/data/first-boot`, `/data/truenas-eula-pending` e os bancos instalado/factory. Não pode haver usuário não-builtin, senha válida de UID0, certificado UI/CA, referência de certificado, host key SSH, authorized_keys ou `/data/pwenc_secret` e demais artefatos de credenciais/configuração bloqueados. Uma imagem configurada deve abortar, não ser sanitizada por heurística.

O único default criptografado permitido é o legado `services_ssh.ssh_privatekey`: ambos os bancos devem ter exatamente uma linha com o mesmo blob de 56 bytes ASCII/base64 que decodifica para 40 bytes, e o arquivo factory original precisa ter SHA-256 `744f2b2766d4175c721641319b20cd5fc683d3f37c4299eee0c3801c5e1ef376`. Somente após os guards esse campo é normalizado para `TEXT ''` em ambos os bancos, com transações/readback. Isso é uma mutação SQL restrita, registrada na auditoria; não remove chaves efetivas. O retry pristine também aceita o campo já vazio nos dois bancos.

Sem seed, não é possível provar o plaintext por descriptografia estrita. O fallback vazio do middleware não é usado como prova. O middleware oficial gera uma seed nova no primeiro boot quando a verificação de criptografia falha [2].

O script roda em mount namespace privado para não propagar mounts aos serviços do ISO. Ele gera um hostid novo de quatro bytes, esvazia `/etc/machine-id`, remove o ID do D-Bus, executa `zpool reguid`, reconstrói initramfs com o Python instalado dentro do chroot e atualiza GRUB/EFI. O caminho de importação aprovado e `/run/udev` são disponibilizados somente no chroot. As propriedades read-only são restauradas e o pool é exportado; falha de cleanup invalida o resultado.

## Receita por full clone

1. Criar um full clone desligado, com VMID livre. Preservar o volume e todas as opções de `scsi0`, alterando apenas seu serial para `MANUS-TN-<VMID>`. Conferir MAC/SMBIOS distintos da base e de outros clones.
2. Manter `onboot=0` e `link_down=1`. Anexar a ISO oficial em `ide2`, definir boot exclusivamente no ISO para esta fase e iniciar. Nunca deixar fallback automático para o SO antes da personalização.
3. Em uma estação de desenvolvimento, criar uma ISO auxiliar contendo os dois scripts e o JSON real de cada clone. Não instalar ferramentas adicionais no host Proxmox ou no appliance para isso. Exemplo com `xorriso` já disponível na estação:

   ```bash
   mkdir -p tools
   cp scripts/truenas-personalize-offline.sh scripts/truenas-audit-identity.py tools/
   # Criar tools/clone-9015.json com os valores reais conferidos.
   xorriso -as mkisofs -V TNCLONETOOLS -J -R -o truenas-clone-tools.iso tools/
   ```

4. Enviar a mídia auxiliar ao storage ISO e anexar em `ide3`. No shell do ISO, conferir `lsblk`; no arranjo testado, a mídia auxiliar é `/dev/sr1`. Montar somente o CD correto e aplicar:

   ```bash
   mkdir -p /media/tools
   mount -o ro /dev/sr1 /media/tools
   bash /media/tools/truenas-personalize-offline.sh \
     --input /media/tools/clone-9015.json \
     --audit /run/offline-audit.json --apply
   cat /run/offline-audit-9015.json
   ```

   O script acrescenta automaticamente `-<VMID>` ao nome do audit. Exigir exit code zero, `result=success`, GUID/hostid novos e cleanup/export sem erro. Copiar a evidência para fora do guest antes de desligar o ISO: `/run` não persiste.

5. Desligar graciosamente pelo ISO. Com o clone parado, remover somente a ISO oficial, manter a auxiliar para auditoria se necessário e configurar o disco como única entrada de boot:

   ```bash
   qm set 9015 --delete ide2
   qm set 9015 --boot order=scsi0
   qm start 9015
   ```

   Estes IDs são exemplos; usar exclusivamente o clone criado e conferido. Não trocar o volume de `scsi0` nem retirar isolamento de rede.

6. No console instalado, escolher `7) Open Linux Shell`. Como o root filesystem é read-only, montar o CD auxiliar em `/run` e executar:

   ```bash
   mkdir -p /run/tools
   mount -o ro /dev/disk/by-label/TNCLONETOOLS /run/tools
   python3 /run/tools/truenas-audit-identity.py
   ```

   Guardar o JSON entre `MANUS_AUDIT_BEGIN`/`MANUS_AUDIT_END` fora do guest. Rebootar graciosamente, executar o auditor de novo e repetir no segundo clone.

## Critérios de aceitação

Nos quatro boots, exigir middleware ativo, boot pool ONLINE, `machine-id` válido, marcador first-boot consumido, somente boot-pool, sem admin/senha/API keys/shares e SSH desabilitado. A API de configuração administrativa é `user.has_local_administrator_set_up`.

Entre clones, `machine-id`, digest do hostid, pool GUID, MAC/SMBIOS, fingerprints SSH, certificado UI e digest da seed pwenc precisam ser distintos. Após reboot, essas identidades devem permanecer iguais dentro de cada clone, mas o boot ID deve mudar. O auditor coleta somente digests/fingerprints e indicadores; não imprime private keys, seed ou senhas.

O comparador deve ser executado fora do guest com as quatro evidências JSON, na ordem primeiro boot/reboot do clone A e primeiro boot/reboot do clone B:

```bash
python3 scripts/truenas-compare-audits.py a-boot.json a-reboot.json \
  b-boot.json b-reboot.json --output comparison.json
```

Exigir exit code zero e `result=success`. O comparador testa cada algoritmo SSH compartilhado, não apenas a diferença de um conjunto de chaves.

### Testes reais desta implementação

Em 04/12/2026, no Proxmox VE 8.4.17, a personalização offline v3 terminou com exit zero e export normal do pool nos full clones 9015 e 9016. Cada clone iniciou o TrueNAS 25.10.8 e passou por reboot gracioso: quatro auditorias reais, comparação `result=success`, **65 de 65 critérios aprovados**. Machine ID, hostid, pool GUID, SMBIOS/MAC, três algoritmos SSH, certificado UI e seed pwenc ficaram distintos entre clones e persistiram dentro de cada clone após reboot; os boot IDs mudaram. Middleware ativo, boot-pool ONLINE, sem administrador/senha/API keys/shares e SSH desabilitado nas quatro auditorias.

A base 9014 foi convertida em template após esses testes, preservando o SO instalado sem primeiro boot. Os clones foram criados antes da conversão da base; não foi criado outro clone após `qm template`. A configuração final do template foi verificada. Os clones de teste foram preservados desligados e isolados; a mídia auxiliar v4 foi desanexada para não reutilizar seu auditor antigo.

Na primeira auditoria de 9015, a CLI retornou o literal Python `False` e o parser inicial registrou `null`. Uma consulta direta no mesmo boot confirmou ausência de administrador; o raw log foi preservado e o JSON normalizado identifica essa evidência adicional. O parser publicado aceita `True`, `False`, `None` e JSON; foi usado diretamente nas três auditorias posteriores.

Os testes não significam que todos os serviços ficaram sem falhas. Em 9016, `console-setup` falhou no primeiro boot por arquivo temporário ausente e concluiu no reboot; `nmbd` expirou nos dois boots com a rede desconectada, sem causa definitivamente estabelecida; `ipa-epn.timer` recusou iniciar porque seu serviço estava masked. Houve também warnings de dpkg/microcode/mdadm no rebuild de initramfs, apesar de exit zero. Nenhum pacote, proteção read-only ou serviço foi alterado para ocultar avisos. Não foram testados acesso WebUI por rede, cadastro de administrador, compartilhamentos, discos de dados, upgrades ou produção NAS.

## Testes locais e limites

```bash
bash tests/test-truenas.sh
bash tests/test-truenas-offline.sh
python3 tests/test-truenas-audit.py
python3 tests/test-truenas-compare.py
python3 -m py_compile scripts/truenas-audit-identity.py scripts/truenas-compare-audits.py
shellcheck --severity=warning --shell=bash scripts/truenas-templates.sh \
  scripts/truenas-personalize-offline.sh tests/test-truenas.sh tests/test-truenas-offline.sh
```

Mocks cobrem o contrato, mas não substituem os boots reais. A rotina está fixada em **25.10.8 e boot disk32GiB**; qualquer outra release, atualização ou mudança relevante exige reteste. O script não oferece reversão do pool GUID; restaurar `@pristine` não desfaz `zpool reguid`. Para recuperação, preferir recriar um clone pristine, preservando antes a evidência e sem apagar dados úteis.

Este é um template somente de SO, não um NAS de produção pronto. Planejar discos de dados separadamente. Antes de habilitar uplink, configurar administrador individual e acesso de gerenciamento privado/restrito; não expor a WebUI de configuração inicial em rede pública.

## Referências

[1]: https://www.truenas.com/docs/scale/25.10/gettingstarted/install/installingscale/ "Installing TrueNAS 25.10"
[2]: https://github.com/truenas/middleware/tree/29ed02b8082f38494b0d2896bada8151f0d59716 "Código middleware TrueNAS 25.10.8 verificado na implementação"
