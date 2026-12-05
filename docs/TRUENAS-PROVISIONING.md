# Provisionar um full clone TrueNAS CE 25.10.8

O comando `provision-truenas` coordena **full clone + preparação offline de identidade + bootstrap nativo por `midclt`**. Não instala Cloud-Init, não usa APT no appliance e não modifica a rede do host. O template de origem permanece desligado e sem primeiro boot do sistema instalado. A primeira versão é **assistida pelo console**: o operador abre o shell Linux da ISO e, depois, do sistema instalado. Anexar a ISO auxiliar não executa scripts sozinho.

## Pré-condições

Execute o provisionador como root **no nó PVE que hospeda o template**. Python3, `qm`, `pvesm` e `xorriso` ou `genisoimage` devem estar disponíveis; o script não instala dependências. A origem deve ser template TrueNAS pristine, OVMF/q35, com apenas boot `scsi0` de32GiB e EFI, serial `MANUS-TN-<VMID>`, sem Cloud-Init. Não use como origem um clone já inicializado e não repita a personalização offline em uma VM já bootada.

Antes de criar, confira quórum, saúde/capacidade atual do storage, bridge e disponibilidade do IP/VMID. `plan` **valida apenas o contrato e imprime ações**: não consulta PVE, Ceph ou conectividade. A pré-checagem do provisionador verifica origem, destino e checksum da ISO; não substitui a avaliação operacional de Ceph nem comprova IP livre. Ping sem resposta não garante ausência de conflito.

O link começa desconectado, com `onboot=0`, `firewall=1` e agente desabilitado. `firewall=1` sozinho não cria regras de isolamento: prepare gerência privada/restrita antes de habilitar a NIC. O bootstrap não cria administrador, senha comum, chave API, pool de dados ou compartilhamentos.

## Pedido e plano

O pedido contém exatamente oito campos. UUID/MAC/serial são gerados pelo host e incluídos no manifesto completo após o clone. Os endereços abaixo são **exemplos de documentação**, não valores para aplicar em produção. Escolha um novo VMID livre.

```json
{
  "source_vmid": 9014,
  "vmid": 9020,
  "hostname": "nas-lab-9020",
  "domain": "infra.example",
  "ipv4": "192.0.2.50/24",
  "gateway": "192.0.2.1",
  "dns": ["192.0.2.53"],
  "validation": {"tcp_host": "192.0.2.53", "tcp_port": 53}
}
```

Salve como `request.json`, com permissão0600. O endpoint TCP deve ser alcançável no ambiente real e adequado para validar a conectividade pretendida; não se trata de um teste completo de resolução DNS ou serviço NAS.

```bash
./proxmox-templates.sh provision-truenas plan \
  --request request.json --bridge vmbr0 --storage cephfs-lvm \
  --iso-volume cephfs:iso/TrueNAS-SCALE-25.10.8.iso \
  --tools-storage cephfs --work-dir /root/truenas-provision/9020
```

`prepare` sem `--apply` também é somente plano. O plano usa UUID/MAC placeholders para validar o esquema: **não são a identidade final da VM**. `--work-dir` deve ser absoluto e exclusivo por clone.

## 1. Criar clone e mídias, sem iniciar

Depois das pré-checagens operacionais, use os mesmos argumentos com `prepare --apply`:

```bash
./proxmox-templates.sh provision-truenas prepare --apply \
  --request request.json --bridge vmbr0 --storage cephfs-lvm \
  --iso-volume cephfs:iso/TrueNAS-SCALE-25.10.8.iso \
  --tools-storage cephfs --work-dir /root/truenas-provision/9020
```

O host verifica o SHA256 oficial fixado do release, cria full clone, gera UUID/MAC exclusivos e ajusta somente o serial do boot disk, conservando suas demais opções. A ISO oficial vai para `ide2`, a auxiliar para `ide3` e o boot fica exclusivamente em `ide2`, sem fallback para o SO. O estado fica em `state.json`0600, sob diretório0700, com lock. A ISO auxiliar tem label `TNPROV<VMID>`, manifesto completo, JSON de identidade com exatamente três campos, scripts e `SHA256SUMS`.

No PVE8.4.17/qemu-server8.4.5, anexar novos CDs pode sobrescrever `--boot` mesmo quando enviado na mesma chamada. Por isso a preparação exige o alvo parado, anexa somente as duas mídias esperadas, confere que nenhuma identidade/NIC/disco/opção mudou além desse append de boot transitório e define `order=ide2` em **comando separado**. Só registra `tools_attached` após read-back estrito e nova confirmação de `stopped`. O provisionador não inicia a VM no intervalo. Interrupção/falha nesse intervalo continua fail-closed; não editar `phase` nem iniciar o alvo parcial.

Falhas preservam a VM parcial e os arquivos para diagnóstico. O provisionador **não destrói nem sobrescreve VMs/ISOs existentes**. Não repita `prepare` para recuperar uma VM parcial; examine estado/evidências primeiro.

Há uma única recuperação explícita: `prepare --resume-cloned --apply`, com os mesmos argumentos, aceita um estado `failed` imediatamente após o full clone e **antes de qualquer preparação de identidade ou mídia**. Exige origem inalterada, alvo desligado com configuração exatamente igual ao snapshot registrado, serial/bridge ainda herdados, apenas boot32GiB+EFI e nenhum `ide2/ide3`. Não executa outro `qm clone`, não destrói recursos e não recupera fases offline/rede. Não use essa opção se a VM tiver sido iniciada; os guards offline posteriores continuam obrigatórios.

Essa recuperação requer que o snapshot do clone tenha sido registrado. Se o processo for interrompido entre uma alteração no PVE e a leitura/gravação do estado, não há reconciliação automática. Isso também vale para a remoção da ISO após a preparação offline. Preserve os arquivos e diagnostique o estado real; não altere livremente `phase` nem repita a receita de identidade para tentar destravar o fluxo.

## 2. Preparar identidade offline pelo shell da ISO

Inicie **somente o novo clone**, abra seu console VGA e aguarde a tela real da ISO. No release25.10.8, escolha `2) Shell` e confira o prompt root. Não automatize menus sem observar a tela.

```bash
qm start 9020
./proxmox-templates.sh provision-truenas offline \
  --state /root/truenas-provision/9020/state.json \
  --apply --console-ready
```

`--console-ready` declara que o shell root está aberto; não é uma aprovação de mudanças pelo Manus. O provisionador redireciona o shell para a serial, confirma um nonce sem falso positivo de eco, monta a ISO auxiliar read-only, valida hashes e executa a receita offline v3 já existente. Captura auditoria e saída antes de desligar graciosamente a ISO. Depois de confirmar `stopped`, retira apenas `ide2`, define boot `scsi0` e registra `identity_prepared`. Não inicia automaticamente o SO.

Se o VGA estiver ilegível, a ISO oferece a entrada GRUB `Start TrueNAS SCALE Installation (115200 baud)`. Pause o temporizador antes de selecionar a entrada, leia o menu real pela serial e abra `2) Shell`. Se necessário, Ctrl-L redesenha o menu sem escolher uma opção. Depois de observar o prompt root na serial, acrescente **`--serial-shell`** a `offline`, `apply-network` ou `verify-network`: o handshake usa a serial já aberta e não injeta teclado no VGA. A flag não abre o shell nem substitui a observação do prompt. Ela também é útil para chamadas subsequentes enquanto o shell permanece redirecionado à serial.

Uma falha após mudanças de identidade **não é reversível por repetir o script**. Preserve o diagnóstico; use um novo clone pristine se for necessário recomeçar. Os guards da receita e da fase impedem reaplicação inadvertida.

## 3. Aplicar rede no sistema instalado

Inicie novamente o clone e aguarde o primeiro boot/middleware. Abra o menu de console do TrueNAS, escolha `7) Open Linux Shell` no25.10.8 e confirme o prompt root. O primeiro boot pode levar alguns minutos.

```bash
qm start 9020
./proxmox-templates.sh provision-truenas apply-network \
  --state /root/truenas-provision/9020/state.json \
  --apply --console-ready --enable-link --restricted-network
```

`--restricted-network` declara a condição operacional de gerência restrita; não implementa firewall por si só. `--enable-link` autoriza habilitar somente a NIC do clone registrada no estado. Nenhuma bridge, rota ou interface do host é modificada.

O guest valida versão, DMI/serial/MAC, machine-id, firstboot consumido, boot-pool ONLINE e ausência de marcadores de base. Descobre a interface pelo MAC, não por nome fixo. DHCP inicial sem aliases IPv4 persistidos é elegível para transição a estático; aliases IPv4 inesperados ou alterações de interface pendentes são recusados. IPv6 e atributos não solicitados são preservados.

A aplicação usa `interface.update`, `interface.save_network_config`, `interface.commit` com temporizador e `network.configuration.update`. Verifica configuração API, IP/CIDR runtime, rota default, nameservers e conexão TCP antes de `interface.checkin`; confere novamente após confirmação. Hostname/domínio/DNS são persistidos pelo middleware, não por edição de arquivos Linux. Configuração já exata retorna `no_op` sem mutação.

O rollback nativo cobre interfaces e gateway IPv4, **não DNS/hostname/domínio**. Em falha antes do check-in, o bootstrap tenta rollback de interface e compensação global explícita, registrando tentativa, confirmação da chamada e erros. Não promete restauração bem-sucedida se uma chamada falhar. O host desabilita o link somente do clone ao falhar a aplicação e preserva estado/auditorias; após check-in o snapshot nativo já foi encerrado.

## 4. Verificar após reboot

Faça reboot gracioso pelo shell do clone, aguarde o console e reabra o shell root. Não reinicie o nó PVE.

```bash
# No shell do clone:
systemctl reboot

# No host, depois do novo boot e do shell root aberto:
./proxmox-templates.sh provision-truenas verify-network \
  --state /root/truenas-provision/9020/state.json --console-ready
```

`verify-network` não reaplica rede nem habilita a NIC. Sucesso exige identidade, configuração nativa, runtime e TCP válidos. Uma segunda chamada `apply-network --apply --restricted-network --console-ready`, sobre configuração exata, deve produzir `no_op`; isso não significa um hook em todos os boots. Guarde as auditorias antes de remover a mídia auxiliar. A configuração nativa não depende da ISO em boots futuros.

Use `--serial-shell` nas chamadas subsequentes se o shell já estiver na serial. `--report /caminho/exclusivo.json` permite preservar cada auditoria. A saída serial usa nome fixo por modo/VMID: copie o log anterior antes de repetir uma fase, pois `--report` não muda o nome desse log.

## Evidências e limites

A saída do host é delimitada por `MANUS_PROVISION_BEGIN/END`. A do guest por `MANUS_BOOTSTRAP_BEGIN/END`, com modo, resultado, hash do manifesto, identidade, verificação, mudanças e rollback/compensação. Os resultados de sucesso do guest são `success_apply`, `no_op` e `verify_ok`. O host exige o hash esperado; códigos de retorno e marcadores incompletos não são sucesso. Audits JSON e saídas serial ficam no diretório privado de trabalho.

Testes locais:

```bash
python3 tests/test-truenas-bootstrap.py
python3 tests/test-truenas-provision.py
```

Os testes unitários/mocks não equivalem a homologação em PVE/TrueNAS. Os65 critérios históricos dos clones9015/9016 validaram identidade/boot, não esta configuração de rede. Este provisionador é personalizado e fixado em25.10.8/32GiB; não é generalização oficialmente suportada pelo TrueNAS e requer reteste para outros releases/upgrades. Administração individual, WebUI autenticada, DNS funcional completo, pools/dados/shares e NAS de produção têm validação própria.

### Teste real de 05/12/2026

Um novo full clone `9017`, criado a partir do template `9014` já convertido, concluiu preparação offline uma única vez, `success_apply` pelo middleware, segunda aplicação `no_op` com `changed=false` e reboot gracioso. Depois do reboot, `verify_ok` confirmou IP/CIDR, gateway, nameservers, configuração API, identidade e conexão TCP ao endpoint de validação, sem reaplicar rede. O hostname do kernel também correspondeu ao manifesto. O boot ID mudou; machine-id, hostid, pool GUID, UUID/MAC, fingerprints SSH/certificado e hash do seed persistiram. A origem continuou template/stopped e com configuração inalterada. HTTPS respondeu302 a uma consulta de transporte sem validação da cadeia TLS; não houve login nem criação de administrador.

Essa execução precisou de recuperações assistidas, todas preservadas: bridge herdada antes de personalizar, CDs incluídos automaticamente pelo PVE na ordem de boot, captura serial e basename da auditoria offline, além do formato sem aspas de `system.version`. As correções estão cobertas por regressões, mas **o caminho completo corrigido desde um novo clone ainda não foi reexecutado do início sem assistência**. Não apresentar o teste como provisionamento one-click homologado. A versão de `midclt` real retorna `TrueNAS-25.10.8` sem aspas; o adaptador aceita esse formato somente para a versão conhecida, sem relaxar os demais guards.

O teste integral seguinte, clone9018 sobre commit0b24cca, revelou que a anexação conjunta ainda não fixava o boot de forma confiável no PVE real: retornou `order=scsi0;ide3;ide2`. O guard recusou a preparação, deixando o alvo parado, link desconectado e sem qualquer boot/receita offline. Essa tentativa é uma **falha preservada**, não homologação aprovada nem recuperação limpa. A correção de comandos separados acima requer novo teste integral em outro clone pristine.
