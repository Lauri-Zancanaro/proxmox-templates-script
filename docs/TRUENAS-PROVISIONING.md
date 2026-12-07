# Provisionar um full clone TrueNAS CE 25.10.8

O comando `provision-truenas` coordena **full clone + preparação offline de identidade + bootstrap nativo por `midclt`**. Não instala Cloud-Init, não usa APT no appliance e não modifica a rede do host. O template de origem permanece desligado e sem primeiro boot do sistema instalado. A primeira versão é **assistida pelo console**: o operador abre o shell Linux da ISO e, depois, do sistema instalado. Anexar a ISO auxiliar não executa scripts sozinho.

Para informar os parâmetros pela **aba Cloud-Init do Proxmox**, sem montar o
pedido JSON abaixo, use o novo [fluxo de entrada NoCloud](TRUENAS-CLOUDINIT.md).
Ele lê a mídia real gerada pelo PVE, mantendo preparação offline e middleware
nativo. Não é instalação de Cloud-Init no TrueNAS. O caminho JSON existente
continua disponível; não misture etapas ou adapte estados manualmente.

## Pré-condições

Execute o provisionador como root **no nó PVE que hospeda o template**. Python3, `qm`, `pvesm` e `xorriso` ou `genisoimage` devem estar disponíveis; o script não instala dependências. A origem deve ser template TrueNAS pristine, OVMF/q35, com boot `scsi0` de32GiB + EFI e serial `MANUS-TN-<VMID>`, em um destes layouts: sem disco de dados ou com `scsi1` vazio de32GiB e serial `MANUS-TN-DATA-<VMID>`. Não use como origem um clone já inicializado e não repita a personalização offline em uma VM já bootada.

Antes de criar, confira quórum, saúde/capacidade atual do storage, bridge e disponibilidade do IP/VMID. `plan` **valida apenas o contrato e imprime ações**: não consulta PVE, Ceph ou conectividade. A pré-checagem do provisionador verifica origem, destino e checksum da ISO; não substitui a avaliação operacional de Ceph nem comprova IP livre. Ping sem resposta não garante ausência de conflito.

O link começa desconectado, com `onboot=0`, `firewall=1` e agente desabilitado. `firewall=1` sozinho não cria regras de isolamento: prepare gerência privada/restrita antes de habilitar a NIC. O bootstrap não cria administrador, senha comum, chave API, pool de dados ou compartilhamentos; quando `scsi1` existe, ele continua vazio e não é formatado.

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

O host verifica o SHA256 oficial fixado do release, cria full clone, gera UUID/MAC exclusivos, ajusta o serial do boot disk e, se a origem tiver `scsi1`, troca somente o serial desse disco para `MANUS-TN-DATA-<VMID>`, conservando as demais opções. A ISO oficial vai para `ide2`, a auxiliar para `ide3` e o boot fica exclusivamente em `ide2`, sem fallback para o SO. O estado fica em `state.json`0600, sob diretório0700, com lock. A ISO auxiliar tem label `TNPROV<VMID>`, manifesto completo, JSON de identidade com os três campos obrigatórios `vmid`, `product_uuid` e `bootdisk_serial`, mais `datadisk_serial` opcional, scripts e `SHA256SUMS`.

No PVE8.4.17/qemu-server8.4.5, anexar novos CDs pode sobrescrever `--boot` mesmo quando enviado na mesma chamada. Por isso a preparação exige o alvo parado, anexa somente as duas mídias esperadas, confere que nenhuma identidade/NIC/disco/opção mudou além desse append de boot transitório e define `order=ide2` em **comando separado**. Só registra `tools_attached` após read-back estrito e nova confirmação de `stopped`. O provisionador não inicia a VM no intervalo. Interrupção/falha nesse intervalo continua fail-closed; não editar `phase` nem iniciar o alvo parcial.

Falhas preservam a VM parcial e os arquivos para diagnóstico. O provisionador **não destrói nem sobrescreve VMs/ISOs existentes**. Não repita `prepare` para recuperar uma VM parcial; examine estado/evidências primeiro.

Há uma única recuperação explícita: `prepare --resume-cloned --apply`, com os mesmos argumentos, aceita um estado `failed` imediatamente após o full clone e **antes de qualquer preparação de identidade ou mídia**. Exige origem inalterada, alvo desligado com configuração exatamente igual ao snapshot registrado, serial/bridge ainda herdados, boot32GiB+EFI com ou sem `scsi1` vazio de32GiB e nenhum `ide2/ide3`. Não executa outro `qm clone`, não destrói recursos e não recupera fases offline/rede. Não use essa opção se a VM tiver sido iniciada; os guards offline posteriores continuam obrigatórios.

Essa recuperação requer que o snapshot do clone tenha sido registrado. Se o processo for interrompido entre uma alteração no PVE e a leitura/gravação do estado, não há reconciliação automática. Isso também vale para a remoção da ISO após a preparação offline. Preserve os arquivos e diagnostique o estado real; não altere livremente `phase` nem repita a receita de identidade para tentar destravar o fluxo.

## 2. Preparar identidade offline pelo shell da ISO

Inicie **somente o novo clone**, abra seu console VGA e aguarde a tela real da ISO. No release25.10.8, escolha `2) Shell` — ou `2 Shell` quando o diálogo real omitir o parêntese — e confira o prompt root. Não automatize menus sem observar a tela.

```bash
qm start 9020
./proxmox-templates.sh provision-truenas offline \
  --state /root/truenas-provision/9020/state.json \
  --apply --console-ready
```

`--console-ready` declara que o shell root está aberto; não é uma aprovação de mudanças pelo Manus. O provisionador redireciona o shell para a serial, confirma um nonce sem falso positivo de eco, monta a ISO auxiliar read-only, valida hashes e executa a receita offline v4 (compatível com um disco ou dois discos com dados vazios; a v3 foi usada nas homologações históricas). Captura auditoria e saída antes de desligar graciosamente a ISO. Depois de confirmar `stopped`, retira apenas `ide2`, define boot `scsi0` e registra `identity_prepared`. Não inicia automaticamente o SO.

Se o VGA estiver ilegível, a ISO oferece a entrada GRUB `Start TrueNAS SCALE Installation (115200 baud)`. Pause o temporizador antes de selecionar a entrada, leia o menu real pela serial e abra `2) Shell` ou `2 Shell`, conforme a forma exibida. Se necessário, Ctrl-L redesenha o menu sem escolher uma opção. Depois de observar o prompt root na serial, acrescente **`--serial-shell`** a `offline`, `apply-network` ou `verify-network`: o handshake usa a serial já aberta e não injeta teclado no VGA. A flag não abre o shell nem substitui a observação do prompt. Ela também é útil para chamadas subsequentes enquanto o shell permanece redirecionado à serial.

Uma falha após mudanças de identidade **não é reversível por repetir o script**. Preserve o diagnóstico; use um novo clone pristine se for necessário recomeçar. Os guards da receita e da fase impedem reaplicação inadvertida. O provisionamento e a identidade inicial exigem `scsi0`/`scsi1` de32GiB; resize externo durante qualquer fase protegida invalida guards e estado.

## 3. Aplicar rede no sistema instalado

Inicie novamente o clone e aguarde o primeiro boot/middleware. Abra o menu de console do TrueNAS, escolha `7) Open Linux Shell` no25.10.8 e confirme o prompt root. O primeiro boot pode levar alguns minutos.

```bash
qm start 9020
./proxmox-templates.sh provision-truenas apply-network \
  --state /root/truenas-provision/9020/state.json \
  --apply --console-ready --enable-link --restricted-network
```

`--restricted-network` declara a condição operacional de gerência restrita; não implementa firewall por si só. `--enable-link` autoriza habilitar somente a NIC do clone registrada no estado. Nenhuma bridge, rota ou interface do host é modificada.

O guest de rede valida versão, DMI/serial/MAC, machine-id, firstboot consumido, boot-pool ONLINE e ausência de marcadores de base. As sondagens do segundo disco vazio pertencem à preparação offline anterior, não ao bootstrap de rede: com `datadisk_serial`, a receita offline identifica dados pelo serial e exige 32 GiB, sem partições, assinatura, mount ou holders, sem importar, montar, formatar ou criar pool de dados. O bootstrap de rede descobre a interface pelo MAC, não por nome fixo. DHCP inicial sem aliases IPv4 persistidos é elegível para transição a estático; aliases IPv4 inesperados ou alterações de interface pendentes são recusados. IPv6 e atributos não solicitados são preservados.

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

## Disco de dados vazio da base `9014` e sequência posterior

O módulo original `truenas-templates.sh` continua instalando somente a base
TrueNAS com boot + EFI; ele não deve ser alterado para criar ou configurar
dados. O utilitário separado `scripts/truenas-template-data-disk.py` existe
somente para a operação host autorizada da base `9014`, no cluster
`DEFENSYS-DC` e no nó `pve-eqx-sp4-02`. Ele aceita `--apply` ou `--verify` e
não executa boot guest, clone, pool, filesystem, mount, formatação ou resize.

Leia o help sem executar nenhuma operação PVE. Para conferir o estado atual da
operação de 06/12/2026, rode no nó autorizado:

```bash
python3 scripts/truenas-template-data-disk.py --help
python3 scripts/truenas-template-data-disk.py \
  --vmid 9014 --storage cephfs-lvm --verify
```

O `--verify` não altera discos nem configuração PVE: confere o layout e retorna
`verify_ok` quando o `scsi1` esperado está presente, recusando a ausência.
Pode criar o diretório privado de trabalho e seu arquivo de lock no host.
A prova de disco vazio por `rbd du`/`rbd diff` foi coletada separadamente na
operação de 06/12; `--verify` sozinho não inspeciona objetos ou assinaturas RBD.
O `--apply` exige o SHA256 exato da
configuração original antes da alocação, além dos guards de root, nó, cluster,
quórum, VM `stopped`, template TrueNAS pristine, boot `scsi0` + EFI, rede
isolada, storage RBD ativo e pool `vm-data-simple`:

```bash
CONFIG_SHA="$(sha256sum /etc/pve/qemu-server/9014.conf | awk '{print $1}')"
python3 scripts/truenas-template-data-disk.py \
  --vmid 9014 --storage cephfs-lvm \
  --expected-config-sha "$CONFIG_SHA" --apply
```

Quando necessário, essa operação acrescenta somente `scsi1` vazio de 32 GiB,
serial `MANUS-TN-DATA-9014`, opções de disco aprovadas e o volume
`cephfs-lvm:base-9014-disk-2`, preservando `scsi0`, EFI, boot, descrição e o
estado `stopped`/`template`. Se o disco já existe, o utilitário é idempotente
e retorna `no_op` em vez de alocar outro. Esses guards são deliberadamente
específicos de `DEFENSYS-DC`/`pve-eqx-sp4-02` e RBD `vm-data-simple`; não use o
comando em outros clusters ou storages.

Com a base de dois discos, o full clone recebe o serial de dados
`MANUS-TN-DATA-<VMID>` e a identidade offline inclui `datadisk_serial`; o
provisionador e `truenas-personalize-offline.sh` continuam exigindo 32 GiB e
apenas inspecionam o disco vazio. Conclua todo o provisionamento do clone
(`prepare`, `offline`, rede e verificações/etapas administrativas aplicáveis)
antes de qualquer mudança externa. Só depois se pode ampliar `scsi1` segundo o
contrato operacional, ainda sem tamanho final definido; somente depois dessa
ampliação se poderá tratar da configuração de pool/dados. Resize durante as
fases ou antes da identidade inicial invalida guards e `state.json`. Este guia
não autoriza tamanho arbitrário, não afirma resize homologado e não publica
receita de pool/dados fora do contrato versionado.
Após um resize autorizado, não reutilize verificadores host baseados no snapshot
antigo de configuração: uma integração/reconciliação de estado pós-resize ainda
precisa ser implementada e testada. Não edite o estado para contornar os guards.

## Evidências e limites

A saída do host é delimitada por `MANUS_PROVISION_BEGIN/END`. A do guest por `MANUS_BOOTSTRAP_BEGIN/END`, com modo, resultado, hash do manifesto, identidade, verificação, mudanças e rollback/compensação. Os resultados de sucesso do guest são `success_apply`, `no_op` e `verify_ok`. O host exige o hash esperado; códigos de retorno e marcadores incompletos não são sucesso. Audits JSON e saídas serial ficam no diretório privado de trabalho.

Testes locais:

```bash
python3 tests/test-truenas-bootstrap.py
python3 tests/test-truenas-provision.py
python3 tests/test-truenas-template-data-disk.py
bash tests/test-truenas-offline.sh
```

O novo teste de guards do disco de dados tem 14 métodos; `test-truenas-provision.py`
tem 34 testes host-local. O workflow de comportamento do CI executa ambos,
`test-truenas-offline.sh` e a compilação do novo utilitário. Testes unitários,
mocks e CI não equivalem a homologação em PVE/TrueNAS. Os65 critérios
históricos dos clones9015/9016 validaram identidade/boot, não esta configuração
de rede nem um fluxo E2E de dois discos. Este provisionador é personalizado e
fixado em25.10.8/32GiB; não é generalização oficialmente suportada pelo
TrueNAS e requer reteste para outros releases/upgrades. Administração
individual, WebUI autenticada, DNS funcional completo, pools/dados/shares e
NAS de produção têm validação própria.

### Histórico do teste real anterior — clone 9017

O full clone `9017`, criado a partir do template `9014` já convertido e com a
fonte histórica de boot + EFI em um único disco, concluiu preparação offline
uma única vez, `success_apply` pelo middleware, segunda aplicação `no_op` com
`changed=false` e reboot gracioso. Depois do reboot, `verify_ok` confirmou
IP/CIDR, gateway, nameservers, configuração API, identidade e conexão TCP ao
endpoint de validação, sem reaplicar rede. O hostname do kernel também
correspondeu ao manifesto. O boot ID mudou; machine-id, hostid, pool GUID,
UUID/MAC, fingerprints SSH/certificado e hash do seed persistiram. A origem
continuou template/stopped e com configuração inalterada. HTTPS respondeu302 a
uma consulta de transporte sem validação da cadeia TLS; não houve login nem
criação de administrador.

Essa execução de `9017` exigiu recuperações assistidas, todas preservadas: bridge herdada antes de personalizar, CDs incluídos automaticamente pelo PVE na ordem de boot, captura serial e basename da auditoria offline, além do formato sem aspas de `system.version`. Naquele registro, **o caminho completo corrigido desde um novo clone ainda não havia sido reexecutado do início**; a repetição integral comprovada passou a ser a de `9019` abaixo. Não reclassificar o histórico de `9017` como execução one-click ou unattended. A versão de `midclt` real retorna `TrueNAS-25.10.8` sem aspas; o adaptador aceita esse formato somente para a versão conhecida, sem relaxar os demais guards.

### Teste real de 05/12/2026 — clone 9019

No código congelado em `ef606e948505406450e2f2dc6b754f1713799970` (`CI47499830238` concluído com sucesso), o full clone pristine `9019`, criado a partir do template `9014` na configuração histórica de boot + EFI em um único disco, concluiu `prepare` sem recuperação e executou a preparação offline uma única vez: `offline_success`/`identity_prepared`, RC0. O shutdown da ISO, a desanexação de `ide2` e a definição do boot final `scsi0` ocorreram automaticamente. O primeiro boot foi isolado; a aplicação de rede retornou `success_apply`/`changed=true`, a segunda aplicação retornou `no_op`/`changed=false`, o reboot foi gracioso via `systemd-run` e a verificação pós-reboot retornou `verify_ok` read-only/`changed=false`.

Os 18/18 checks de identidade, mudança do boot ID, persistência de hostname/kernel/rede/TCP e manutenção foram aprovados; o boot ID mudou como esperado e os valores persistentes conferiram. A verificação final encontrou zero unidades em `systemctl --failed`, `middlewared` e `nmbd` ativos, `console-setup` bem-sucedido e `ipa-epn.timer` inativo com resultado sucesso e serviço masked; não houve mask/unmask nem correção. `curl -k` recebeu HTTP 302 somente como teste de transporte, sem login e sem validação da cadeia TLS. A origem `9014` permaneceu template/stopped/pristine e com configuração igual; os estados históricos de `9017` e `9018` também não foram alterados.

A intervenção de console continua planejada e assistida, não fully unattended nem one-click: o operador seleciona `2) Shell`/`2 Shell` na ISO e `7) Open Linux Shell` no sistema instalado. O observador auxiliar expirou aos 150 s por procurar `2) Shell` enquanto o diálogo real exibia `2 Shell`; Ctrl-L apenas redesenhou o menu, sem restart, recuperação de estado, mudança de configuração ou recuperação de fase. No final, após os 18 checks aprovados, um script auxiliar encerrou RC1 porque comparou `CommandRunner.strip()` com o snapshot bruto que preservava newline; o diagnóstico read-only, incluindo comparação na mesma forma com `subprocess.check_output`, comprovou igualdade bruta exata. O log RC1 foi preservado, o fechamento foi RC0 e não houve edição de state, reexecução de verify/offline ou reboot adicional.

O teste integral anterior, `9018` sobre o commit `0b24cca`, continua uma **falha segura preservada**: a anexação conjunta sobrescreveu o boot no PVE8.4.17/qemu-server8.4.5, o guard recusou a preparação e o alvo ficou parado, isolado e sem boot/receita offline. A frase histórica de que a correção de comandos separados “requer novo teste integral em outro clone pristine” foi satisfeita pela repetição `9019`; isso não transforma `9018` em recuperação limpa ou homologação. Não houve recuperação de phase/config/identidade/receita em `9019`.

O resultado comprovado não homologa criação de administrador, WebUI autenticada,
pools/dados/shares, resolução DNS end-to-end, upgrades, PVE9 ou NAS de
produção; também não introduz Cloud-Init, APT, alteração de rede do host, Ceph
ou HA. Não é homologação E2E de dois discos: a fonte desses testes históricos
era de um disco. As limitações e a necessidade de reteste para outros
releases/upgrades permanecem.

## 5. Administrador individual pelo middleware nativo

A etapa administrativa é uma CLI separada, `scripts/truenas-provision-admin.py`. Ela usa o `state.json` já em `network_applied`, confere a configuração exata do clone e não executa `qm set`, bootstrap de rede ou preparação offline. O template continua sem administrador predefinido. Esta implementação está fixada no TrueNAS CE25.10.8 e no primeiro administrador **`truenas_admin`**, com senha escolhida pelo operador. A entrada NoCloud também oferece senha inicial comum configurada uma vez em arquivo privado, conforme o [novo guia](TRUENAS-CLOUDINIT.md). Não permite nome arbitrário, reset de senha ou substituição de administrador inesperado.

Execute no nó PVE como root, com o shell root do clone **já observado na serial**. O fluxo de rede redireciona o shell para essa serial; `--serial-shell` não abre um shell nem deve ser usado para adivinhar menus. Após um reboot, escolha **Open Linux Shell** no menu realmente observado: no25.10.8 sem administrador era a opção7; depois do cadastro o menu mudou e passou à **opção8**. Redirecione a shell root à serial antes de chamar a CLI administrativa. Ela exige `--console-ready --serial-shell` e não injeta senhas pelo teclado VGA.

Na homologação administrativa de06/12, a shell mantida com terminal controlador `tty1`, embora stdin/stdout apontassem para `ttyS0`, deixou de responder após cleanup. A preparação assistida corrigida abaixo foi executada somente no prompt root observado do clone; ela atribui `ttyS0` como terminal controlador. Não enviá-la às cegas ao menu, à WebUI ou a um console já redirecionado:

```bash
stty -F /dev/ttyS0 sane 115200 -echo -ixon -ixoff
exec setsid --wait --ctty bash -i </dev/ttyS0 >/dev/ttyS0 2>&1
```

O cleanup administrativo preserva/restaura apenas o bit ECHO capturado e espera um ACK fragmentado antes de fechar a conexão. Não reaplica o estado completo de `stty -g`, baud ou flags de entrada. A recuperação de uma shell sem handshake continua uma operação assistida, não uma nova aplicação administrativa nem justificativa para reboot/reset.

O plano não lê senha nem alcança o guest:

```bash
python3 scripts/truenas-provision-admin.py \
  --state /root/truenas-provision/9020/state.json --operation apply
```

Na primeira aplicação desta CLI, a entrada é um JSON de uma linha, exatamente `{"password":"..."}`, terminado por LF. Nunca passe a senha em argv, variável de comando, manifesto/ISO, Git ou relatório. Este exemplo coleta pelo terminal sem eco e envia o JSON diretamente ao stdin do provisionador; não imprime a senha no terminal. Para entrada interativa sem montar esse JSON ou para senha provisória comum, use a CLI administrativa NoCloud do novo guia:

```bash
set -o pipefail
python3 -c 'import getpass,json,sys; p=getpass.getpass("Senha exclusiva do clone: "); sys.stdout.write(json.dumps({"password":p})+"\n")' | \
python3 scripts/truenas-provision-admin.py \
  --state /root/truenas-provision/9020/state.json --operation apply \
  --apply --console-ready --serial-shell --password-stdin \
  --report /root/truenas-provision/9020/admin-primeira-aplicacao.json
```

O host entrega apenas código e manifesto não secreto em `/run/truenas-admin-<VMID>`. O guest valida identidade, rede, versão, conta/root/SSH e o contrato instalado de `user.setup_local_administrator`. Só depois sinaliza o recebimento seguro da senha, com o eco desabilitado. As chamadas sensíveis usam `truenas_api_client.Client.call` em memória, não `midclt` com senha na linha de comando. O método nativo recebe `truenas_admin`, senha e `options={}`; não editar banco SQLite, usar `useradd` ou scripts Ubuntu no appliance.

O cadastro é seguido de leitura de conta/FULL_ADMIN, preservação de rede/identidade/root e SSH, login `auth.login_ex`, identificação por `auth.me` e logout num cliente WSS loopback novo. O marcador JSONRPC nativo `privilege.roles={"$set":[...]}` e o set Python já decodificado pelo cliente são validados estritamente; acesso à WebUI sozinho não equivale a FULL_ADMIN. O transporte WSS loopback usa `verify_ssl=False` para o certificado local inicial, sem comprovar cadeia TLS confiável. A senha de root e o serviço SSH permanecem desabilitados; os privilégios administrativos nativos da conta são preservados.

### Recibo, repetição e falha após cadastro

O recibo **`admin-state.json`** é separado do estado original e tem permissão0600. Não é um arquivo de credenciais. O host não grava saída serial bruta dessa etapa e exporta somente campos permitidos nos relatórios. Falhas de autenticação têm códigos estáticos de etapa, sem senha, token, exceção bruta ou resposta completa de login. `--report` não pode sobrescrever `state.json` nem o recibo.

Com recibo `configured`, a repetição consulta realmente o guest, exige a mesma conta/identidade e retorna `no_op`, `changed=false`, `admin_changed=false`. Não lê senha, não autentica de novo nem executa setup; por isso `authenticated=false` nesse relatório é deliberado e não contradiz a autenticação comprovada por uma chamada `verify` separada:

```bash
python3 scripts/truenas-provision-admin.py \
  --state /root/truenas-provision/9020/state.json --operation apply \
  --apply --console-ready --serial-shell \
  --report /root/truenas-provision/9020/admin-no-op.json
```

Uma falha de transporte após o comando pode ocorrer depois de criar a conta. Recibos `attempted`/`ambiguous` bloqueiam novo `apply`: preservar recibo/relatórios, não repetir cadastro, resetar senha ou editar estado para forçar continuação. Se o recibo contém o ID aprovado da conta criada, **`verify`** pode recuperar a validação com a senha original. Ela não modifica a conta nem a rede e só promove o recibo a `configured` quando todos os checks passam. Um recibo sem ID confiável exige diagnóstico explícito; não inventar um ID nem inferir senha errada apenas por erro genérico.

Para verificar, substitua `--operation apply --apply` do exemplo de entrada segura por `--operation verify` e escolha outro relatório. Depois de reboot gracioso somente do clone e shell serial novamente observado, repita essa verificação. Conserve os relatórios anteriores com nomes distintos. Os resultados `no_op` e toda verificação exigem flags de mudança falsas; a identidade esperada não pode ser substituída por um ID retornado numa resposta inválida.

### Testes administrativos locais

```bash
python3 tests/test-truenas-admin.py
python3 tests/test-truenas-provision-admin.py
```

Esses testes exercitam contrato, senha/eco, protocolo fragmentado, recibos, recusas e privilégio. São testes locais, não prova de login WebUI nem persistência em uma instância real. O fluxo permanece assistido por console e deve ser retestado em novo clone para mudanças de versão. Pool de dados, compartilhamentos, ACLs, backup/restore, TLS confiável e2FA continuam etapas próprias, não são configurados pelo cadastro administrativo.

### Resultado administrativo real — clone9019, 06/12/2026

O cadastro nativo foi chamado uma única vez e criou `truenas_admin`, user_id70/uid950, com senha exclusiva. A primeira execução terminou em pós-falha na leitura de privilégios autenticados, não por senha inválida. `auth.login_ex` retornava SUCCESS e `auth.me` identificava a conta; o cliente instalado decodifica o marcador JSONRPC `$set` em `set` Python. O parser foi corrigido para listas, sets/frozensets e o marcador estritamente validado, sempre exigindo FULL_ADMIN. O cadastro não foi repetido e a senha não foi redefinida.

Após um único reboot gracioso via API nativa `system.reboot`, a verificação recuperou o recibo para `configured`, com sete checks aprovados; o Dashboard foi aberto com a senha original. O primeiro no-op pós-reboot falhou antes do comando guest por handshake da serial. O diagnóstico confirmou a shell root ainda viva; a recuperação liberou somente a shell fixada por PID/identidade/TTY/descritores e sem filhos, usando SIGHUP, não um serviço ou reboot. Depois da preparação assistida acima e do cleanup seletivo de ECHO com ACK, `apply` sem entrada de senha retornou `no_op`, `changed=false`, `admin_changed=false`, mesma conta70. Uma nova chamada `verify` com a senha original e o snapshot seguinte passaram, demonstrando reutilização da serial após cleanup.

Nove grupos de comparação pós-reboot passaram: contas, hashes públicos de identidade, interface, configuração global de rede, GUID do boot-pool, SSH, mudança esperada do boot ID, estado original e configuração da origem. A origem9014 permaneceu template/stopped/pristine; o clone9019 permaneceu running/IP172.16.46.162, root com senha desabilitada e SSH parado/desabilitado. O console foi devolvido ao menu. Na política nativa observada, truenas_admin tem `sudo_commands=["ALL"]` e `sudo_commands_nopasswd=[]`; a shell WebUI inicia como administrador, não root.

Os 32 testes guestadmin e15 hostadmin, com teste funcional PTY de ECHO on/off e preservação de outras flags, passaram junto às regressões existentes. Os hashes dos quatro scripts efetivamente enviados ao PVE foram comparados com os locais. Este resultado homologa a etapa administrativa assistida no25.10.8, não um fluxo one-click/unattended desde um novo clone, upgrades ou NAS de produção. As falhas iniciais e recuperações permanecem registradas, separadas da homologação de rede de05/12.
