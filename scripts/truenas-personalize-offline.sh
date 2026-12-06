#!/usr/bin/env bash
# Experimental TrueNAS SCALE 25.10.8 offline clone identity preparation.
# Run from the installer/rescue ISO, never from a configured TrueNAS boot.
set -Eeuo pipefail
IFS=$'\n\t'
umask 077

ORIGINAL_ARGS=("$@")
readonly SCRIPT_VERSION="2026-12-06.offline-clone.v4"
readonly POOL_NAME="boot-pool"
readonly EXPECTED_ROOT_DS="boot-pool/ROOT/25.10.8"
readonly EXPECTED_FACTORY_DB_SHA256="744f2b2766d4175c721641319b20cd5fc683d3f37c4299eee0c3801c5e1ef376"
readonly EXPECTED_DISK_BYTES=$((32 * 1024 * 1024 * 1024))
readonly EFI_PARTTYPE="c12a7328-f81f-11d2-ba4b-00a0c93ec93b"
readonly ZFS_PARTTYPE="6a898cc3-1dd2-11b2-99a6-080020736631"

INPUT_PATH=""
AUDIT_PATH="/run/truenas-offline-clone-audit.json"
STAGE_ARG=""
APPLY=0
VALIDATE_INPUT_ONLY=0
NO_AUDIT=0

VMID=""
PRODUCT_UUID=""
BOOT_SERIAL=""
DATADISK_SERIAL=""
BOOT_DEV=""
BOOT_DISK_NAME=""
DATA_DEV=""
DATA_DISK_NAME=""
BOOT_POOL_PARTITION=""
ESP_DEV=""
IMPORT_DIR=""
IMPORT_LINK=""
ROOT_DS=""
GRUB_DS=""
OLD_POOL_GUID=""
NEW_POOL_GUID=""
OLD_HOSTID_SHA256=""
NEW_HOSTID_SHA256=""
OLD_MACHINE_ID_SHA256=""
NEW_MACHINE_ID_SHA256=""
MACHINE_ID_MODE="empty_for_systemd_firstboot"
ACTION="argument_validation"
ERROR_MSG=""
IMPORTED=0
STAGE=""
RBIND_DEV=0
CONF_JSON_BACKUP=""
CONF_JSON_PATH=""
CONF_JSON_MODE=""
CONF_DS_READONLY=""
CONF_TEMP_RW=0
FACTORY_DB_SHA256_BEFORE=""
LEGACY_DEFAULT_GUARD=0
DB_MUTATION_SQL_USED=0
DB_MUTATION_EXPECTED_FACTORY_SHA256=""
DB_MUTATION_FIELD_REMOVED=""

# Datasets and mountpoints copied literally from truenas_install/fhs.py in TS-25.10.8.
FHS_NAMES=(
  "audit" "conf" "data" "mnt" "etc" "home" "opt" "root" "usr" "var"
  "var/ca-certificates" "var/lib" "var/lib/incus" "var/log" "var/log/journal"
)
FHS_MOUNTPOINTS=(
  "/audit" "/conf" "/data" "/mnt" "/etc" "/home" "/opt" "/root" "/usr" "/var"
  "/var/local/ca-certificates" "/var/lib" "/var/lib/incus" "/var/log" "/var/log/journal"
)

# Mounts are removed in reverse order. RO_CHANGES are restored before pool export.
declare -a MOUNTS=()
declare -a RO_DATASETS=()
declare -a RO_VALUES=()

usage() {
  cat <<'EOF'
Uso:
  personalize-clone-offline.sh --input /run/clone-identity.json --apply [--audit /run/audit.json]
  personalize-clone-offline.sh --input /run/clone-identity.json --validate-input

O arquivo de entrada aceita exatamente:
  {"vmid":9015,"product_uuid":"<DMI product_uuid>","bootdisk_serial":"MANUS-TN-9015"}
ou, para o template com disco de dados vazio:
  {"vmid":9015,"product_uuid":"<DMI product_uuid>","bootdisk_serial":"MANUS-TN-9015","datadisk_serial":"MANUS-TN-DATA-9015"}

--apply exige root, ISO/rescue offline, exatamente um disco TYPE=disk de 32 GiB
sem datadisk_serial, ou exatamente dois discos TYPE=disk de 32 GiB com datadisk_serial,
  boot-pool não importado, sentinel data/first-boot e banco factory pristine;
  o único ssh_privatekey legado aceito é o default cifrado do release/hash fixado.
Não há --force: qualquer imagem ambígua/configurada aborta.
EOF
}

die() {
  ERROR_MSG="$*"
  printf 'FATAL: %s\n' "$ERROR_MSG" >&2
  exit 1
}

# shellcheck disable=SC2317
on_exit() {
  local rc=$?
  local cleanup_failed=0
  local cleanup_error=""
  set +e

  cleanup_fail() {
    cleanup_failed=1
    if [[ -n "$cleanup_error" ]]; then
      cleanup_error+="; "
    fi
    cleanup_error+="$1"
  }

  # If initrd failed while conf was temporarily writable, restore its state
  # before attempting any other cleanup.  Never leave conf writable.
  if [[ "$CONF_TEMP_RW" == 1 ]]; then
    if [[ -n "$CONF_JSON_BACKUP" && -f "$CONF_JSON_BACKUP" && -n "$CONF_JSON_PATH" ]]; then
      if ! cp -- "$CONF_JSON_BACKUP" "$CONF_JSON_PATH"; then
        cleanup_fail "não foi possível restaurar $CONF_JSON_PATH"
      elif [[ -n "$CONF_JSON_MODE" ]]; then
        chmod -- "$CONF_JSON_MODE" "$CONF_JSON_PATH" || cleanup_fail "não foi possível restaurar modo de $CONF_JSON_PATH"
      fi
    fi
    if [[ -n "$STAGE" && -d "$STAGE/conf" ]]; then
      mount -o remount,ro "$STAGE/conf" >/dev/null 2>&1 || cleanup_fail "não foi possível remontar conf como somente leitura"
    fi
    if [[ -n "$ROOT_DS" && -n "$CONF_DS_READONLY" ]]; then
      zfs set "readonly=$CONF_DS_READONLY" "$ROOT_DS/conf" >/dev/null 2>&1 || cleanup_fail "não foi possível restaurar readonly de $ROOT_DS/conf"
    fi
    CONF_TEMP_RW=0
  fi

  # Restore dataset properties before unmount/export. Do not hide the original error.
  local i
  for ((i=${#RO_DATASETS[@]}-1; i>=0; i--)); do
    if ! zfs set "readonly=${RO_VALUES[$i]}" "${RO_DATASETS[$i]}" >/dev/null 2>&1; then
      cleanup_fail "não foi possível restaurar readonly de ${RO_DATASETS[$i]}"
    fi
  done
  for ((i=${#MOUNTS[@]}-1; i>=0; i--)); do
    if mountpoint -q "${MOUNTS[$i]}" 2>/dev/null; then
      if [[ "$RBIND_DEV" == 1 && "${MOUNTS[$i]}" == "$STAGE/dev" ]]; then
        # /dev was attached with --rbind and includes nested mounts such as pts;
        # unmount that tree explicitly and recursively before removing its parent.
        if ! umount --recursive -- "${MOUNTS[$i]}" >/dev/null 2>&1; then
          umount --lazy --recursive -- "${MOUNTS[$i]}" >/dev/null 2>&1 || cleanup_fail "não foi possível desmontar recursivamente ${MOUNTS[$i]}"
        fi
      else
        if ! umount -- "${MOUNTS[$i]}" >/dev/null 2>&1; then
          umount --lazy -- "${MOUNTS[$i]}" >/dev/null 2>&1 || cleanup_fail "não foi possível desmontar ${MOUNTS[$i]}"
        fi
      fi
      mountpoint -q "${MOUNTS[$i]}" 2>/dev/null && cleanup_fail "mountpoint ainda ativo: ${MOUNTS[$i]}"
    fi
  done
  if [[ "$IMPORTED" == 1 ]]; then
    if ! zpool export "$POOL_NAME" >/dev/null 2>&1; then
      cleanup_fail "não foi possível exportar $POOL_NAME"
    elif zpool list -H -o name 2>/dev/null | grep -Fxq "$POOL_NAME"; then
      cleanup_fail "$POOL_NAME ainda aparece importado após export"
    fi
  fi

  # Remove only the link created by this invocation.  rmdir alone cannot clean
  # an import directory that still contains its own symlink.
  if [[ -n "$IMPORT_LINK" && -L "$IMPORT_LINK" ]]; then
    rm -f -- "$IMPORT_LINK" || cleanup_fail "não foi possível remover link de importação $IMPORT_LINK"
  fi
  if [[ -n "$IMPORT_DIR" && -d "$IMPORT_DIR" ]]; then
    rmdir -- "$IMPORT_DIR" || cleanup_fail "não foi possível remover diretório de importação $IMPORT_DIR"
  fi
  if [[ -n "$CONF_JSON_BACKUP" && -e "$CONF_JSON_BACKUP" ]]; then
    rm -f -- "$CONF_JSON_BACKUP" || cleanup_fail "não foi possível remover backup temporário de conf"
  fi

  # The stage is ours and was created only after a non-existence check.  Remove
  # it only when every tracked mount was confirmed gone; on failure preserve it
  # for console diagnosis instead of risking deletion below a live mount.
  if [[ "$cleanup_failed" == 0 && "$rc" == 0 && -n "$STAGE" && -d "$STAGE" ]]; then
    rm -rf -- "$STAGE" || cleanup_fail "não foi possível remover stage $STAGE"
  fi

  if [[ "$cleanup_failed" == 1 ]]; then
    if [[ -n "$ERROR_MSG" ]]; then
      ERROR_MSG+="; "
    fi
    ERROR_MSG+="falha na limpeza: $cleanup_error"
    if [[ "$rc" == 0 ]]; then
      rc=1
      ACTION="cleanup"
    fi
  fi
  if [[ "$NO_AUDIT" == 0 ]]; then
    emit_audit "$rc"
  fi
  exit "$rc"
}

# shellcheck disable=SC2317
emit_audit() {
  local status="${1:-1}"
  local parent
  parent="$(dirname -- "$AUDIT_PATH")"
  [[ -d "$parent" ]] || return 0
  AUDIT_STATUS="$status" \
  AUDIT_VERSION="$SCRIPT_VERSION" \
  AUDIT_VMID="$VMID" \
  AUDIT_PRODUCT_UUID="$PRODUCT_UUID" \
  AUDIT_BOOT_SERIAL="$BOOT_SERIAL" \
  AUDIT_DATA_SERIAL="$DATADISK_SERIAL" \
  AUDIT_BOOT_DEV="$BOOT_DEV" \
  AUDIT_DATA_DEV="$DATA_DEV" \
  AUDIT_ESP_DEV="$ESP_DEV" \
  AUDIT_ROOT_DS="$ROOT_DS" \
  AUDIT_OLD_POOL_GUID="$OLD_POOL_GUID" \
  AUDIT_NEW_POOL_GUID="$NEW_POOL_GUID" \
  AUDIT_OLD_HOSTID_SHA256="$OLD_HOSTID_SHA256" \
  AUDIT_NEW_HOSTID_SHA256="$NEW_HOSTID_SHA256" \
  AUDIT_OLD_MACHINE_ID_SHA256="$OLD_MACHINE_ID_SHA256" \
  AUDIT_NEW_MACHINE_ID_SHA256="$NEW_MACHINE_ID_SHA256" \
  AUDIT_MACHINE_ID_MODE="$MACHINE_ID_MODE" \
  AUDIT_ACTION="$ACTION" \
  AUDIT_ERROR="$ERROR_MSG" \
  AUDIT_IMPORTED="$IMPORTED" \
  AUDIT_STAGE="$STAGE" \
  AUDIT_DB_MUTATION_SQL_USED="$DB_MUTATION_SQL_USED" \
  AUDIT_DB_MUTATION_EXPECTED_FACTORY_SHA256="$DB_MUTATION_EXPECTED_FACTORY_SHA256" \
  AUDIT_DB_MUTATION_FIELD_REMOVED="$DB_MUTATION_FIELD_REMOVED" \
  python3 - "$AUDIT_PATH" <<'PY'
import datetime as dt
import json
import os
import pathlib
import tempfile
import sys

path = pathlib.Path(sys.argv[1])
def val(name):
    value = os.environ.get(name, "")
    return value if value != "" else None

def integer_or_none(name):
    value = os.environ.get(name, "")
    try:
        return int(value) if value else None
    except ValueError:
        return None

record = {
    "schema": "truenas-offline-clone-audit/v1",
    "script_version": val("AUDIT_VERSION"),
    "utc": dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat(),
    "result": "success" if os.environ.get("AUDIT_STATUS") == "0" else "failed",
    "exit_status": integer_or_none("AUDIT_STATUS"),
    "phase": val("AUDIT_ACTION"),
    "error": val("AUDIT_ERROR"),
    "input_identity": {
        "vmid": integer_or_none("AUDIT_VMID"),
        "product_uuid": val("AUDIT_PRODUCT_UUID"),
        "bootdisk_serial": val("AUDIT_BOOT_SERIAL"),
        "datadisk_serial": val("AUDIT_DATA_SERIAL"),
    },
    "device_scope": {
        "pool": "boot-pool",
        "boot_device": val("AUDIT_BOOT_DEV"),
        "data_device": val("AUDIT_DATA_DEV"),
        "efi_partition": val("AUDIT_ESP_DEV"),
        "root_dataset": val("AUDIT_ROOT_DS"),
        "imported_by_this_run": os.environ.get("AUDIT_IMPORTED") == "1",
    },
    "identity_evidence": {
        "old_pool_guid": val("AUDIT_OLD_POOL_GUID"),
        "new_pool_guid": val("AUDIT_NEW_POOL_GUID"),
        "old_hostid_sha256": val("AUDIT_OLD_HOSTID_SHA256"),
        "new_hostid_sha256": val("AUDIT_NEW_HOSTID_SHA256"),
        "old_machine_id_sha256": val("AUDIT_OLD_MACHINE_ID_SHA256"),
        "new_machine_id_sha256": val("AUDIT_NEW_MACHINE_ID_SHA256"),
        "machine_id_mode": val("AUDIT_MACHINE_ID_MODE"),
    },
    "secrets_policy": {
        "private_keys_or_passwords_recorded": False,
        "database_mutation_sql_used": os.environ.get("AUDIT_DB_MUTATION_SQL_USED") == "1",
        "database_mutation_detail": {
            "expected_factory_sha256": val("AUDIT_DB_MUTATION_EXPECTED_FACTORY_SHA256"),
            "field_removed": val("AUDIT_DB_MUTATION_FIELD_REMOVED"),
        },
        "common_credentials_written": False,
        "ui_certificate_generated_offline": False,
        "ssh_host_keys_generated_offline": False,
    },
    "rollback_note": "@pristine snapshots remain the pre-customization reference; zpool reguid is not reversible by this script",
}

fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent), text=True)
os.close(fd)
os.chmod(tmp, 0o600)
try:
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(record, f, indent=2, sort_keys=True)
        f.write("\n")
    os.replace(tmp, path)
finally:
    try:
        os.unlink(tmp)
    except FileNotFoundError:
        pass
PY
}

trap on_exit EXIT

while [[ $# -gt 0 ]]; do
  case "$1" in
    --input)
      [[ $# -ge 2 ]] || die "--input requer arquivo"
      INPUT_PATH="$2"; shift 2 ;;
    --audit)
      [[ $# -ge 2 ]] || die "--audit requer caminho"
      AUDIT_PATH="$2"; shift 2 ;;
    --stage)
      [[ $# -ge 2 ]] || die "--stage requer caminho"
      STAGE_ARG="$2"; shift 2 ;;
    --apply)
      APPLY=1; shift ;;
    --validate-input)
      VALIDATE_INPUT_ONLY=1; shift ;;
    -h|--help)
      NO_AUDIT=1; usage; exit 0 ;;
    *)
      die "argumento desconhecido: $1" ;;
  esac
done

[[ -n "$INPUT_PATH" ]] || die "--input é obrigatório"
[[ "$APPLY" == 1 || "$VALIDATE_INPUT_ONLY" == 1 ]] || die "use --apply ou --validate-input"
[[ "$APPLY" == 0 || "$VALIDATE_INPUT_ONLY" == 0 ]] || die "--apply e --validate-input são mutuamente exclusivos"
[[ "$AUDIT_PATH" = /* ]] || die "--audit precisa ser caminho absoluto"
[[ -f "$INPUT_PATH" ]] || die "input não existe: $INPUT_PATH"

ACTION="argument_validation"
INPUT_FIELDS="$(python3 - "$INPUT_PATH" <<'PY'
import json
import re
import sys

path = sys.argv[1]
try:
    with open(path, encoding="utf-8") as f:
        obj = json.load(f)
except Exception as exc:
    raise SystemExit(f"JSON inválido: {exc}")

if not isinstance(obj, dict):
    raise SystemExit("input deve ser um objeto JSON")
required = {"vmid", "product_uuid", "bootdisk_serial"}
allowed = required | {"datadisk_serial"}
if not required <= set(obj) or set(obj) - allowed:
    raise SystemExit(f"input deve conter {sorted(required)} e somente datadisk_serial opcional; recebido {sorted(obj)}")

vmid = obj["vmid"]
if isinstance(vmid, bool) or not isinstance(vmid, int) or not (1 <= vmid <= 999999999):
    raise SystemExit("vmid deve ser inteiro entre 1 e 999999999")

product_uuid = obj["product_uuid"]
if not isinstance(product_uuid, str) or not re.fullmatch(r"[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}", product_uuid):
    raise SystemExit("product_uuid deve ser UUID SMBIOS hexadecimal canônico com hífens")
if product_uuid.lower() == "00000000-0000-0000-0000-000000000000":
    raise SystemExit("product_uuid não pode ser zero")

serial = obj["bootdisk_serial"]
expected_serial = f"MANUS-TN-{vmid}"
if not isinstance(serial, str) or serial != expected_serial:
    raise SystemExit(f"bootdisk_serial deve ser exatamente {expected_serial}")

datadisk_serial = obj.get("datadisk_serial")
if datadisk_serial is not None:
    expected_data_serial = f"MANUS-TN-DATA-{vmid}"
    if not isinstance(datadisk_serial, str) or datadisk_serial != expected_data_serial:
        raise SystemExit(f"datadisk_serial deve ser exatamente {expected_data_serial}")

# Tab-separated output is safe because all accepted fields exclude tabs/newlines.
print(f"{vmid}\t{product_uuid.lower()}\t{serial}\t{datadisk_serial or ''}")
PY
)" || die "input rejeitado"
IFS=$'\t' read -r VMID PRODUCT_UUID BOOT_SERIAL DATADISK_SERIAL <<< "$INPUT_FIELDS"
AUDIT_PATH="${AUDIT_PATH%.json}-${VMID}.json"

if [[ "$VALIDATE_INPUT_ONLY" == 1 ]]; then
  ACTION="input_validated_only"
  if [[ -n "$DATADISK_SERIAL" ]]; then
    printf '{"ok":true,"schema":"truenas-offline-clone-input/v1","vmid":%s,"product_uuid":"%s","bootdisk_serial":"%s","datadisk_serial":"%s"}\n' "$VMID" "$PRODUCT_UUID" "$BOOT_SERIAL" "$DATADISK_SERIAL"
  else
    printf '{"ok":true,"schema":"truenas-offline-clone-input/v1","vmid":%s,"product_uuid":"%s","bootdisk_serial":"%s"}\n' "$VMID" "$PRODUCT_UUID" "$BOOT_SERIAL"
  fi
  exit 0
fi

ACTION="preflight"
[[ "$EUID" -eq 0 ]] || die "--apply requer root"
for command_name in zpool zfs mount umount mountpoint lsblk udevadm wipefs findmnt sha256sum od chroot find python3; do
  command -v "$command_name" >/dev/null 2>&1 || die "comando ausente: $command_name"
done
python3 -c 'import sqlite3' >/dev/null 2>&1 || die "python3 sem módulo sqlite3"
[[ -r /sys/class/dmi/id/product_uuid ]] || die "DMI product_uuid não está disponível"
ACTUAL_PRODUCT_UUID="$(tr -d '[:space:]' < /sys/class/dmi/id/product_uuid | tr '[:upper:]' '[:lower:]')"
[[ "$ACTUAL_PRODUCT_UUID" == "$PRODUCT_UUID" ]] || die "product_uuid não confere com DMI (input=$PRODUCT_UUID atual=$ACTUAL_PRODUCT_UUID)"

# zpool help returns non-zero on some OpenZFS builds even when the operation is
# listed.  Do not let pipefail turn that expected probe into a false failure.
ZPOOL_HELP="$(zpool --help 2>&1 || true)"
grep -qw reguid <<< "$ZPOOL_HELP" || die "zpool reguid não é suportado por este ambiente; abortando"

get_disk_serial() {
  local dev="$1" props serial_short serial_full sys_serial
  props="$(udevadm info --query=property --name="$dev" 2>/dev/null || true)"
  serial_short="$(printf '%s\n' "$props" | awk -F= '$1 == "ID_SERIAL_SHORT" {print substr($0, index($0,"=")+1); exit}')"
  serial_full="$(printf '%s\n' "$props" | awk -F= '$1 == "ID_SERIAL" {print substr($0, index($0,"=")+1); exit}')"
  sys_serial="$(cat "/sys/class/block/$(basename -- "$dev")/device/serial" 2>/dev/null || true)"
  printf '%s\n' "$serial_short" "$serial_full" "$sys_serial" | awk 'NF {print; exit}'
}

# The ISO may expose the CD as TYPE=rom and loop devices.  The input selects
# the boot/data disks by exact serial; a missing/duplicate match is unsafe.
DISK_TABLE="$(lsblk -dnro PATH,TYPE 2>/dev/null)" || die "não foi possível enumerar discos TYPE=disk"
mapfile -t ALL_DISKS < <(awk '$2 == "disk" {print $1}' <<< "$DISK_TABLE")
EXPECTED_DISK_COUNT=1
[[ -n "$DATADISK_SERIAL" ]] && EXPECTED_DISK_COUNT=2
[[ "${#ALL_DISKS[@]}" -eq "$EXPECTED_DISK_COUNT" ]] || die "escopo inseguro: esperado exatamente $EXPECTED_DISK_COUNT disco(s) TYPE=disk; encontrados ${#ALL_DISKS[@]}"

declare -a BOOT_MATCHES=()
declare -a DATA_MATCHES=()
for disk in "${ALL_DISKS[@]}"; do
  disk_bytes="$(lsblk -bdno SIZE "$disk" 2>/dev/null | tr -d '[:space:]')" || die "não foi possível consultar o tamanho de $disk"
  [[ "$disk_bytes" =~ ^[0-9]+$ ]] || die "tamanho inválido para $disk"
  [[ "$disk_bytes" == "$EXPECTED_DISK_BYTES" ]] || die "disco não é exatamente 32 GiB: $disk (${disk_bytes} bytes)"
  disk_serial="$(get_disk_serial "$disk")"
  [[ -n "$disk_serial" ]] || die "serial ausente ou ilegível para $disk"
  [[ "$disk_serial" == "$BOOT_SERIAL" ]] && BOOT_MATCHES+=("$disk")
  [[ -n "$DATADISK_SERIAL" && "$disk_serial" == "$DATADISK_SERIAL" ]] && DATA_MATCHES+=("$disk")
done

[[ "${#BOOT_MATCHES[@]}" -eq 1 ]] || die "serial de boot não identifica exatamente um disco (encontrados ${#BOOT_MATCHES[@]})"
BOOT_DEV="${BOOT_MATCHES[0]}"
BOOT_DISK_NAME="$(basename -- "$BOOT_DEV")"
if [[ -n "$DATADISK_SERIAL" ]]; then
  [[ "${#DATA_MATCHES[@]}" -eq 1 ]] || die "serial de dados não identifica exatamente um disco (encontrados ${#DATA_MATCHES[@]})"
  DATA_DEV="${DATA_MATCHES[0]}"
  DATA_DISK_NAME="$(basename -- "$DATA_DEV")"
  [[ "$DATA_DEV" != "$BOOT_DEV" ]] || die "disco de dados não pode ser o disco de boot"

  # The data disk is intentionally never imported, mounted, formatted, or
  # passed to a mutating utility. Every probe must succeed and prove pristine.
  DATA_TOPOLOGY="$(lsblk -nrpo NAME,TYPE,PKNAME "$DATA_DEV" 2>/dev/null)" || die "não foi possível inspecionar partições do disco de dados"
  [[ -n "$DATA_TOPOLOGY" ]] || die "probe de partições do disco de dados vazia"
  while IFS=$' \t' read -r node node_type parent extra; do
    [[ -z "$extra" && "$node" == "$DATA_DEV" && "$node_type" == "disk" ]] || die "disco de dados possui partições ou topologia inesperada"
  done <<< "$DATA_TOPOLOGY"

  DATA_SIGNATURES="$(wipefs -n --noheadings --output TYPE "$DATA_DEV" 2>/dev/null)" || die "probe de assinaturas do disco de dados falhou"
  [[ -z "$(tr -d '[:space:]' <<< "$DATA_SIGNATURES")" ]] || die "disco de dados possui assinatura existente"

  if DATA_MOUNTS="$(findmnt -rn -S "$DATA_DEV" -o TARGET 2>/dev/null)"; then
    [[ -z "$(tr -d '[:space:]' <<< "$DATA_MOUNTS")" ]] || die "disco de dados está montado"
  else
    findmnt_rc=$?
    [[ "$findmnt_rc" -eq 1 ]] || die "probe de mounts do disco de dados falhou"
  fi

  DATA_HOLDERS_DIR="/sys/class/block/$DATA_DISK_NAME/holders"
  [[ -d "$DATA_HOLDERS_DIR" ]] || die "não foi possível inspecionar holders do disco de dados"
  DATA_HOLDERS="$(find "$DATA_HOLDERS_DIR" -mindepth 1 -maxdepth 1 -printf '%f\n' 2>/dev/null)" || die "probe de holders do disco de dados falhou"
  [[ -z "$DATA_HOLDERS" ]] || die "disco de dados possui holders"
fi

if zpool list -H -o name 2>/dev/null | grep -Fxq "$POOL_NAME"; then
  die "$POOL_NAME já está importado; não operar em TrueNAS configurado/bootado"
fi
[[ -z "$(zpool list -H -o name 2>/dev/null || true)" ]] || die "há outro zpool importado; escopo offline não é exclusivo"

# Locate exactly one EFI system partition on the one approved disk.  With -p,
# lsblk prints PKNAME as /dev/sda; normalize it before comparing with the
# approved disk basename.
mapfile -t ESP_CANDIDATES < <(
  lsblk -nrpo NAME,TYPE,PARTTYPE,PKNAME |
    awk -v parent="$BOOT_DISK_NAME" -v efi="$EFI_PARTTYPE" '
      { candidate_parent=$4; sub("^.*/", "", candidate_parent) }
      tolower($2) == "part" && tolower($3) == tolower(efi) && candidate_parent == parent {print $1}
    '
)
[[ "${#ESP_CANDIDATES[@]}" -eq 1 ]] || die "esperada exatamente uma partição EFI no único disco; encontradas ${#ESP_CANDIDATES[@]}"
ESP_DEV="${ESP_CANDIDATES[0]}"

# The import search directory must expose the one ZFS-labelled boot partition,
# never the whole disk.  This prevents zpool from discovering another label or
# partition on the approved disk and makes the one-vdev guard meaningful.
mapfile -t BOOT_POOL_PARTITIONS < <(
  lsblk -nrpo NAME,TYPE,FSTYPE,PARTTYPE,PKNAME |
    awk -v parent="$BOOT_DISK_NAME" -v zfs_type="$ZFS_PARTTYPE" '
      { candidate_parent=$5; sub("^.*/", "", candidate_parent) }
      tolower($2) == "part" && tolower($3) == "zfs_member" && tolower($4) == tolower(zfs_type) && candidate_parent == parent {print $1}
    '
)
[[ "${#BOOT_POOL_PARTITIONS[@]}" -eq 1 ]] || die "esperada exatamente uma partição ZFS do boot-pool (FSTYPE=zfs_member/PARTTYPE=$ZFS_PARTTYPE) no disco aprovado; encontradas ${#BOOT_POOL_PARTITIONS[@]}"
BOOT_POOL_PARTITION="${BOOT_POOL_PARTITIONS[0]}"

ACTION="private_mount_namespace"
command -v unshare >/dev/null 2>&1 || die "unshare ausente: mounts offline exigem namespace privado"
if [[ "$(readlink /proc/self/ns/mnt)" == "$(readlink /proc/1/ns/mnt)" ]]; then
  # Re-exec before import or disk changes. The new invocation performs all
  # guards again and is the only invocation that emits the final audit.
  trap - EXIT
  exec unshare --mount --propagation private /bin/bash "$0" "${ORIGINAL_ARGS[@]}"
fi
mount --make-rprivate /

ACTION="pool_import"
# zpool -d is a search directory on some OpenZFS builds. Give it a private directory
# containing exactly one symlink so no other /dev entry can be considered.
IMPORT_DIR="/run/truenas-offline-clone-import-${VMID}-$$"
mkdir -m 0700 "$IMPORT_DIR"
IMPORT_LINK="$IMPORT_DIR/approved-boot-partition"
ln -s -- "$(readlink -f -- "$BOOT_POOL_PARTITION")" "$IMPORT_LINK"
zpool import -N -f -d "$IMPORT_DIR" "$POOL_NAME" || die "não foi possível importar apenas $POOL_NAME de $BOOT_POOL_PARTITION"
IMPORTED=1
[[ "$(zpool list -H -o name | tr -d '\r')" == "$POOL_NAME" ]] || die "import resultou em pool inesperado"

# There must be one leaf vdev, it must be the approved partition, and its
# normalized parent must be the approved disk.
mapfile -t VDEVS < <(zpool status -P -L "$POOL_NAME" | awk '$1 ~ /^\/dev\// {print $1}')
[[ "${#VDEVS[@]}" -eq 1 ]] || die "boot-pool não é um pool de um único vdev de disco"
VDEV_REAL="$(readlink -f -- "${VDEVS[0]}" 2>/dev/null || true)"
[[ -n "$VDEV_REAL" && "$VDEV_REAL" == "$(readlink -f -- "$BOOT_POOL_PARTITION")" ]] || die "vdev do boot-pool não é a partição ZFS aprovada"
VDEV_PARENT="$(lsblk -ndo PKNAME "${VDEVS[0]}" 2>/dev/null || true)"
VDEV_PARENT="${VDEV_PARENT##*/}"
if [[ -n "$VDEV_PARENT" ]]; then
  [[ "$VDEV_PARENT" == "$BOOT_DISK_NAME" ]] || die "vdev do boot-pool não pertence ao disco serial esperado"
else
  die "não foi possível identificar o disco pai do vdev do boot-pool"
fi

ROOT_DS="$(zpool get -H -o value bootfs "$POOL_NAME" | tr -d '[:space:]')"
[[ "$ROOT_DS" == "$EXPECTED_ROOT_DS" ]] || die "bootfs não é o release oficial esperado ($EXPECTED_ROOT_DS): $ROOT_DS"
GRUB_DS="$POOL_NAME/grub"
zfs list -H -o name "$ROOT_DS" >/dev/null 2>&1 || die "dataset bootfs não existe: $ROOT_DS"
zfs list -H -o name "$GRUB_DS" >/dev/null 2>&1 || die "dataset grub não existe: $GRUB_DS"
zfs list -H -o name "$ROOT_DS@pristine" >/dev/null 2>&1 || die "snapshot $ROOT_DS@pristine ausente; imagem não é a instalação pristine esperada"
[[ "$(zfs get -H -o value readonly "$ROOT_DS" | tr -d '[:space:]')" == "on" ]] || die "dataset root não está readonly=on como no instalador oficial"
OLD_POOL_GUID="$(zpool get -H -o value guid "$POOL_NAME" | tr -d '[:space:]')"
[[ "$OLD_POOL_GUID" =~ ^[0-9]+$ ]] || die "GUID antigo do pool inválido"

ACTION="mount_offline_root_and_fhs"
if [[ -n "$STAGE_ARG" ]]; then
  [[ "$STAGE_ARG" = /* ]] || die "--stage precisa ser absoluto"
  STAGE="$STAGE_ARG"
else
  STAGE="/run/truenas-offline-clone-${VMID}-$$"
fi
[[ ! -e "$STAGE" ]] || die "stage já existe; não reutilizar diretório de montagem: $STAGE"
mkdir -p "$STAGE"

zfs_ro_off() {
  local dataset="$1" old
  old="$(zfs get -H -o value readonly "$dataset" | tr -d '[:space:]')"
  [[ "$old" == "on" || "$old" == "off" ]] || die "readonly inválido em $dataset: $old"
  RO_DATASETS+=("$dataset")
  RO_VALUES+=("$old")
  if [[ "$old" == "on" ]]; then
    zfs set readonly=off "$dataset"
  fi
}

# Only the parent root, /etc and /data are made writable. Other FHS RO datasets remain RO.
zfs_ro_off "$ROOT_DS"
zfs_ro_off "$ROOT_DS/etc"
zfs_ro_off "$ROOT_DS/data"
mount -t zfs -o rw "$ROOT_DS" "$STAGE"
MOUNTS+=("$STAGE")

for i in "${!FHS_NAMES[@]}"; do
  name="${FHS_NAMES[$i]}"
  mp="${FHS_MOUNTPOINTS[$i]}"
  ds="$ROOT_DS/$name"
  zfs list -H -o name "$ds" >/dev/null 2>&1 || die "dataset FHS ausente: $ds"
  target="$STAGE$mp"
  mkdir -p "$target"
  mount_mode=rw
  [[ "$(zfs get -H -o value readonly "$ds")" == on ]] && mount_mode=ro
  mount -t zfs -o "zfsutil,$mount_mode" "$ds" "$target"
  MOUNTS+=("$target")
done

mkdir -p "$STAGE/boot/grub"
mount -t zfs "$GRUB_DS" "$STAGE/boot/grub"
MOUNTS+=("$STAGE/boot/grub")

prepare_conf_json_guard() {
  CONF_JSON_PATH="$STAGE/conf/truenas_root_ds.json"
  [[ -f "$CONF_JSON_PATH" ]] || die "conf/truenas_root_ds.json ausente"
  CONF_JSON_MODE="$(stat -c '%a' "$CONF_JSON_PATH")"
  CONF_JSON_BACKUP="$(mktemp "/run/truenas-offline-clone-conf-${VMID}-XXXXXX")"
  cp -- "$CONF_JSON_PATH" "$CONF_JSON_BACKUP" || die "não foi possível guardar conf/truenas_root_ds.json"
  chmod -- "$CONF_JSON_MODE" "$CONF_JSON_BACKUP" || die "não foi possível preservar modo de conf/truenas_root_ds.json"
  CONF_DS_READONLY="$(zfs get -H -o value readonly "$ROOT_DS/conf" | tr -d '[:space:]')"
  [[ "$CONF_DS_READONLY" == "on" ]] || die "$ROOT_DS/conf não está readonly=on; não abrir conf de instalação configurada"
}

run_initrd_with_conf_guard() {
  local initrd_rc=0
  [[ -f "$CONF_JSON_BACKUP" && -f "$CONF_JSON_PATH" ]] || die "guard de conf/truenas_root_ds.json não preparado"

  # The installer writes this file while building the root.  Keep the installed
  # conf dataset read-only by default, but allow only this initrd invocation a
  # temporary RW remount in case the shipped helper refreshes the JSON.
  zfs set readonly=off "$ROOT_DS/conf"
  CONF_TEMP_RW=1
  mount -o remount,rw "$STAGE/conf" || die "não foi possível abrir conf temporariamente para truenas-initrd.py"

  # The rescue ISO lacks libzfs Python bindings; use the installed interpreter.
  chroot "$STAGE" /usr/local/bin/truenas-initrd.py -f / || initrd_rc=$?

  if ! cmp -s -- "$CONF_JSON_BACKUP" "$CONF_JSON_PATH"; then
    cp -- "$CONF_JSON_BACKUP" "$CONF_JSON_PATH" || die "não foi possível restaurar conf/truenas_root_ds.json após initrd"
  fi
  chmod -- "$CONF_JSON_MODE" "$CONF_JSON_PATH" || die "não foi possível restaurar modo de conf/truenas_root_ds.json"
  cmp -s -- "$CONF_JSON_BACKUP" "$CONF_JSON_PATH" || die "conf/truenas_root_ds.json mudou após restauração"

  mount -o remount,ro "$STAGE/conf" || die "não foi possível remontar conf como somente leitura após initrd"
  zfs set "readonly=$CONF_DS_READONLY" "$ROOT_DS/conf" || die "não foi possível restaurar readonly de $ROOT_DS/conf após initrd"
  CONF_TEMP_RW=0

  # truenas_install accepts initrd status 0 or 1; status >1 is fatal.
  (( initrd_rc <= 1 )) || die "truenas-initrd.py falhou com status $initrd_rc"
}

# Read-only SQLite checks: the ISO has Python's standard sqlite3 module but not
# necessarily the sqlite3 CLI.  URI mode=ro prevents opening a missing DB for
# creation, and query_only adds a second guard against accidental writes.
sql_scalar() {
  local db="$1" query="$2" out
  out="$(python3 - "$db" "$query" <<'PY'
import sqlite3
import sys

db, query = sys.argv[1:]
conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
try:
    conn.execute("PRAGMA query_only=ON")
    row = conn.execute(query).fetchone()
    if row is None:
        raise RuntimeError("consulta não retornou linha")
    value = row[0]
    print("" if value is None else value, end="")
finally:
    conn.close()
PY
  )" || die "falha ao consultar SQLite readonly: $db"
  printf '%s' "$out" | tr -d '\r\n'
}

sql_columns() {
  local db="$1" table="$2" out
  out="$(python3 - "$db" "$table" <<'PY'
import sqlite3
import sys

db, table = sys.argv[1:]
identifier = table.replace('"', '""')
conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
try:
    conn.execute("PRAGMA query_only=ON")
    for row in conn.execute(f'PRAGMA table_info("{identifier}")'):
        print(row[1])
finally:
    conn.close()
PY
  )" || die "falha ao introspectar schema SQLite readonly: $db/$table"
  printf '%s\n' "$out"
}

db_has_table() {
  local db="$1" table="$2"
  [[ "$(sql_scalar "$db" "SELECT count(*) FROM sqlite_master WHERE type='table' AND name='$table';")" == 1 ]]
}

columns_have() {
  local columns="$1" wanted="$2"
  grep -Fxq -- "$wanted" <<< "$columns"
}

check_pristine_db() {
  local db="$1" label="$2" mode="${3:-strict}" table table_sql count columns ssh_where
  local -a ssh_host_columns=()
  local -a ssh_predicates=()
  [[ -f "$db" ]] || die "$label ausente: $db"
  [[ "$mode" == "strict" || "$mode" == "probe-legacy" || "$mode" == "permit-legacy-default" ]] || die "modo SQLite desconhecido: $mode"
  if [[ "$mode" == "permit-legacy-default" ]]; then
    [[ "$LEGACY_DEFAULT_GUARD" == 1 ]] || die "$label: permit-legacy-default sem guard release/hash conhecido"
  fi

  # These tables are required to prove that no local administrator or SSH
  # identity exists.  Columns are checked through PRAGMA because factory-v1.db
  # can intentionally predate the current first-boot migration set.
  for table in account_bsdusers services_ssh; do
    db_has_table "$db" "$table" || die "$label sem tabela esperada: $table"
  done

  columns="$(sql_columns "$db" account_bsdusers)"
  for table in bsdusr_builtin bsdusr_uid bsdusr_unixhash; do
    columns_have "$columns" "$table" || die "$label account_bsdusers sem coluna necessária: $table"
  done
  count="$(sql_scalar "$db" "SELECT count(*) FROM account_bsdusers WHERE COALESCE(bsdusr_builtin,0)=0;")"
  [[ "$count" == 0 ]] || die "$label contém usuário não-builtin/admin; não é clone pristine"
  count="$(sql_scalar "$db" "SELECT count(*) FROM account_bsdusers WHERE bsdusr_uid=0 AND COALESCE(bsdusr_unixhash,'') NOT IN ('','*','!');")"
  [[ "$count" == 0 ]] || die "$label contém senha válida para UID 0"

  columns="$(sql_columns "$db" services_ssh)"
  columns_have "$columns" ssh_privatekey || die "$label services_ssh sem coluna ssh_privatekey"
  count="$(sql_scalar "$db" "SELECT count(*) FROM services_ssh;")"
  [[ "$count" == 1 ]] || die "$label services_ssh deve conter exatamente uma linha"

  # Host-key columns are never permitted to carry material.  Inspect every
  # actual ssh_host_* column from this schema, not just today's known names;
  # requiring at least one prevents an unknown schema from being treated as
  # proof of host-key absence.
  while IFS= read -r table; do
    if [[ "$table" == ssh_host_* ]]; then
      ssh_host_columns+=("$table")
      table_sql="${table//\"/\"\"}"
      ssh_predicates+=("length(COALESCE(\"$table_sql\",''))>0")
    fi
  done <<< "$columns"
  [[ "${#ssh_host_columns[@]}" -gt 0 ]] || die "$label services_ssh sem coluna ssh_host_* reconhecida; não é possível provar ausência de host keys"
  printf -v ssh_where '%s OR ' "${ssh_predicates[@]}"
  ssh_where="${ssh_where% OR }"
  count="$(sql_scalar "$db" "SELECT count(*) FROM services_ssh WHERE $ssh_where;")"
  [[ "$count" == 0 ]] || die "$label contém chave host SSH persistida"

  # probe-legacy deliberately defers only ssh_privatekey classification.  It
  # does not accept a database; the caller must prove both keys are empty or
  # activate the pinned release/hash legacy-default guard below.
  if [[ "$mode" != "probe-legacy" ]]; then
    count="$(sql_scalar "$db" "SELECT count(*) FROM services_ssh WHERE length(COALESCE(ssh_privatekey,''))>0;")"
    if [[ "$mode" == "strict" ]]; then
      [[ "$count" == 0 ]] || die "$label contém ssh_privatekey persistida fora do fluxo legado permitido"
    else
      [[ "$count" == 1 ]] || die "$label não contém exatamente um ssh_privatekey legado não vazio"
    fi
  fi

  # Legacy factory databases may not have certificate tables/columns until
  # first boot migrations run.  If a table exists, inspect it; if it does not,
  # there is no certificate row to carry into the clone.  A settings table is
  # similarly optional, but an existing UI-certificate column is always guarded.
  if db_has_table "$db" system_certificate; then
    count="$(sql_scalar "$db" "SELECT count(*) FROM system_certificate;")"
    [[ "$count" == 0 ]] || die "$label contém certificado UI/CA persistido"
  fi
  if db_has_table "$db" system_settings; then
    columns="$(sql_columns "$db" system_settings)"
    if columns_have "$columns" stg_guicertificate_id; then
      count="$(sql_scalar "$db" "SELECT count(*) FROM system_settings WHERE stg_guicertificate_id IS NOT NULL AND stg_guicertificate_id != 0;")"
      [[ "$count" == 0 ]] || die "$label aponta para certificado UI persistido"
    fi
  fi
}

legacy_privatekey_pair_state() {
  local installed_db="$1" factory_db="$2"
  python3 - "$installed_db" "$factory_db" <<'PY'
import sqlite3
import sys

states = []
for path in sys.argv[1:]:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        conn.execute("PRAGMA query_only=ON")
        rows = conn.execute('SELECT ssh_privatekey FROM services_ssh').fetchall()
        if len(rows) != 1:
            raise SystemExit("services_ssh não contém exatamente uma linha")
        value = rows[0][0]
        if isinstance(value, str) and value == "":
            states.append("empty")
        elif value is None:
            raise SystemExit("ssh_privatekey NULL não é o estado vazio comprovado")
        else:
            states.append("nonempty")
    finally:
        conn.close()

if states[0] != states[1]:
    raise SystemExit("ssh_privatekey não está no mesmo estado vazio/não vazio nos dois bancos")
print(states[0])
PY
}

prove_legacy_default_pair() {
  local installed_db="$1" factory_db="$2"
  python3 - "$installed_db" "$factory_db" <<'PY'
import base64
import sqlite3
import sys

def privatekey_bytes(path):
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        conn.execute("PRAGMA query_only=ON")
        columns = [row[1] for row in conn.execute('PRAGMA table_info("services_ssh")')]
        if "ssh_privatekey" not in columns:
            raise SystemExit("services_ssh sem ssh_privatekey")
        rows = conn.execute('SELECT ssh_privatekey FROM services_ssh').fetchall()
        if len(rows) != 1:
            raise SystemExit("services_ssh não contém exatamente uma linha")
        value = rows[0][0]
        if isinstance(value, str):
            try:
                raw = value.encode("ascii")
            except UnicodeEncodeError:
                raise SystemExit("ssh_privatekey legado não é ASCII")
        elif isinstance(value, (bytes, bytearray, memoryview)):
            raw = bytes(value)
        else:
            raise SystemExit("tipo inesperado em ssh_privatekey legado")
        if len(raw) != 56:
            raise SystemExit("ssh_privatekey legado não possui 56 bytes ASCII")
        try:
            decoded = base64.b64decode(raw, validate=True)
        except Exception:
            raise SystemExit("ssh_privatekey legado não é base64 válido")
        if len(decoded) != 40:
            raise SystemExit("ssh_privatekey legado não decodifica para 40 bytes")
        return raw
    finally:
        conn.close()

installed = privatekey_bytes(sys.argv[1])
factory = privatekey_bytes(sys.argv[2])
if installed != factory:
    raise SystemExit("ssh_privatekey legado difere entre freenas-v1.db e factory-v1.db")
PY
}

normalize_legacy_privatekeys() {
  local installed_db="$1" factory_db="$2"
  python3 - "$installed_db" "$factory_db" <<'PY'
import sqlite3
import sys

def connect_rw(path):
    return sqlite3.connect(path)

def read_snapshot(conn):
    columns = [row[1] for row in conn.execute('PRAGMA table_info("services_ssh")')]
    if "ssh_privatekey" not in columns:
        raise RuntimeError("services_ssh sem ssh_privatekey")
    rows = conn.execute('SELECT rowid, * FROM services_ssh').fetchall()
    if len(rows) != 1:
        raise RuntimeError("services_ssh não contém exatamente uma linha")
    private_index = 1 + columns.index("ssh_privatekey")
    schema = tuple(conn.execute(
        "SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name"
    ).fetchall())
    return {
        "columns": tuple(columns),
        "row": tuple(rows[0]),
        "private_index": private_index,
        "schema": schema,
        "schema_version": conn.execute("PRAGMA schema_version").fetchone()[0],
        "user_version": conn.execute("PRAGMA user_version").fetchone()[0],
    }

def private_bytes(value):
    if isinstance(value, str):
        try:
            return value.encode("ascii")
        except UnicodeEncodeError:
            raise RuntimeError("ssh_privatekey legado não é ASCII")
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value)
    raise RuntimeError("tipo inesperado em ssh_privatekey legado")

paths = sys.argv[1:]
connections = []
snapshots = []
try:
    # Read both rows before writing either database.  This is the in-memory
    # proof that the known legacy blob is the same in both databases.
    for path in paths:
        conn = connect_rw(path)
        connections.append(conn)
        snapshots.append(read_snapshot(conn))
    first = private_bytes(snapshots[0]["row"][snapshots[0]["private_index"]])
    second = private_bytes(snapshots[1]["row"][snapshots[1]["private_index"]])
    if first != second:
        raise RuntimeError("ssh_privatekey legado difere entre os dois bancos")
    if len(first) != 56:
        raise RuntimeError("ssh_privatekey legado não possui 56 bytes ASCII")

    committed = 0
    for conn, before in zip(connections, snapshots):
        conn.execute("BEGIN IMMEDIATE")
        current = read_snapshot(conn)
        if current["columns"] != before["columns"] or current["schema"] != before["schema"]:
            raise RuntimeError("schema SQLite mudou antes da normalização")
        if current["schema_version"] != before["schema_version"] or current["user_version"] != before["user_version"]:
            raise RuntimeError("versão/schema SQLite mudou antes da normalização")
        current_value = private_bytes(current["row"][current["private_index"]])
        if current_value != first:
            raise RuntimeError("ssh_privatekey mudou antes da normalização")
        before_without_private = tuple(
            value for index, value in enumerate(before["row"])
            if index != before["private_index"]
        )
        current_without_private = tuple(
            value for index, value in enumerate(current["row"])
            if index != current["private_index"]
        )
        if current_without_private != before_without_private:
            raise RuntimeError("outra coluna services_ssh mudou antes da normalização")

        cursor = conn.execute(
            'UPDATE "services_ssh" SET "ssh_privatekey" = ? WHERE rowid = ?',
            ("", current["row"][0]),
        )
        if cursor.rowcount != 1:
            raise RuntimeError("normalização não atualizou exatamente uma linha")
        after = read_snapshot(conn)
        if after["row"][after["private_index"]] != "":
            raise RuntimeError("readback transacional não comprovou string vazia")
        after_without_private = tuple(
            value for index, value in enumerate(after["row"])
            if index != after["private_index"]
        )
        if after_without_private != before_without_private:
            raise RuntimeError("normalização alterou outra coluna services_ssh")
        if after["columns"] != before["columns"] or after["schema"] != before["schema"]:
            raise RuntimeError("normalização alterou o schema SQLite")
        conn.commit()
        committed += 1
        print(f"committed={committed}", flush=True)

    # Prove the committed value again from each database, explicitly requiring
    # TEXT empty string rather than NULL/bytes-empty.
    for conn in connections:
        readback = read_snapshot(conn)
        if readback["row"][readback["private_index"]] != "":
            raise RuntimeError("readback pós-commit não comprovou string vazia")
    print("normalized=2", flush=True)
except Exception:
    for conn in connections:
        try:
            conn.rollback()
        except Exception:
            pass
    raise
finally:
    for conn in connections:
        conn.close()
PY
}

ACTION="pristine_safety_checks"
[[ -f "$STAGE/data/first-boot" ]] || die "data/first-boot ausente: primeiro boot já pode ter sido consumido"
[[ -f "$STAGE/data/truenas-eula-pending" ]] || die "data/truenas-eula-pending ausente: não é a instalação nova esperada"
[[ -f "$STAGE/data/freenas-v1.db" ]] || die "/data/freenas-v1.db ausente"
[[ -f "$STAGE/data/factory-v1.db" ]] || die "/data/factory-v1.db ausente; não é possível verificar a base factory"
prepare_conf_json_guard

for forbidden in \
  "$STAGE/data/pwenc_secret" "$STAGE/data/pwenc_secret_uploaded" \
  "$STAGE/data/uploaded.db" "$STAGE/data/admin_authorized_keys_uploaded" \
  "$STAGE/data/truenas_admin_authorized_keys_uploaded" "$STAGE/data/root_authorized_keys_uploaded" \
  "$STAGE/data/post-install.json" "$STAGE/data/license"; do
  [[ ! -e "$forbidden" ]] || die "artefato de credencial/configuração encontrado: ${forbidden#"$STAGE"}"
done

if find "$STAGE/etc/ssh" -maxdepth 1 -type f -name 'ssh_host_*' -print -quit | grep -q .; then
  die "SSH host key em /etc/ssh; não remover chave de imagem possivelmente configurada"
fi
for authorized in \
  "$STAGE/root/.ssh/authorized_keys" "$STAGE/home/admin/.ssh/authorized_keys" \
  "$STAGE/home/truenas_admin/.ssh/authorized_keys"; do
  [[ ! -e "$authorized" ]] || die "authorized_keys persistido: ${authorized#"$STAGE"}"
done

# Probe all pristine invariants while deferring only classification of the
# historical ssh_privatekey field.  No legacy value is accepted by this probe.
check_pristine_db "$STAGE/data/freenas-v1.db" "freenas-v1.db" probe-legacy
check_pristine_db "$STAGE/data/factory-v1.db" "factory-v1.db" probe-legacy
LEGACY_PRIVATEKEY_STATE="$(legacy_privatekey_pair_state \
  "$STAGE/data/freenas-v1.db" "$STAGE/data/factory-v1.db")" \
  || die "não foi possível provar o estado pareado de ssh_privatekey"

ACTION="chroot_preflight"
mount --rbind /dev "$STAGE/dev"
RBIND_DEV=1
mount --make-rslave "$STAGE/dev"
MOUNTS+=("$STAGE/dev")
mount -t proc none "$STAGE/proc"
MOUNTS+=("$STAGE/proc")
mount -t sysfs none "$STAGE/sys"
MOUNTS+=("$STAGE/sys")
# Import remains restricted to one approved partition. GRUB must also resolve
# that exact symlink inside the chroot; otherwise grub-probe sees a missing path.
mkdir -p "$STAGE$IMPORT_DIR" "$STAGE/run/udev"
mount --bind "$IMPORT_DIR" "$STAGE$IMPORT_DIR"
MOUNTS+=("$STAGE$IMPORT_DIR")
if [[ -d /run/udev ]]; then
  mount --bind /run/udev "$STAGE/run/udev"
  MOUNTS+=("$STAGE/run/udev")
fi
chroot "$STAGE" /usr/bin/python3 -c 'import libzfs, pyudev, middlewared.service_exception, middlewared.utils.db, middlewared.utils.gpu, middlewared.utils.rootfs' \
  || die "dependências do initramfs ausentes no sistema instalado"

if [[ "$LEGACY_PRIVATEKEY_STATE" == "empty" ]]; then
  # A previous invocation may have committed the only permitted normalization
  # before failing later in initrd/GRUB. Empty TEXT in both DBs is accepted
  # without reusing the factory hash or any secret material.
  check_pristine_db "$STAGE/data/freenas-v1.db" "freenas-v1.db" strict
  check_pristine_db "$STAGE/data/factory-v1.db" "factory-v1.db" strict
elif [[ "$LEGACY_PRIVATEKEY_STATE" == "nonempty" ]]; then
  # A nonempty legacy value is accepted only for the exact release and the
  # pinned factory image digest, and only after both values pass the same
  # length/ASCII/base64/decoded-size proof and compare equal in memory.
  FACTORY_DB_SHA256_BEFORE="$(sha256sum "$STAGE/data/factory-v1.db" | awk '{print $1}')"
  [[ "$FACTORY_DB_SHA256_BEFORE" == "$EXPECTED_FACTORY_DB_SHA256" ]] || \
    die "factory-v1.db não corresponde ao SHA-256 factory-v1.db conhecido; blob legado não será aceito"
  LEGACY_DEFAULT_GUARD=1
  check_pristine_db "$STAGE/data/freenas-v1.db" "freenas-v1.db" permit-legacy-default
  check_pristine_db "$STAGE/data/factory-v1.db" "factory-v1.db" permit-legacy-default
  prove_legacy_default_pair "$STAGE/data/freenas-v1.db" "$STAGE/data/factory-v1.db" \
    || die "ssh_privatekey legado não corresponde ao default conhecido"

  ACTION="database_normalization"
  DB_MUTATION_EXPECTED_FACTORY_SHA256="$EXPECTED_FACTORY_DB_SHA256"
  DB_MUTATION_FIELD_REMOVED="services_ssh.ssh_privatekey"
  MUTATION_PROGRESS=""
  if ! MUTATION_PROGRESS="$(normalize_legacy_privatekeys \
    "$STAGE/data/freenas-v1.db" "$STAGE/data/factory-v1.db")"; then
    # Preserve truthful audit evidence if the first per-database transaction
    # committed before a later database/readback failure.
    [[ "$MUTATION_PROGRESS" == *"committed="* ]] && DB_MUTATION_SQL_USED=1
    die "não foi possível normalizar ssh_privatekey legado com transações restritas"
  fi
  [[ "$MUTATION_PROGRESS" == *"normalized=2"* ]] || die "normalização legada sem readback completo"
  DB_MUTATION_SQL_USED=1
else
  die "estado inesperado de ssh_privatekey"
fi

# Capture only digests for audit, never raw hostid/machine-id bytes.
if [[ -e "$STAGE/etc/hostid" ]]; then
  OLD_HOSTID_SHA256="$(sha256sum "$STAGE/etc/hostid" | awk '{print $1}')"
else
  die "/etc/hostid ausente"
fi
if [[ -e "$STAGE/etc/machine-id" ]]; then
  OLD_MACHINE_ID_SHA256="$(sha256sum "$STAGE/etc/machine-id" | awk '{print $1}')"
else
  OLD_MACHINE_ID_SHA256="$(printf '' | sha256sum | awk '{print $1}')"
fi

ACTION="identity_reseed"
# Hostid is a four-byte binary identity. Generate from kernel CSPRNG and never log its bytes.
python3 - "$STAGE/etc/hostid" <<'PY'
import os
import pathlib
import sys

target = pathlib.Path(sys.argv[1])
old = target.read_bytes()
if len(old) != 4:
    raise SystemExit(f"/etc/hostid deveria ter 4 bytes, possui {len(old)}")
for _ in range(32):
    value = os.urandom(4)
    if value != old and value != b"\x00" * 4:
        break
else:
    raise SystemExit("não foi possível gerar hostid novo")
tmp = target.with_name(target.name + ".offline.tmp")
tmp.write_bytes(value)
os.chmod(tmp, 0o644)
os.replace(tmp, target)
PY
[[ "$(stat -c '%s' "$STAGE/etc/hostid")" == 4 ]] || die "hostid novo não possui 4 bytes"
NEW_HOSTID_SHA256="$(sha256sum "$STAGE/etc/hostid" | awk '{print $1}')"
[[ "$NEW_HOSTID_SHA256" != "$OLD_HOSTID_SHA256" ]] || die "hostid novo tem o mesmo digest do anterior"

# Empty /etc/machine-id makes systemd generate a per-instance ID on first boot.
: > "$STAGE/etc/machine-id"
rm -f -- "$STAGE/var/lib/dbus/machine-id"
NEW_MACHINE_ID_SHA256="$(sha256sum "$STAGE/etc/machine-id" | awk '{print $1}')"
[[ ! -s "$STAGE/etc/machine-id" ]] || die "machine-id não ficou vazio"

# The pool GUID must be unique for a cloned ZFS boot pool.
ACTION="zpool_reguid"
zpool reguid "$POOL_NAME" || die "zpool reguid falhou"
NEW_POOL_GUID="$(zpool get -H -o value guid "$POOL_NAME" | tr -d '[:space:]')"
[[ "$NEW_POOL_GUID" =~ ^[0-9]+$ && "$NEW_POOL_GUID" != "$OLD_POOL_GUID" ]] || die "GUID do boot-pool não mudou"

# Rebuild exactly the same chroot mounts used by truenas_install before initramfs/GRUB.
ACTION="initramfs_and_grub"
[[ -f "$STAGE/usr/local/bin/truenas-initrd.py" ]] || die "truenas-initrd.py ausente no root"
[[ -x "$STAGE/usr/local/bin/truenas-grub.py" ]] || die "truenas-grub.py ausente/não executável no root"
chroot "$STAGE" /usr/local/bin/truenas-grub.py
run_initrd_with_conf_guard
chroot "$STAGE" update-grub

# UEFI path mirrors the official installer: format ESP, install without NVRAM, copy fallback bootx64.
mkdir -p "$STAGE/boot/efi"
mount -t vfat "$ESP_DEV" "$STAGE/boot/efi"
MOUNTS+=("$STAGE/boot/efi")
chroot "$STAGE" grub-install --target=x86_64-efi --efi-directory=/boot/efi --bootloader-id=debian --recheck --no-floppy --no-nvram
chroot "$STAGE" mkdir -p /boot/efi/EFI/boot
chroot "$STAGE" cp /boot/efi/EFI/debian/grubx64.efi /boot/efi/EFI/boot/bootx64.efi

ACTION="postcheck"
[[ -f "$STAGE/data/first-boot" ]] || die "postcheck: data/first-boot foi consumido"
[[ ! -s "$STAGE/etc/machine-id" ]] || die "postcheck: machine-id não está vazio"
if find "$STAGE/etc/ssh" -maxdepth 1 -type f -name 'ssh_host_*' -print -quit | grep -q .; then
  die "postcheck: SSH host key apareceu offline"
fi
check_pristine_db "$STAGE/data/freenas-v1.db" "freenas-v1.db pós"
check_pristine_db "$STAGE/data/factory-v1.db" "factory-v1.db pós"

ACTION="completed"
printf 'OK: clone offline personalizado; VMID=%s pool_guid=%s hostid_sha256=%s machine-id=%s\n' \
  "$VMID" "$NEW_POOL_GUID" "$NEW_HOSTID_SHA256" "$MACHINE_ID_MODE"
exit 0
