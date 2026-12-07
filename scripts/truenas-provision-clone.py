#!/usr/bin/env python3
"""Provisionamento assistido de full clones TrueNAS CE 25.10.8 no PVE.

Este módulo roda no nó PVE e deliberadamente não implementa SSH, pacotes
guest de Cloud-Init, APT, hooks, SQL ou operações de cluster.  A fase de
personalização é console-assisted: o operador inicia a VM no ISO, abre um
shell root e chama ``offline --console-ready``.  O fluxo opcional
``create-cloudinit`` usa somente a mídia NoCloud gerada pela GUI do PVE como
entrada de configuração; o host não executa código ou hooks da mídia.

Todos os comandos são listas de argumentos, nunca ``shell=True``.  O módulo é
importável para testes sem executar comandos.  O validador/runner guest é
carregado por importlib somente quando uma manifestação é validada.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as _dt
import fcntl
import hashlib
import importlib.util
import ipaddress
import json
import os
import re
import secrets
import shutil
import socket
import stat
import subprocess
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
OFFLINE_SOURCE = SCRIPT_DIR / "truenas-personalize-offline.sh"
AUDIT_SOURCE = SCRIPT_DIR / "truenas-audit-identity.py"
GUEST_NETWORK_SOURCE = SCRIPT_DIR / "truenas-bootstrap-network.py"

EXPECTED_ISO_SHA256 = "af5c8cea73d6258429aa0cad4b1a30732bd85db36b1ce9ce14a55be8f419d7bc"
EXPECTED_ISO_NAME = "TrueNAS-SCALE-25.10.8.iso"
EXPECTED_VERSION = "25.10.8"
EXPECTED_SOURCE_SERIAL_PREFIX = "MANUS-TN-"
EXPECTED_DATA_SERIAL_PREFIX = "MANUS-TN-DATA-"
PLACEHOLDER_UUID = "00000000-0000-4000-8000-000000000001"
PLACEHOLDER_MAC = "02:00:00:00:00:01"
CI_USERNAME = "truenas_admin"
CI_MAX_MEDIA_BYTES = 16 * 1024 * 1024
CI_MUTABLE_KEYS = frozenset(
    {
        "ciuser",
        "cipassword",
        "citype",
        "ipconfig0",
        "ipconfig1",
        "ipconfig2",
        "ipconfig3",
        "ipconfig4",
        "ipconfig5",
        "nameserver",
        "searchdomain",
        "sshkeys",
        "sshpublickeys",
        "ciupgrade",
    }
)
CI_FORBIDDEN_KEYS = frozenset({"cicustom", "hookscript", "args", "startup"})
REQUEST_KEYS = frozenset(
    {"source_vmid", "vmid", "hostname", "domain", "ipv4", "gateway", "dns", "validation"}
)
MANIFEST_KEYS = frozenset(
    REQUEST_KEYS | {"product_uuid", "bootdisk_serial", "mac"}
)
PHASES = (
    "planned",
    "cloned",
    "cloudinit_pending",
    "tools_attached",
    "identity_prepared",
    "network_applied",
    "failed",
)


class ProvisionError(RuntimeError):
    """Falha operacional ou de contrato que deve preservar os recursos."""


class ManifestError(ProvisionError):
    """Erro de contrato propagado pelo validador guest compartilhado."""


class RefusalError(ProvisionError):
    """Pré-condição insegura; nenhuma mutação deve ocorrer depois dela."""


class StateError(ProvisionError):
    """Estado ausente, adulterado ou incompatível com a fase solicitada."""


class CommandError(ProvisionError):
    """Comando local ausente, expirado ou encerrado com erro."""


class GuestOutputError(ProvisionError):
    """Saída guest não enquadrada nos marcadores/resultado esperados."""


_GUEST_MODULE: Any = None


def _load_guest_module() -> Any:
    """Carrega o contrato guest somente quando necessário (lazy importlib)."""
    global _GUEST_MODULE
    if _GUEST_MODULE is not None:
        return _GUEST_MODULE
    if not GUEST_NETWORK_SOURCE.is_file():
        raise ProvisionError(f"módulo guest ausente: {GUEST_NETWORK_SOURCE}")
    spec = importlib.util.spec_from_file_location("truenas_bootstrap_network_guest", GUEST_NETWORK_SOURCE)
    if spec is None or spec.loader is None:
        raise ProvisionError("não foi possível carregar o módulo guest")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    _GUEST_MODULE = module
    return module


def validate_manifest(manifest: Mapping[str, Any]) -> Dict[str, Any]:
    """Expor o validador compartilhado sem importá-lo durante o import do host."""
    try:
        return _load_guest_module().validate_manifest(manifest)
    except ManifestError:
        raise
    except Exception as exc:
        raise ManifestError(str(exc)) from exc


def load_manifest(path: os.PathLike[str] | str) -> Dict[str, Any]:
    try:
        return _load_guest_module().load_manifest(path)
    except ManifestError:
        raise
    except Exception as exc:
        raise ManifestError(str(exc)) from exc


def manifest_digest(manifest: Mapping[str, Any]) -> str:
    try:
        return _load_guest_module().manifest_digest(manifest)
    except ManifestError:
        raise
    except Exception as exc:
        raise ManifestError(str(exc)) from exc


# ---------------------------------------------------------------------------
# JSON estrito e contrato host -> guest
# ---------------------------------------------------------------------------


def _reject_constant(value: str) -> None:
    raise ProvisionError(f"constante JSON inválida: {value}")


def _strict_pairs(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
    result: Dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ProvisionError(f"chave JSON duplicada: {key}")
        result[key] = value
    return result


def _read_json(path: os.PathLike[str] | str, limit: int = 128 * 1024) -> Any:
    try:
        raw = Path(path).read_bytes()
    except OSError as exc:
        raise ProvisionError(f"não foi possível ler JSON: {path}") from exc
    if len(raw) > limit:
        raise ProvisionError("JSON excede o limite permitido")
    try:
        return json.loads(
            raw.decode("utf-8"), object_pairs_hook=_strict_pairs, parse_constant=_reject_constant
        )
    except (UnicodeDecodeError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise ProvisionError(f"JSON inválido: {path}") from exc


def _require_int(value: Any, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 100 <= value <= 999_999_999:
        raise ProvisionError(f"{field} deve ser inteiro entre 100 e 999999999")
    return value


def _validate_bridge(value: Any) -> str:
    if not isinstance(value, str) or not value or len(value) > 64 or not re.fullmatch(r"[A-Za-z0-9_.:-]+", value):
        raise ProvisionError("bridge inválida")
    return value


def _validate_storage(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value or len(value) > 128 or any(c.isspace() for c in value):
        raise ProvisionError(f"{field} inválido")
    if any(c in value for c in "'\";,\\"):
        raise ProvisionError(f"{field} contém caractere proibido")
    return value


def target_name(hostname: str) -> str:
    """Prefixa nomes curtos, sem duplicar ``truenas-`` em pedidos reais.

    O parser da mídia Cloud-Init devolve hostnames em lowercase. Normalizar no
    limite host também evita que um nome de VM com maiúsculas seja aceito no
    PVE e recusado depois ao ler a mídia.
    """
    normalized = str(hostname).lower()
    return normalized if normalized.startswith("truenas-") else f"truenas-{normalized}"


def validate_iso_volume(value: str) -> str:
    _validate_storage(value, "iso-volume")
    if not re.fullmatch(r"[^:\s]+:iso/" + re.escape(EXPECTED_ISO_NAME), value):
        raise ProvisionError(f"iso-volume deve apontar para {EXPECTED_ISO_NAME}")
    return value


def normalize_request(request: Mapping[str, Any]) -> Dict[str, Any]:
    """Valida o pedido host e injeta valores temporários só para o validator.

    O pedido público nunca contém UUID/MAC/serial.  O clone recebe UUID/MAC
    reais após ``qm clone``; o serial é determinístico pelo VMID.
    """
    if not isinstance(request, dict):
        raise ProvisionError("request deve ser objeto JSON")
    if set(request) != REQUEST_KEYS:
        unknown = sorted(set(request) - REQUEST_KEYS)
        missing = sorted(REQUEST_KEYS - set(request))
        detail = []
        if unknown:
            detail.append("desconhecidas=" + ",".join(unknown))
        if missing:
            detail.append("ausentes=" + ",".join(missing))
        raise ProvisionError("request deve conter exatamente as chaves do contrato (" + "; ".join(detail) + ")")
    source_vmid = _require_int(request["source_vmid"], "source_vmid")
    vmid = _require_int(request["vmid"], "vmid")
    if source_vmid == vmid:
        raise ProvisionError("source_vmid e vmid devem ser distintos")
    draft = dict(request)
    draft.update(
        {
            "product_uuid": PLACEHOLDER_UUID,
            "bootdisk_serial": f"{EXPECTED_SOURCE_SERIAL_PREFIX}{vmid}",
            "mac": PLACEHOLDER_MAC,
        }
    )
    return validate_manifest(draft)


def load_request(path: os.PathLike[str] | str) -> Dict[str, Any]:
    raw = _read_json(path)
    # Validar antes de devolver, mas conservar somente os campos host. Isso
    # evita que o CLI trate product_uuid/mac/serial injetados como input público.
    normalize_request(raw)
    return {key: raw[key] for key in sorted(REQUEST_KEYS)}


def materialize_manifest(request: Mapping[str, Any], product_uuid: str, mac: str) -> Dict[str, Any]:
    """Troca os campos de identidade capturados do clone e valida novamente."""
    value = dict(request)
    value["product_uuid"] = product_uuid
    value["mac"] = mac
    value["bootdisk_serial"] = f"{EXPECTED_SOURCE_SERIAL_PREFIX}{value['vmid']}"
    return validate_manifest(value)


def _canonical_json(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _json_for_stdout(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


# ---------------------------------------------------------------------------
# Comandos locais e configuração qm
# ---------------------------------------------------------------------------


class CommandRunner:
    """Fronteira de comandos host; facilmente substituível em unittest."""

    def __init__(self, runner: Any = None):
        self.runner = runner or subprocess.run

    def run(
        self,
        args: Sequence[str],
        *,
        timeout: int = 60,
        check: bool = True,
        input_text: Optional[str] = None,
    ) -> str:
        if not isinstance(args, (list, tuple)) or not args or any(not isinstance(item, str) for item in args):
            raise CommandError("lista de comando inválida")
        try:
            completed = self.runner(
                list(args),
                input=input_text,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
                shell=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise CommandError(f"comando indisponível: {args[0]}") from exc
        output = (completed.stdout or "")
        if completed.returncode != 0 and check:
            error = (completed.stderr or "").strip().replace("\n", " ")[:300]
            raise CommandError(f"comando falhou: {args[0]}{(': ' + error) if error else ''}")
        return output.strip()

    def qm_config(self, vmid: int) -> str:
        return self.run(["qm", "config", str(vmid)], timeout=30)

    def qm_status(self, vmid: int) -> str:
        return self.run(["qm", "status", str(vmid)], timeout=30)

    def qm_set(self, vmid: int, option: str, value: Optional[str] = None) -> None:
        args = ["qm", "set", str(vmid), option]
        if value is not None:
            args.append(value)
        self.run(args, timeout=60)

    def pvesm_path(self, volume: str) -> str:
        return self.run(["pvesm", "path", volume], timeout=30).strip()


class ProcessLock:
    def __init__(self, path: os.PathLike[str] | str):
        self.path = Path(path)
        self.handle: Any = None

    def __enter__(self) -> "ProcessLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_CREAT | os.O_RDWR
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd: Optional[int] = None
        try:
            fd = os.open(self.path, flags, 0o600)
            metadata = os.fstat(fd)
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.geteuid():
                raise RefusalError("lock deve ser arquivo regular pertencente ao usuário atual")
            os.fchmod(fd, stat.S_IRUSR | stat.S_IWUSR)
            self.handle = os.fdopen(fd, "a+", encoding="ascii")
            fd = None
            fcntl.flock(self.handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except RefusalError:
            if fd is not None:
                os.close(fd)
            if self.handle is not None:
                self.handle.close()
                self.handle = None
            raise
        except OSError as exc:
            if fd is not None:
                os.close(fd)
            if self.handle is not None:
                self.handle.close()
            self.handle = None
            raise RefusalError("lock inválido ou já existe outro provisionamento em execução") from exc
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self.handle is not None:
            with contextlib.suppress(OSError):
                fcntl.flock(self.handle.fileno(), fcntl.LOCK_UN)
            self.handle.close()
            self.handle = None


def parse_qm_config(text: str) -> Dict[str, str]:
    """Parseia ``qm config`` sem interpretar campos desconhecidos como seguros."""
    result: Dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or ":" not in line:
            continue
        key, value = line.split(":", 1)
        key, value = key.strip(), value.strip()
        if key in result:
            raise RefusalError(f"configuração qm duplicada: {key}")
        result[key] = value
    return result


def _split_options(value: str) -> Tuple[str, List[str]]:
    fields = [item.strip() for item in value.split(",") if item.strip()]
    if not fields:
        raise RefusalError("opção de volume vazia")
    return fields[0], fields[1:]


def _options_map(options: Iterable[str]) -> Dict[str, str]:
    result: Dict[str, str] = {}
    for option in options:
        if "=" in option:
            key, value = option.split("=", 1)
        else:
            key, value = option, ""
        if key in result:
            raise RefusalError(f"opção duplicada: {key}")
        result[key] = value
    return result


def _with_option(value: str, key: str, replacement: str) -> str:
    volume, options = _split_options(value)
    found = False
    output: List[str] = []
    for option in options:
        name = option.split("=", 1)[0]
        if name == key:
            if not found:
                output.append(f"{key}={replacement}")
            found = True
        else:
            output.append(option)
    if not found:
        output.append(f"{key}={replacement}")
    return ",".join([volume] + output)


def _get_serial(config: Mapping[str, str]) -> Optional[str]:
    return _get_disk_serial(config, "scsi0")


def _get_disk_serial(config: Mapping[str, str], key: str) -> Optional[str]:
    value = config.get(key)
    if not value:
        return None
    _, options = _split_options(value)
    return _options_map(options).get("serial")


def _get_uuid(config: Mapping[str, str]) -> Optional[str]:
    value = config.get("smbios1", "")
    match = re.search(r"(?:^|,)uuid=([0-9a-fA-F-]{36})(?:,|$)", value)
    return match.group(1).lower() if match else None


def _get_mac(config: Mapping[str, str], key: str = "net0") -> Optional[str]:
    value = config.get(key, "")
    match = re.search(r"(?:^|,)(?:virtio|e1000|vmxnet3|rtl8139)=([0-9a-fA-F:.-]{12,17})(?:,|$)", value)
    if not match:
        return None
    compact = re.sub(r"[-:.]", "", match.group(1))
    if not re.fullmatch(r"[0-9a-fA-F]{12}", compact):
        return None
    return ":".join(f"{x:02x}" for x in bytes.fromhex(compact))


def _get_bridge(config: Mapping[str, str], key: str = "net0") -> Optional[str]:
    match = re.search(r"(?:^|,)bridge=([^,]+)(?:,|$)", config.get(key, ""))
    return match.group(1) if match else None


def _secret_fingerprint(value: Any) -> str:
    """Representa um valor sensível sem conservá-lo no estado ou em logs."""
    raw = str(value).encode("utf-8", errors="replace")
    return "<redacted:sha256=" + hashlib.sha256(raw).hexdigest() + ">"


def _redact_config(config: Mapping[str, str]) -> Dict[str, str]:
    """Copia ``qm config`` sem persistir ``cipassword`` em texto claro."""
    result: Dict[str, str] = {}
    for key, value in config.items():
        result[key] = _secret_fingerprint(value) if key.lower() == "cipassword" else value
    return result


def _config_values_equal(key: str, saved: Any, current: Any) -> bool:
    if key.lower() == "cipassword":
        if saved == current:
            return True
        return isinstance(saved, str) and saved == _secret_fingerprint(current)
    return saved == current


def _configs_equal_redacted(saved: Mapping[str, Any], current: Mapping[str, Any]) -> bool:
    if set(saved) != set(current):
        return False
    return all(_config_values_equal(key, saved[key], current[key]) for key in saved)


def _ci_config_snapshot(config: Mapping[str, str]) -> Dict[str, str]:
    """Parte mutável do ``qm config`` usada para congelar a GUI Cloud-Init."""
    selected = {
        key: value
        for key, value in config.items()
        if key.lower() in CI_MUTABLE_KEYS or key.lower() in CI_FORBIDDEN_KEYS
    }
    return _redact_config(selected)


def _ci_config_integrity(config: Mapping[str, str]) -> str:
    return hashlib.sha256(_canonical_json(_ci_config_snapshot(config))).hexdigest()


def _validate_cloudinit_name(value: Any) -> str:
    if not isinstance(value, str) or not value or len(value) > 63:
        raise ProvisionError("name deve ser hostname entre 1 e 63 caracteres")
    if "." in value:
        raise ProvisionError("name deve ser hostname curto, sem FQDN")
    if not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?", value):
        raise ProvisionError("name contém caracteres inválidos")
    if any(len(label) > 63 for label in value.split(".")):
        raise ProvisionError("name contém label DNS longa")
    normalized = value.lower()
    if len(target_name(normalized)) > 63:
        raise ProvisionError("name com prefixo truenas- excede 63 caracteres")
    return normalized


def _is_disk_key(key: str) -> bool:
    return bool(re.fullmatch(r"(?:scsi|sata|virtio|ide|efidisk|unused)\d+", key))


def _disk_size(value: str) -> Optional[str]:
    try:
        _, options = _split_options(value)
    except RefusalError:
        return None
    return _options_map(options).get("size")


def _canonical_cloudinit_volume(value: Any, vmid: int) -> str:
    """Validar um volid Cloud-Init já alocado pelo PVE.

    ``storage:cloudinit`` é somente o pedido de alocação aceito por
    ``qm set``. Depois do read-back, o único identificador owned aceito é
    ``storage:vm-<VMID>-cloudinit``.
    """
    if not isinstance(value, str) or not value or any(char.isspace() for char in value):
        raise StateError("volume Cloud-Init inválido")
    storage, separator, volid = value.rpartition(":")
    if not separator or not storage or volid != f"vm-{int(vmid)}-cloudinit":
        raise StateError("volume Cloud-Init não pertence ao storage/VMID owned")
    return value


def _validate_cloudinit_drive(
    value: Any,
    *,
    vmid: int,
    storage: Optional[str] = None,
    expected_volume: Optional[str] = None,
) -> str:
    """Validar ``ide0`` e devolver o volid canônico confirmado pelo PVE."""
    if not isinstance(value, str) or not value:
        raise StateError("qm não retornou CloudInitDrive em ide0")
    volume, options = _split_options(value)
    fields = _options_map(options)
    canonical = _canonical_cloudinit_volume(volume, vmid)
    if storage is not None and canonical != f"{storage}:vm-{int(vmid)}-cloudinit":
        raise StateError("CloudInitDrive não pertence ao storage/VMID solicitado")
    if expected_volume is not None and canonical != expected_volume:
        raise StateError("CloudInitDrive mudou o volume owned")
    if fields.get("media") != "cdrom" or set(fields) - {"media", "size"}:
        raise StateError("ide0 CloudInitDrive deve ser media=cdrom,size=4M")
    if "size" in fields and fields["size"] != "4M":
        raise StateError("ide0 CloudInitDrive deve ser media=cdrom,size=4M")
    return canonical


def validate_source_config(config: Mapping[str, str], source_vmid: int) -> None:
    name = config.get("name", "")
    if not name.startswith("truenas"):
        raise RefusalError("source não é uma VM truenas*")
    if config.get("template") != "1":
        raise RefusalError("source precisa estar marcada como template")
    if config.get("bios") != "ovmf":
        raise RefusalError("source precisa usar BIOS OVMF")
    machine = config.get("machine", "")
    if machine != "q35" and not machine.startswith("pc-q35"):
        raise RefusalError("source precisa usar máquina q35")
    if config.get("lock", ""):
        raise RefusalError("source está locked")
    if config.get("scsi0") is None or _get_serial(config) != f"{EXPECTED_SOURCE_SERIAL_PREFIX}{source_vmid}":
        raise RefusalError("serial do scsi0 da source não confere")
    if _disk_size(config["scsi0"]) != "32G":
        raise RefusalError("source precisa de scsi0 de 32G")
    if "efidisk0" not in config:
        raise RefusalError("source precisa de efidisk0")
    disk_keys = {key for key in config if _is_disk_key(key)}
    if disk_keys not in ({"scsi0", "efidisk0"}, {"scsi0", "scsi1", "efidisk0"}):
        raise RefusalError("source possui layout de discos não autorizado")
    if "scsi1" in config:
        expected_data_serial = f"{EXPECTED_DATA_SERIAL_PREFIX}{source_vmid}"
        if _disk_size(config["scsi1"]) != "32G":
            raise RefusalError("scsi1 da source precisa ser exatamente 32G")
        if _get_disk_serial(config, "scsi1") != expected_data_serial:
            raise RefusalError("serial do scsi1 da source não confere")
    for key, value in config.items():
        if "cloudinit" in value.lower() or key.lower().startswith("cloudinit"):
            raise RefusalError("source não pode conter drive Cloud-Init")
        if _is_disk_key(key) and key not in {"scsi0", "scsi1", "efidisk0"}:
            raise RefusalError(f"source possui disco extra: {key}")


def validate_source_status(status_text: str) -> None:
    lowered = status_text.lower()
    if not re.search(r"(?:^|\n)status:\s*stopped\s*(?:\n|$)", lowered):
        raise RefusalError("source precisa estar stopped")


def ensure_target_free(vmid: int, pve_config_root: Optional[os.PathLike[str] | str] = None) -> None:
    """Consulta somente arquivos locais PVE; não usa pvesh, cluster ou API."""
    root = Path(pve_config_root or os.environ.get("PVE_CONFIG_ROOT", "/etc/pve"))
    candidates = list(root.glob(f"nodes/*/qemu-server/{vmid}.conf"))
    candidates += list(root.glob(f"nodes/*/lxc/{vmid}.conf"))
    candidates += [root / "qemu-server" / f"{vmid}.conf", root / "lxc" / f"{vmid}.conf"]
    existing = [item for item in candidates if item.exists() or item.is_symlink()]
    if existing:
        raise RefusalError(f"VMID/LXC já existe: {existing[0]}")


def source_disk_with_serial(config: Mapping[str, str], serial: str) -> str:
    return disk_with_serial(config, "scsi0", serial)


def disk_with_serial(config: Mapping[str, str], key: str, serial: str) -> str:
    if key not in config:
        raise RefusalError(f"{key} ausente")
    return _with_option(config[key], "serial", serial)


def validate_only_serial_changed(source: str, target: str, expected_serial: str) -> None:
    source_volume, source_options = _split_options(source)
    target_volume, target_options = _split_options(target)
    source_map, target_map = _options_map(source_options), _options_map(target_options)
    if target_map.get("serial") != expected_serial:
        raise RefusalError("serial do target não confere")
    source_map.pop("serial", None)
    target_map.pop("serial", None)
    if source_map != target_map:
        raise RefusalError("opções de scsi0 alteradas além do serial")
    if not target_volume:
        raise RefusalError("volume scsi0 target vazio")


def _target_snapshot(config: Mapping[str, str]) -> Dict[str, Any]:
    return {
        "name": config.get("name"),
        "uuid": _get_uuid(config),
        "mac": _get_mac(config),
        "serial": _get_serial(config),
        "scsi0": config.get("scsi0"),
        "data_serial": _get_disk_serial(config, "scsi1"),
        "scsi1": config.get("scsi1"),
        "efidisk0": config.get("efidisk0"),
        "net0": config.get("net0"),
        "boot": config.get("boot"),
        "onboot": config.get("onboot"),
        "agent": config.get("agent"),
        "serial0": config.get("serial0"),
        "ide0": config.get("ide0"),
        "ide2": config.get("ide2"),
        "ide3": config.get("ide3"),
    }


def validate_target_config(
    config: Mapping[str, str],
    *,
    vmid: int,
    name: str,
    product_uuid: Optional[str] = None,
    mac: Optional[str] = None,
    serial: Optional[str] = None,
    data_serial: Optional[str] = None,
    bridge: Optional[str] = None,
    require_offline_iso: bool = False,
    allow_cloudinit_drive: bool = False,
    cloudinit_volume: Optional[str] = None,
) -> None:
    if config.get("name") != name or not name.startswith("truenas-"):
        raise StateError("nome do target não pertence ao provisionamento")
    if "template" in config:
        raise StateError("target não pode permanecer template")
    if product_uuid and _get_uuid(config) != product_uuid.lower():
        raise StateError("UUID do target mudou")
    if mac and _get_mac(config) != mac.lower():
        raise StateError("MAC do target mudou")
    if serial and _get_serial(config) != serial:
        raise StateError("serial do target mudou")
    if bridge and _get_bridge(config) != bridge:
        raise StateError("bridge do target mudou")
    if _disk_size(config.get("scsi0", "")) != "32G" or "efidisk0" not in config:
        raise StateError("target não possui exatamente o boot layout esperado")
    if data_serial is None:
        if "scsi1" in config:
            raise StateError("target possui scsi1 sem serial de dados registrado")
    else:
        if _disk_size(config.get("scsi1", "")) != "32G" or _get_disk_serial(config, "scsi1") != data_serial:
            raise StateError("serial/layout do scsi1 do target mudou")
    network_keys = {key for key in config if re.fullmatch(r"net\d+", key)}
    if any(key != "net0" for key in network_keys):
        raise StateError("target possui NIC/MAC extra")
    if config.get("boot") not in (None, "order=scsi0", "order=ide2"):
        raise StateError("boot do target contém opção não autorizada")
    for key, value in config.items():
        allowed_disks = {"scsi0", "efidisk0", "ide2", "ide3"}
        if data_serial is not None:
            allowed_disks.add("scsi1")
        if allow_cloudinit_drive:
            allowed_disks.add("ide0")
        if _is_disk_key(key) and key not in allowed_disks:
            raise StateError(f"target possui drive não autorizado: {key}")
        if key == "ide0" and allow_cloudinit_drive:
            if not cloudinit_volume:
                raise StateError("CloudInitDrive ide0 não pertence ao state")
            _validate_cloudinit_drive(
                value,
                vmid=vmid,
                expected_volume=cloudinit_volume,
            )
            continue
        if "cloudinit" in value.lower():
            raise StateError("target possui Cloud-Init")
    if config.get("onboot") not in (None, "0"):
        raise StateError("onboot deve permanecer 0")
    agent = config.get("agent")
    agent_disabled = agent in (None, "0") or (
        isinstance(agent, str) and agent.split(",", 1)[0].strip() == "enabled=0"
    )
    if not agent_disabled:
        raise StateError("agent deve permanecer 0")
    if config.get("serial0") not in (None, "socket"):
        raise StateError("serial0 deve permanecer socket")
    if require_offline_iso and "ide2" not in config:
        raise StateError("ISO oficial não está anexada para offline")
    if require_offline_iso and config.get("boot") != "order=ide2":
        raise StateError("offline exige boot exclusivo da ISO oficial")


def _random_mac(source_mac: Optional[str]) -> str:
    source = source_mac.lower() if source_mac else ""
    while True:
        raw = bytes([0x02]) + secrets.token_bytes(5)
        value = ":".join(f"{part:02x}" for part in raw)
        if value != source:
            return value


# ---------------------------------------------------------------------------
# Estado, ISO auxiliar e marcadores guest
# ---------------------------------------------------------------------------


def atomic_write_json(path: os.PathLike[str] | str, value: Mapping[str, Any], mode: int = 0o600) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{target.name}.", dir=str(target.parent), text=True)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(value, handle, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
        os.chmod(target, mode)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise


def _write_exclusive_snapshot(path: os.PathLike[str] | str, content: bytes) -> Path:
    """Preservar um registro imutável sem substituir prova existente."""
    target = Path(path)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd: Optional[int] = None
    try:
        fd = os.open(target, flags, 0o600)
        os.fchmod(fd, stat.S_IRUSR | stat.S_IWUSR)
        with os.fdopen(fd, "wb") as handle:
            fd = None
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(target, 0o600)
    except FileExistsError as exc:
        raise RefusalError("snapshot de recuperação já existe; não sobrescrever prova") from exc
    except BaseException:
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)
        with contextlib.suppress(OSError):
            target.unlink()
        raise
    return target


def read_state(path: os.PathLike[str] | str) -> Dict[str, Any]:
    value = _read_json(path, 1024 * 1024)
    if not isinstance(value, dict) or value.get("schema") != "truenas-provision-clone/v1":
        raise StateError("state.json inválido")
    if value.get("phase") not in PHASES:
        raise StateError("fase desconhecida")
    return value


def _state_path(work_dir: os.PathLike[str] | str) -> Path:
    return Path(work_dir) / "state.json"


def _phase_guard(state: Mapping[str, Any], allowed: Iterable[str]) -> None:
    phase = state.get("phase")
    if phase not in set(allowed):
        raise StateError(f"fase {phase!r} não permite esta ação")


def _state_target_matches(state: Mapping[str, Any], config: Mapping[str, str]) -> None:
    target = state.get("target")
    if not isinstance(target, dict):
        raise StateError("state sem target")
    vmid = state.get("vmid")
    if vmid != target.get("vmid"):
        raise StateError("state target/vmid inconsistente")
    saved = target.get("config")
    if state.get("phase") == "cloned":
        # Logo após qm clone a NIC ainda contém a bridge herdada da source.
        # Até o qm set de net0, a bridge autorizada é a registrada nessa
        # cópia; a bridge solicitada volta a ser obrigatória depois dessa
        # mutação (e na validação final abaixo do fluxo prepare).
        if not isinstance(saved, dict) or not saved:
            raise StateError("fase cloned sem snapshot de configuração")
        cloned_bridge = _get_bridge(saved)
        if not cloned_bridge:
            raise StateError("fase cloned sem bridge registrada")
        bridge = cloned_bridge
    else:
        bridge = state.get("bridge") or None
    cloudinit = state.get("cloudinit")
    allow_cloudinit = isinstance(cloudinit, dict)
    cloudinit_volume = cloudinit.get("volume") if allow_cloudinit else None
    validate_target_config(
        config,
        vmid=int(vmid),
        name=str(target.get("name")),
        product_uuid=target.get("uuid") or None,
        mac=target.get("mac") or None,
        serial=target.get("serial") or None,
        data_serial=target.get("data_serial") or None,
        bridge=bridge,
        # Depois do poweroff offline, ide2 é removido antes de a fase avançar
        # para identity_prepared. Nesse intervalo a própria cópia registrada
        # já prova que a ISO foi removida pela operação autorizada.
        require_offline_iso=(
            state.get("phase") in {"tools_attached"}
            and "ide2" in config
        ),
        allow_cloudinit_drive=allow_cloudinit,
        cloudinit_volume=cloudinit_volume,
    )
    if saved and not _configs_equal_redacted(saved, config):
        raise StateError("configuração qm mudou fora do estado registrado")


def validate_owned_state(state: Mapping[str, Any], current_config: Mapping[str, str]) -> None:
    """Guard chamado antes de cada mutação host relevante."""
    _state_target_matches(state, current_config)


def validate_media_attachment(state: Mapping[str, Any], config: Mapping[str, str]) -> None:
    """Aceita somente os dois CDs solicitados e o append de boot do PVE.

    Esta validação transitória NÃO autoriza boot nem recupera state failed.
    O chamador exige stopped e normaliza boot em uma chamada separada.
    """
    saved = dict(state["target"]["config"])
    if "ide2" in saved or "ide3" in saved:
        raise StateError("anexação exige slots de mídia inicialmente vazios")
    normalized = dict(config)
    for key, volume in (("ide2", state["iso_volume"]), ("ide3", state["tools_iso"]["volume"])):
        actual_volume, options = _split_options(config.get(key, ""))
        fields = _options_map(options)
        if actual_volume != volume or fields.get("media") != "cdrom" or set(fields) - {"media", "size"}:
            raise StateError("mídia anexada diverge da solicitada: " + key)
        normalized.pop(key, None)
    previous_boot = saved.get("boot")
    actual_boot = config.get("boot")
    if actual_boot != previous_boot:
        previous_devices = previous_boot[6:].split(";") if previous_boot and previous_boot.startswith("order=") else []
        actual_devices = actual_boot[6:].split(";") if actual_boot and actual_boot.startswith("order=") else []
        expected = set(previous_devices) | {"ide2", "ide3"}
        if not previous_devices or len(actual_devices) != len(expected) or set(actual_devices) != expected:
            raise StateError("boot transitório contém alteração além do append dos CDs")
    if "boot" in saved:
        normalized["boot"] = saved["boot"]
    else:
        normalized.pop("boot", None)
    validate_owned_state(state, normalized)


def _base_state(
    request: Mapping[str, Any],
    *,
    work_dir: Path,
    bridge: str,
    storage: str,
    iso_volume: str,
    tools_storage: str,
    source_config: Mapping[str, str],
    official_iso_path: str,
    official_iso_hash: str,
) -> Dict[str, Any]:
    manifest = dict(request)
    return {
        "schema": "truenas-provision-clone/v1",
        "created_utc": _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat(),
        "work_dir": str(work_dir),
        "phase": "planned",
        "source_vmid": int(request["source_vmid"]),
        "vmid": int(request["vmid"]),
        "request": {key: request[key] for key in sorted(REQUEST_KEYS)},
        "manifest": manifest,
        "manifest_sha256": manifest_digest(manifest),
        "bridge": bridge,
        "storage": storage,
        "tools_storage": tools_storage,
        "iso_volume": iso_volume,
        "source": {"vmid": int(request["source_vmid"]), "config": dict(source_config)},
        "official_iso": {"path": official_iso_path, "sha256": official_iso_hash, "volume": iso_volume},
        "target": {
            "vmid": int(request["vmid"]),
            "name": target_name(str(request["hostname"])),
            "uuid": None,
            "mac": None,
            "serial": f"{EXPECTED_SOURCE_SERIAL_PREFIX}{request['vmid']}",
            "data_serial": (
                f"{EXPECTED_DATA_SERIAL_PREFIX}{request['vmid']}"
                if "scsi1" in source_config
                else None
            ),
            "config": {},
        },
        "tools_iso": {},
        "hashes": {},
        "output": {},
        "error": None,
    }


def _base_cloudinit_state(
    *,
    source_vmid: int,
    vmid: int,
    name: str,
    bridge: str,
    storage: str,
    iso_volume: str,
    tools_storage: str,
    source_config: Mapping[str, str],
    official_iso_path: str,
    official_iso_hash: str,
) -> Dict[str, Any]:
    """Estado inicial owned do clone que ainda aguarda a GUI Cloud-Init."""
    cloudinit = {
        "volume": f"{storage}:cloudinit",
        "username": CI_USERNAME,
        "frozen": False,
        "media_sha256": None,
        "config_integrity": None,
        "request": None,
        "password_kind": None,
        "boot_marker": "not_started",
    }
    state = {
        "schema": "truenas-provision-clone/v1",
        "created_utc": _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat(),
        "phase": "planned",
        "origin_request": "cloudinit",
        "ownership": {
            "kind": "truenas-provision-clone/cloudinit",
            "vmid": int(vmid),
            "source_vmid": int(source_vmid),
        },
        "work_dir": "",
        "source_vmid": int(source_vmid),
        "vmid": int(vmid),
        "request": None,
        "manifest": {},
        "manifest_sha256": None,
        "bridge": bridge,
        "storage": storage,
        "tools_storage": tools_storage,
        "iso_volume": iso_volume,
        "source": {"vmid": int(source_vmid), "config": _redact_config(source_config)},
        "official_iso": {"path": official_iso_path, "sha256": official_iso_hash, "volume": iso_volume},
        "cloudinit": cloudinit,
        # Alias interno para consumidores que usavam a nomenclatura ci_state;
        # não contém credenciais e permanece idêntico ao contrato público.
        "ci_state": dict(cloudinit),
        "target": {
            "vmid": int(vmid),
            "name": target_name(name),
            "uuid": None,
            "mac": None,
            "serial": f"{EXPECTED_SOURCE_SERIAL_PREFIX}{vmid}",
            "data_serial": (
                f"{EXPECTED_DATA_SERIAL_PREFIX}{vmid}" if "scsi1" in source_config else None
            ),
            "config": {},
        },
        "tools_iso": {},
        "hashes": {},
        "output": {},
        "boot_guard": {"never_started": True, "marker": "not_started"},
        "error": None,
    }
    return state


def _cloudinit_info(state: Mapping[str, Any]) -> Dict[str, Any]:
    if state.get("origin_request") != "cloudinit":
        raise StateError("state não pertence ao fluxo Cloud-Init GUI")
    value = state.get("cloudinit")
    if not isinstance(value, dict):
        raise StateError("state Cloud-Init sem cloudinit")
    if value.get("username") != CI_USERNAME or not value.get("volume"):
        raise StateError("state Cloud-Init sem volume/usuário esperado")
    # Aceitar o alias apenas como leitura de estados intermediários; o wrapper
    # administrativo sempre consome o campo público ``cloudinit``.
    return value


def _sync_cloudinit_alias(state: Dict[str, Any]) -> None:
    value = state.get("cloudinit")
    if isinstance(value, dict):
        state["ci_state"] = dict(value)


def _mark_failure(state: Dict[str, Any], error: BaseException) -> None:
    state["phase"] = "failed"
    state["error"] = {"type": type(error).__name__, "message": str(error)[:1000]}
    state["failed_utc"] = _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat()


def _write_failure(state_path: Path, state: Dict[str, Any], error: BaseException) -> None:
    _mark_failure(state, error)
    with contextlib.suppress(Exception):
        atomic_write_json(state_path, state)


def sha256_file(path: os.PathLike[str] | str) -> str:
    digest = hashlib.sha256()
    try:
        with Path(path).open("rb") as handle:
            for block in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(block)
    except OSError as exc:
        raise ProvisionError(f"não foi possível ler arquivo para SHA256: {path}") from exc
    return digest.hexdigest()


def verify_official_iso(path: os.PathLike[str] | str, expected: str = EXPECTED_ISO_SHA256) -> str:
    actual = sha256_file(path)
    if actual.lower() != expected.lower():
        raise RefusalError(f"checksum oficial divergente: esperado {expected}, obtido {actual}")
    return actual.lower()


def verify_tools_iso_unchanged(state: Mapping[str, Any], runner: CommandRunner) -> str:
    """Resolve a mídia pelo pvesm e confirma o hash salvo antes do console."""
    info = state.get("tools_iso")
    if not isinstance(info, dict) or not info.get("volume") or not info.get("sha256"):
        raise StateError("state não contém hash/volume da ISO auxiliar")
    resolved = runner.pvesm_path(str(info["volume"]))
    actual = sha256_file(resolved)
    if actual.lower() != str(info["sha256"]).lower():
        raise StateError("hash da ISO auxiliar mudou no storage; não executar guest")
    return actual.lower()


def _copy_exact(source: Path, destination: Path) -> None:
    if not source.is_file():
        raise ProvisionError(f"arquivo guest ausente: {source}")
    shutil.copyfile(source, destination)
    shutil.copystat(source, destination, follow_symlinks=True)


def build_aux_iso(
    *,
    work_dir: os.PathLike[str] | str,
    vmid: int,
    manifest: Mapping[str, Any],
    tools_storage: str,
    datadisk_serial: Optional[str] = None,
    runner: Optional[CommandRunner] = None,
    token: Optional[str] = None,
) -> Dict[str, Any]:
    """Constrói mídia auxiliar sem sobrescrever um volume existente."""
    if Path(work_dir).is_symlink() or not Path(work_dir).is_absolute():
        raise RefusalError("work-dir deve ser absoluto e não symlink")
    runner = runner or CommandRunner()
    work = Path(work_dir)
    root = work / "iso-root"
    root.mkdir(parents=True, exist_ok=True)
    files = {
        "guestnetwork.py": GUEST_NETWORK_SOURCE,
        "offline.sh": OFFLINE_SOURCE,
        "auditidentity.py": AUDIT_SOURCE,
    }
    for destination_name, source in files.items():
        _copy_exact(source, root / destination_name)
    identity = {
        "vmid": int(manifest["vmid"]),
        "product_uuid": str(manifest["product_uuid"]),
        "bootdisk_serial": str(manifest["bootdisk_serial"]),
    }
    if datadisk_serial is not None:
        expected_data_serial = f"{EXPECTED_DATA_SERIAL_PREFIX}{manifest['vmid']}"
        if datadisk_serial != expected_data_serial:
            raise ProvisionError("datadisk_serial não corresponde ao VMID do target")
        identity["datadisk_serial"] = datadisk_serial
    atomic_write_json(root / "identity.json", identity)
    atomic_write_json(root / "network.json", dict(manifest))
    names = ["guestnetwork.py", "offline.sh", "auditidentity.py", "identity.json", "network.json"]
    hashes: Dict[str, str] = {name: sha256_file(root / name) for name in names}
    sums = "".join(f"{hashes[name]}  {name}\n" for name in names)
    (root / "SHA256SUMS").write_text(sums, encoding="ascii")
    token = token or secrets.token_hex(8)
    if not re.fullmatch(r"[0-9a-fA-F]{4,64}", token):
        raise ProvisionError("token de ISO inválido")
    filename = f"truenas-provision-{vmid}-{token}.iso"
    label = f"TNPROV{vmid}"
    volume = f"{tools_storage}:iso/{filename}"
    output = Path(runner.pvesm_path(volume))
    if output.exists() or output.is_symlink():
        raise RefusalError(f"volume auxiliar já existe; não sobrescrever: {output}")
    if shutil.which("xorriso"):
        iso_builder = ["xorriso", "-as", "mkisofs", "-V", label, "-J", "-R", "-o", str(output), str(root)]
    elif shutil.which("genisoimage"):
        # Fallback disponível no PVE testado; não instala pacotes nem altera o
        # host. O layout Joliet/Rock-Ridge é equivalente para os nomes curtos.
        iso_builder = ["genisoimage", "-R", "-J", "-V", label, "-o", str(output), str(root)]
    else:
        raise RefusalError("nenhum construtor ISO disponível: xorriso ou genisoimage")
    runner.run(iso_builder, timeout=300)
    if not output.is_file():
        raise ProvisionError("xorriso não produziu a ISO auxiliar")
    iso_hash = sha256_file(output)
    return {
        "volume": volume,
        "path": str(output),
        "filename": filename,
        "label": label,
        "sha256": iso_hash,
        "files": hashes,
        "sha256sums": sha256_file(root / "SHA256SUMS"),
    }


def parse_marked_json(text: str, begin: str = "MANUS_BOOTSTRAP_BEGIN", end: str = "MANUS_BOOTSTRAP_END") -> Dict[str, Any]:
    """Extrai exatamente um objeto JSON entre marcadores, com limite de saída."""
    if len(text.encode("utf-8", errors="replace")) > 256 * 1024:
        raise GuestOutputError("saída guest excede limite")
    starts = [match.start() for match in re.finditer(re.escape(begin), text)]
    ends = [match.start() for match in re.finditer(re.escape(end), text)]
    if len(starts) != 1 or len(ends) != 1 or ends[0] <= starts[0]:
        raise GuestOutputError("marcadores guest ausentes, duplicados ou fora de ordem")
    payload = text[starts[0] + len(begin) : ends[0]].strip()
    try:
        value = json.loads(payload, object_pairs_hook=_strict_pairs, parse_constant=_reject_constant)
    except (ProvisionError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise GuestOutputError("JSON entre marcadores guest inválido") from exc
    if not isinstance(value, dict):
        raise GuestOutputError("resultado guest não é objeto")
    return value


def parse_framed_guest_result(text: str, rc_marker: str) -> Tuple[Dict[str, Any], int]:
    result = parse_marked_json(text)
    matches = re.findall(re.escape(rc_marker) + r"(-?[0-9]+)", text)
    if len(matches) != 1:
        raise GuestOutputError("RC guest ausente ou duplicado")
    return result, int(matches[0])


# ---------------------------------------------------------------------------
# Console/QMP limitado e sem VMID fixo
# ---------------------------------------------------------------------------


_KEY_SYMBOLS = {
    " ": "spc", "\n": "ret", "\t": "tab", "-": "minus", "=": "equal", "[": "bracket_left",
    "]": "bracket_right", ";": "semicolon", "'": "apostrophe", "\\": "backslash", ",": "comma",
    ".": "dot", "/": "slash", "`": "grave_accent", ":": "semicolon", "_": "minus",
    "?": "slash", "!": "1", "@": "2", "#": "3", "$": "4", "%": "5", "^": "6", "&": "7",
    "*": "8", "(": "9", ")": "0", "+": "equal", "{": "bracket_left", "}": "bracket_right",
    '"': "apostrophe", "|": "backslash", "<": "comma", ">": "dot", "~": "grave_accent",
}
_SHIFTED = set("!@#$%^&*()_+{}:\"|<>?~")


class QMPClient:
    def __init__(self, vmid: int, socket_dir: str = "/var/run/qemu-server", timeout: float = 15.0):
        self.vmid = int(vmid)
        self.path = Path(socket_dir) / f"{self.vmid}.qmp"
        self.timeout = timeout
        self.sock: Optional[socket.socket] = None
        self.file: Any = None

    def __enter__(self) -> "QMPClient":
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(str(self.path))
        self.file = self.sock.makefile("rwb", buffering=0)
        self._receive_response()
        self.call("qmp_capabilities")
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self.file is not None:
            self.file.close()
        if self.sock is not None:
            self.sock.close()
        self.file = None
        self.sock = None

    def _receive_response(self) -> Dict[str, Any]:
        deadline = time.monotonic() + self.timeout
        while time.monotonic() < deadline:
            if self.file is None:
                raise ProvisionError("QMP não conectado")
            line = self.file.readline()
            if not line:
                raise ProvisionError("QMP encerrou a conexão")
            try:
                value = json.loads(line.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                raise ProvisionError("resposta QMP inválida") from exc
            if isinstance(value, dict) and "event" not in value:
                return value
        raise ProvisionError("timeout aguardando QMP")

    def call(self, command: str, arguments: Optional[Mapping[str, Any]] = None) -> Any:
        if not re.fullmatch(r"[a-z][a-z0-9_-]+", command):
            raise ProvisionError("comando QMP inválido")
        if self.file is None:
            raise ProvisionError("QMP não conectado")
        request: Dict[str, Any] = {"execute": command}
        if arguments is not None:
            request["arguments"] = dict(arguments)
        self.file.write((_json_for_stdout(request) + "\n").encode("utf-8"))
        response = self._receive_response()
        if "error" in response:
            raise ProvisionError("QMP recusou comando")
        return response.get("return")

    def type_text(self, text: str) -> None:
        for original in text:
            shifted = original in _SHIFTED or original.isupper()
            character = original.lower() if original.isupper() else original
            key = _KEY_SYMBOLS.get(character, character)
            if len(key) == 1 and not key.isalnum():
                raise ProvisionError(f"caractere não suportado no console: {original!r}")
            keys: List[Dict[str, str]] = [{"type": "qcode", "data": key}]
            if shifted:
                keys.insert(0, {"type": "qcode", "data": "shift"})
            self.call("send-key", {"keys": keys, "hold-time": 1})
            time.sleep(0.02)


class SerialConsole:
    def __init__(self, vmid: int, socket_dir: str = "/var/run/qemu-server", timeout: float = 2.0):
        self.vmid = int(vmid)
        self.path = Path(socket_dir) / f"{self.vmid}.serial0"
        self.timeout = timeout
        self.sock: Optional[socket.socket] = None

    def __enter__(self) -> "SerialConsole":
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(str(self.path))
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self.sock is not None:
            self.sock.close()
        self.sock = None

    def send(self, text: str) -> None:
        if self.sock is None:
            raise ProvisionError("serial não conectado")
        self.sock.sendall(text.encode("utf-8"))

    def collect_until(self, markers: Sequence[str], timeout: int, limit: int = 256 * 1024) -> str:
        if self.sock is None:
            raise ProvisionError("serial não conectado")
        wanted = list(markers)
        data = bytearray()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                chunk = self.sock.recv(16 * 1024)
            except socket.timeout:
                continue
            if not chunk:
                break
            data.extend(chunk)
            if len(data) > limit:
                raise GuestOutputError("saída serial excede limite")
            text = data.decode("utf-8", errors="replace")
            if all(
                re.search(re.escape(marker) + r"-?\d+\r?\n", text)
                if marker.endswith("=") else marker in text
                for marker in wanted
            ):
                return text
        raise ProvisionError("timeout aguardando resultado no serial")


def _console_run(
    vmid: int,
    command: str,
    *,
    timeout: int,
    console_ready: bool,
    qmp_socket_dir: str = "/var/run/qemu-server",
    serial_socket_dir: str = "/var/run/qemu-server",
    result_markers: bool = True,
    serial_shell: bool = False,
) -> str:
    """Executa comando em shell root já aberto; nunca navega menus de boot."""
    if not console_ready:
        raise RefusalError("a primeira versão exige shell root aberto e --console-ready")
    nonce = secrets.token_hex(8)
    ready_marker = f"MANUS_CONSOLE_READY_{nonce}"
    rc_marker = f"MANUS_GUEST_RC_{nonce}="
    with SerialConsole(vmid, serial_socket_dir) as serial:
        if not serial_shell:
            with QMPClient(vmid, qmp_socket_dir) as qmp:
                # Somente quando o operador abriu o shell no VGA.
                qmp.type_text("stty -echo; exec bash </dev/ttyS0 >/dev/ttyS0 2>&1\n")
                time.sleep(0.2)
        # --serial-shell exige shell root já observado na serial e evita
        # injetar teclado VGA em outro terminal durante esse fluxo.
        serial.send(
            f"stty -echo; printf %s%s\\\\n 'MANUS_CONSOLE_' 'READY_{nonce}'\n"
        )
        serial.collect_until([ready_marker], timeout=30)
        serial.send(command + f"; rc=$?; printf '\\n{rc_marker}%s\\n' \"$rc\"\n")
        return serial.collect_until([rc_marker], timeout=timeout)


# ---------------------------------------------------------------------------
# Planejamento e fluxo prepare
# ---------------------------------------------------------------------------


def build_plan(request: Mapping[str, Any], *, bridge: str, storage: str, iso_volume: str, tools_storage: str, work_dir: str) -> Dict[str, Any]:
    normalized = normalize_request(request)
    return {
        "result": "plan",
        "dry_run": True,
        "source_vmid": normalized["source_vmid"],
        "vmid": normalized["vmid"],
        "hostname": normalized["hostname"],
        "name": target_name(normalized["hostname"]),
        "bridge": _validate_bridge(bridge),
        "storage": _validate_storage(storage, "storage"),
        "tools_storage": _validate_storage(tools_storage, "tools-storage"),
        "iso_volume": validate_iso_volume(iso_volume),
        "work_dir": str(_absolute_work_dir(work_dir)),
        "manifest_validation": normalized,
        "actions": [
            "preflight local qm/pvesm and source stopped/pristine",
            "qm clone --full 1 without overwrite",
            "capture UUID/MAC and set unique identity/serial with link_down=1",
            "build and attach official ISO ide2 plus auxiliary ISO ide3",
            "leave target stopped for manual ISO shell",
        ],
    }


def _absolute_work_dir(value: str) -> Path:
    path = Path(value)
    if not path.is_absolute() or path == Path("/") or path.is_symlink():
        raise ProvisionError("work-dir deve ser caminho absoluto e não symlink")
    return path


def _ensure_root() -> None:
    if os.geteuid() != 0:
        raise RefusalError("prepare/offline/apply-network exigem root no nó PVE")


def _check_dependencies() -> None:
    missing = [name for name in ("qm", "pvesm", "sha256sum") if shutil.which(name) is None]
    if shutil.which("xorriso") is None and shutil.which("genisoimage") is None:
        missing.append("xorriso|genisoimage")
    if missing:
        raise RefusalError("dependências ausentes: " + ",".join(missing))


def _load_cloudinit_reader() -> Any:
    path = SCRIPT_DIR / "truenas-cloudinit.py"
    if not path.is_file():
        raise ProvisionError("parser Cloud-Init ausente")
    spec = importlib.util.spec_from_file_location("truenas_cloudinit_reader", path)
    if spec is None or spec.loader is None:
        raise ProvisionError("não foi possível carregar o parser Cloud-Init")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def read_seed_iso(
    path: os.PathLike[str] | str,
    source_vmid: int,
    vmid: int,
    expected_mac: str,
    expected_name: str,
    validation_host: Optional[str] = None,
    validation_port: int = 53,
) -> Dict[str, Any]:
    """Delegar a leitura estrita da mídia ao parser Cloud-Init independente.

    A função é pública para testes/admin e mantém o segredo somente no objeto
    retornado em memória. O parser não é importado durante o import do host.
    """
    expected_name = target_name(_validate_cloudinit_name(expected_name))
    reader = getattr(_load_cloudinit_reader(), "read_seed_iso", None)
    if not callable(reader):
        raise ProvisionError("parser Cloud-Init não exporta read_seed_iso")
    try:
        value = reader(
            path,
            source_vmid=source_vmid,
            vmid=vmid,
            expected_mac=expected_mac,
            expected_name=expected_name,
            validation_host=validation_host,
            validation_port=validation_port,
        )
    except ProvisionError:
        raise
    except Exception as exc:
        # Parser/assinaturas nunca devem chegar ao stderr com conteúdo de
        # user-data ou senha.
        raise ProvisionError("mídia Cloud-Init inválida") from None
    if not isinstance(value, dict):
        raise ProvisionError("parser Cloud-Init retornou formato inválido")
    if value.get("username") != CI_USERNAME:
        raise ProvisionError("usuário Cloud-Init não autorizado")
    request = value.get("request")
    if not isinstance(request, dict) or set(request) != REQUEST_KEYS:
        raise ProvisionError("request Cloud-Init não possui as oito chaves")
    normalized = normalize_request(request)
    if normalized["source_vmid"] != int(source_vmid) or normalized["vmid"] != int(vmid):
        raise ProvisionError("request Cloud-Init diverge do state")
    if target_name(str(normalized["hostname"])) != str(expected_name):
        raise ProvisionError("hostname Cloud-Init diverge do target")
    kind = value.get("password_kind")
    if kind not in {"hash", "unset", "plaintext"}:
        raise ProvisionError("tipo de senha Cloud-Init inválido")
    password = value.get("password")
    if kind == "unset":
        if password is not None:
            raise ProvisionError("senha unset deve ser nula")
    elif not isinstance(password, str) or not password:
        raise ProvisionError("senha Cloud-Init ausente")
    media_hash = value.get("media_sha256")
    if not isinstance(media_hash, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", media_hash):
        raise ProvisionError("hash da mídia Cloud-Init inválido")
    # Substituir request pela forma validada sem tocar em password.
    value["request"] = {key: request[key] for key in sorted(REQUEST_KEYS)}
    value["media_sha256"] = media_hash.lower()
    return value


def _split_rbd_source(source: str) -> List[str]:
    """Separar URI RBD sem tratar ``\\:`` dentro de opções como separador."""
    parts: List[str] = []
    current: List[str] = []
    escaped = False
    for char in source[4:]:
        if escaped:
            if char not in {":", "\\"}:
                raise RefusalError("URI RBD contém escape inválido")
            current.append(char)
            escaped = False
        elif char == "\\":
            escaped = True
        elif char == ":":
            parts.append("".join(current))
            current = []
        else:
            current.append(char)
    if escaped:
        raise RefusalError("URI RBD termina com escape incompleto")
    parts.append("".join(current))
    return parts


def _validate_rbd_media_source(
    source: str,
    *,
    expected_vmid: Optional[int] = None,
    expected_volume: Optional[str] = None,
) -> str:
    if not source.startswith("rbd:"):
        raise RefusalError("URI de mídia não é RBD")
    parts = _split_rbd_source(source)
    if not parts or any(not part for part in parts):
        raise RefusalError("URI RBD vazia ou malformada")
    match = re.fullmatch(r"[A-Za-z0-9_.-]+/(vm-([0-9]+)-cloudinit)", parts[0])
    if match is None:
        raise RefusalError("URI RBD não referencia um CloudInitDrive canonical")
    volid, vmid_text = match.group(1), match.group(2)
    try:
        uri_vmid = int(vmid_text)
    except ValueError:
        raise RefusalError("VMID da URI RBD inválido") from None
    if not 100 <= uri_vmid <= 999_999_999:
        raise RefusalError("VMID da URI RBD inválido")
    if expected_vmid is not None and uri_vmid != int(expected_vmid):
        raise RefusalError("URI RBD não pertence ao VMID owned")
    if expected_volume is not None:
        expected_volid = str(expected_volume).rsplit(":", 1)[-1]
        if expected_volid != volid:
            raise RefusalError("URI RBD não corresponde ao volid Cloud-Init owned")

    seen: set[str] = set()
    for option in parts[1:]:
        if option.count("=") != 1:
            raise RefusalError("opção URI RBD inválida")
        key, value = option.split("=", 1)
        if key not in {"id", "keyring", "conf"} or key in seen or not value:
            raise RefusalError("opção URI RBD não autorizada")
        seen.add(key)
        if key == "id" and not re.fullmatch(r"[A-Za-z0-9_.@+-]+", value):
            raise RefusalError("id da URI RBD inválido")
        if key == "keyring" and not re.fullmatch(
            r"/etc/pve/priv/ceph/[A-Za-z0-9_.@+:-]+", value
        ):
            raise RefusalError("keyring da URI RBD inválido")
        if key == "conf" and value != "/etc/pve/ceph.conf":
            raise RefusalError("conf da URI RBD inválido")
    return source


def _validate_ci_media_source(
    source: str,
    *,
    expected_vmid: Optional[int] = None,
    expected_volume: Optional[str] = None,
) -> Path | str:
    """Aceitar somente raw local/block ou uma URI RBD Cloud-Init owned."""
    if not isinstance(source, str) or not source or "\x00" in source:
        raise RefusalError("pvesm retornou caminho de mídia inválido")
    if source.startswith("rbd:"):
        return _validate_rbd_media_source(
            source,
            expected_vmid=expected_vmid,
            expected_volume=expected_volume,
        )
    if re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", source) or not source.startswith("/"):
        raise RefusalError("pvesm path não pode retornar URI de protocolo")

    path = Path(source)
    try:
        info = path.lstat()
    except OSError as exc:
        raise RefusalError("pvesm path local não existe ou não é legível") from exc

    if stat.S_ISLNK(info.st_mode):
        # Links do mapper/LVM em /dev são normais; links de arquivo ou links
        # fora de /dev não são uma origem segura para o export.
        if not path.parts[:2] == ("/", "dev"):
            raise RefusalError("pvesm path não pode ser symlink de arquivo")
        try:
            resolved = path.resolve(strict=True)
            resolved_info = resolved.stat()
        except OSError as exc:
            raise RefusalError("symlink de device Cloud-Init inválido") from exc
        if not stat.S_ISBLK(resolved_info.st_mode):
            raise RefusalError("symlink Cloud-Init não resolve para device de bloco")
        return resolved
    if stat.S_ISREG(info.st_mode):
        if info.st_size > CI_MAX_MEDIA_BYTES:
            raise RefusalError("mídia Cloud-Init excede 16 MiB")
        return path
    if stat.S_ISBLK(info.st_mode):
        return path
    raise RefusalError("pvesm path não aponta para arquivo raw ou device de bloco")


def _qemu_img_info(runner: Any, source: Path | str) -> Dict[str, Any]:
    text = runner.run(
        ["qemu-img", "info", "--output=json", "-f", "raw", str(source)],
        timeout=60,
    )
    try:
        value = json.loads(text, object_pairs_hook=_strict_pairs, parse_constant=_reject_constant)
    except (ProvisionError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise ProvisionError("qemu-img info inválido") from exc
    if not isinstance(value, dict):
        raise ProvisionError("qemu-img info não é objeto")
    image_format = value.get("format")
    virtual_size = value.get("virtual-size", value.get("virtual_size"))
    if image_format != "raw":
        raise RefusalError("CloudInitDrive precisa ser imagem raw")
    if any(value.get(key) for key in ("backing-filename", "full-backing-filename", "backing_file")):
        raise RefusalError("CloudInitDrive não pode possuir backing file")
    if isinstance(virtual_size, bool) or not isinstance(virtual_size, int):
        raise ProvisionError("qemu-img não informou virtual-size inteiro")
    if virtual_size <= 0 or virtual_size > CI_MAX_MEDIA_BYTES:
        raise RefusalError("mídia Cloud-Init excede 16 MiB")
    return value


def _export_cloudinit_media(
    state: Mapping[str, Any],
    runner: Any,
    work: Path,
) -> Tuple[Path, Path, Dict[str, Any]]:
    """Exportar ide0 para uma ISO raw privada e devolver (arquivo, dir, info)."""
    cloudinit = _cloudinit_info(state)
    expected_volume = _canonical_cloudinit_volume(cloudinit["volume"], int(state["vmid"]))
    resolved = runner.pvesm_path(str(expected_volume)).strip()
    source = _validate_ci_media_source(
        resolved,
        expected_vmid=int(state["vmid"]),
        expected_volume=expected_volume,
    )
    image_info = _qemu_img_info(runner, source)
    temporary_dir = Path(tempfile.mkdtemp(prefix=".cloudinit-media-", dir=str(work)))
    os.chmod(temporary_dir, 0o700)
    output = temporary_dir / "seed.iso"
    try:
        runner.run(
            ["qemu-img", "convert", "-f", "raw", "-O", "raw", str(source), str(output)],
            timeout=180,
        )
        if not output.is_file() or output.is_symlink():
            raise ProvisionError("qemu-img não produziu mídia Cloud-Init regular")
        os.chmod(output, stat.S_IRUSR | stat.S_IWUSR)
        size = output.stat().st_size
        if size <= 0 or size > CI_MAX_MEDIA_BYTES:
            raise RefusalError("ISO temporária Cloud-Init excede 16 MiB")
        return output, temporary_dir, {"info": image_info, "size": size}
    except BaseException:
        shutil.rmtree(temporary_dir, ignore_errors=True)
        raise


def _cleanup_cloudinit_media(temporary_dir: Path) -> None:
    shutil.rmtree(temporary_dir, ignore_errors=True)


def _validate_owned_identity_only(state: Mapping[str, Any], config: Mapping[str, str]) -> None:
    target = state.get("target")
    if not isinstance(target, dict):
        raise StateError("state sem target")
    cloudinit = state.get("cloudinit")
    allow_cloudinit = isinstance(cloudinit, dict)
    bridge = state.get("bridge") or None
    if state.get("phase") == "cloned":
        bridge = _get_bridge(target.get("config", {}))
    validate_target_config(
        config,
        vmid=int(state["vmid"]),
        name=str(target.get("name")),
        product_uuid=target.get("uuid") or None,
        mac=target.get("mac") or None,
        serial=target.get("serial") or None,
        data_serial=target.get("data_serial") or None,
        bridge=bridge,
        allow_cloudinit_drive=allow_cloudinit,
        cloudinit_volume=cloudinit.get("volume") if allow_cloudinit else None,
    )


def _validate_ci_only_changes(state: Mapping[str, Any], current: Mapping[str, str]) -> None:
    target = state.get("target")
    if not isinstance(target, dict) or not isinstance(target.get("config"), dict):
        raise StateError("state Cloud-Init sem snapshot do target")
    saved = target["config"]
    keys = set(saved) | set(current)
    changed = {
        key
        for key in keys
        if not _config_values_equal(key, saved.get(key), current.get(key))
    }
    forbidden = {key for key in current if key.lower() in CI_FORBIDDEN_KEYS}
    if forbidden:
        raise RefusalError("campos Cloud-Init custom/hooks não são permitidos")
    invalid = {key for key in changed if key.lower() not in CI_MUTABLE_KEYS}
    if invalid:
        raise StateError("configuração mudou fora dos campos Cloud-Init permitidos")
    if current.get("ciuser", CI_USERNAME) != CI_USERNAME:
        raise RefusalError("ciuser deve permanecer truenas_admin")
    if current.get("citype", "nocloud") != "nocloud":
        raise RefusalError("citype deve permanecer nocloud")
    if current.get("ciupgrade", "0") not in {"0", "0,", "0,1"}:
        raise RefusalError("ciupgrade deve permanecer desativado")
    _validate_owned_identity_only(state, current)


def build_cloudinit_plan(
    *,
    source_vmid: int,
    vmid: int,
    name: str,
    bridge: str,
    storage: str,
    iso_volume: str,
    tools_storage: str,
    work_dir: str,
) -> Dict[str, Any]:
    source_vmid = _require_int(source_vmid, "source-vmid")
    vmid = _require_int(vmid, "vmid")
    if source_vmid == vmid:
        raise ProvisionError("source-vmid e vmid devem ser distintos")
    hostname = _validate_cloudinit_name(name)
    return {
        "result": "plan",
        "dry_run": True,
        "origin_request": "cloudinit",
        "source_vmid": source_vmid,
        "vmid": vmid,
        "hostname": hostname,
        "name": target_name(hostname),
        "bridge": _validate_bridge(bridge),
        "storage": _validate_storage(storage, "storage"),
        "tools_storage": _validate_storage(tools_storage, "tools-storage"),
        "iso_volume": validate_iso_volume(iso_volume),
        "work_dir": str(_absolute_work_dir(work_dir)),
        "actions": [
            "preflight root/dependencies/source stopped pristine/target free/official ISO SHA256",
            "qm clone --full 1 once with owned provenance",
            "capture unique UUID/MAC and rekey 32G disk(s), onboot=0 and NIC link_down=1",
            "set nocloud/ciuser truenas_admin/ciupgrade=0 and attach owned ide0 CloudInitDrive",
            "attach official ISO only in ide2 and set boot order=ide2",
            "leave target stopped in cloudinit_pending without starting the VM",
        ],
    }


def _cloudinit_preflight(
    *,
    source_vmid: int,
    vmid: int,
    name: str,
    bridge: str,
    storage: str,
    iso_volume: str,
    tools_storage: str,
    work_dir: Path,
    runner: Any,
    pve_config_root: Optional[str],
) -> Tuple[str, Dict[str, str], str, str]:
    source_vmid = _require_int(source_vmid, "source-vmid")
    vmid = _require_int(vmid, "vmid")
    if source_vmid == vmid:
        raise ProvisionError("source-vmid e vmid devem ser distintos")
    _validate_cloudinit_name(name)
    _validate_bridge(bridge)
    _validate_storage(storage, "storage")
    _validate_storage(tools_storage, "tools-storage")
    validate_iso_volume(iso_volume)
    ensure_target_free(vmid, pve_config_root)
    validate_source_status(runner.qm_status(source_vmid))
    source_config = parse_qm_config(runner.qm_config(source_vmid))
    validate_source_config(source_config, source_vmid)
    official_path = runner.pvesm_path(iso_volume)
    official_hash = verify_official_iso(official_path)
    return target_name(name), source_config, official_path, official_hash


def _cloudinit_refresh(state: Dict[str, Any], state_path: Path, runner: Any) -> Dict[str, str]:
    config = parse_qm_config(runner.qm_config(int(state["vmid"])))
    _refresh_target_state(state, config)
    _sync_cloudinit_alias(state)
    atomic_write_json(state_path, state)
    return config


def _run_create_cloudinit(
    *,
    source_vmid: int,
    vmid: int,
    name: str,
    bridge: str,
    storage: str,
    iso_volume: str,
    tools_storage: str,
    work_dir: str,
    runner: Optional[Any] = None,
    pve_config_root: Optional[str] = None,
    apply: bool = False,
) -> Dict[str, Any]:
    plan = build_cloudinit_plan(
        source_vmid=source_vmid,
        vmid=vmid,
        name=name,
        bridge=bridge,
        storage=storage,
        iso_volume=iso_volume,
        tools_storage=tools_storage,
        work_dir=work_dir,
    )
    if not apply:
        return plan
    _ensure_root()
    _check_dependencies()
    runner = runner or CommandRunner()
    work = _absolute_work_dir(work_dir)
    work.mkdir(parents=True, exist_ok=True)
    os.chmod(work, 0o700)
    state_path = _state_path(work)
    with ProcessLock(work / ".lock"):
        state: Optional[Dict[str, Any]] = None
        try:
            target_name_value, source_config, official_path, official_hash = _cloudinit_preflight(
                source_vmid=source_vmid,
                vmid=vmid,
                name=name,
                bridge=bridge,
                storage=storage,
                iso_volume=iso_volume,
                tools_storage=tools_storage,
                work_dir=work,
                runner=runner,
                pve_config_root=pve_config_root,
            )
            if state_path.exists():
                # Não há --resume nem adoção: um state existente é a única
                # autoridade de ownership e nunca se reconstrói sobre clone.
                raise StateError("work-dir já contém state; não adotar ou repetir clone Cloud-Init")
            state = _base_cloudinit_state(
                source_vmid=int(source_vmid),
                vmid=int(vmid),
                name=name,
                bridge=bridge,
                storage=storage,
                iso_volume=iso_volume,
                tools_storage=tools_storage,
                source_config=source_config,
                official_iso_path=official_path,
                official_iso_hash=official_hash,
            )
            state["work_dir"] = str(work)
            atomic_write_json(state_path, state)

            runner.run(
                [
                    "qm",
                    "clone",
                    str(source_vmid),
                    str(vmid),
                    "--full",
                    "1",
                    "--storage",
                    storage,
                    "--name",
                    target_name_value,
                ],
                timeout=600,
            )
            _require_stopped(int(vmid), runner)
            config = parse_qm_config(runner.qm_config(int(vmid)))
            clone_uuid = _get_uuid(config)
            clone_mac = _get_mac(config)
            if not clone_uuid or not clone_mac:
                raise StateError("qm clone não forneceu UUID/MAC recuperáveis")
            source_bridge = _get_bridge(source_config)
            source_serial = f"{EXPECTED_SOURCE_SERIAL_PREFIX}{source_vmid}"
            validate_target_config(
                config,
                vmid=int(vmid),
                name=target_name_value,
                product_uuid=clone_uuid,
                mac=clone_mac,
                serial=source_serial,
                data_serial=_get_disk_serial(source_config, "scsi1"),
                bridge=source_bridge,
            )
            state["phase"] = "cloned"
            _refresh_target_state(state, config)
            atomic_write_json(state_path, state)

            new_uuid = str(uuid.uuid4())
            new_mac = _random_mac(_get_mac(source_config))
            _validate_owned_identity_only(state, config)
            runner.qm_set(int(vmid), "--smbios1", f"uuid={new_uuid}")
            config = _cloudinit_refresh(state, state_path, runner)
            if _get_uuid(config) != new_uuid.lower():
                raise StateError("qm não confirmou UUID Cloud-Init gerado")

            _validate_owned_identity_only(state, config)
            net = f"virtio={new_mac},bridge={bridge},firewall=1,link_down=1"
            runner.qm_set(int(vmid), "--net0", net)
            config = _cloudinit_refresh(state, state_path, runner)
            if _get_mac(config) != new_mac.lower() or _get_bridge(config) != bridge:
                raise StateError("qm não confirmou MAC/bridge Cloud-Init gerados")

            _validate_owned_identity_only(state, config)
            serial = f"{EXPECTED_SOURCE_SERIAL_PREFIX}{vmid}"
            runner.qm_set(int(vmid), "--scsi0", source_disk_with_serial(config, serial))
            config = _cloudinit_refresh(state, state_path, runner)
            validate_only_serial_changed(source_config["scsi0"], config["scsi0"], serial)

            source_data_serial = _get_disk_serial(source_config, "scsi1")
            if source_data_serial is not None:
                data_serial = f"{EXPECTED_DATA_SERIAL_PREFIX}{vmid}"
                _validate_owned_identity_only(state, config)
                if _disk_size(config.get("scsi1", "")) != "32G":
                    raise RefusalError("clone alterou o tamanho do scsi1")
                runner.qm_set(int(vmid), "--scsi1", disk_with_serial(config, "scsi1", data_serial))
                config = _cloudinit_refresh(state, state_path, runner)
                validate_only_serial_changed(source_config["scsi1"], config["scsi1"], data_serial)

            for option, value in (("--onboot", "0"), ("--agent", "0"), ("--serial0", "socket"),
                                  ("--ciuser", CI_USERNAME), ("--citype", "nocloud"),
                                  ("--ciupgrade", "0")):
                _validate_owned_identity_only(state, config)
                runner.qm_set(int(vmid), option, value)
                config = _cloudinit_refresh(state, state_path, runner)

            state["target"]["uuid"] = new_uuid.lower()
            state["target"]["mac"] = new_mac.lower()
            state["target"]["serial"] = serial
            state["target"]["data_serial"] = (
                f"{EXPECTED_DATA_SERIAL_PREFIX}{vmid}" if source_data_serial is not None else None
            )
            ci = _cloudinit_info(state)
            ci_volume = str(ci["volume"])
            _validate_owned_identity_only(state, config)
            if any(key in config for key in ("ide0", "ide2", "ide3")):
                raise StateError("clone já possui slot reservado de mídia")
            _require_stopped(int(vmid), runner)
            runner.run(
                [
                    "qm",
                    "set",
                    str(vmid),
                    "--ide0",
                    ci_volume,
                    "--ide2",
                    f"{iso_volume},media=cdrom",
                ],
                timeout=60,
            )
            config = parse_qm_config(runner.qm_config(int(vmid)))
            _require_stopped(int(vmid), runner)
            canonical_ci_volume = _validate_cloudinit_drive(
                config.get("ide0", ""),
                vmid=int(vmid),
                storage=storage,
            )
            ci["volume"] = canonical_ci_volume
            _sync_cloudinit_alias(state)
            # O shorthand foi somente um pedido de alocação. A partir deste
            # read-back, todos os pvesm path/guards usam o volid owned real.
            atomic_write_json(state_path, state)
            _validate_cloudinit_cdrom(config.get("ide2", ""), iso_volume)
            expected_media = dict(state["target"]["config"])
            expected_media.update(
                {
                    "ide0": config["ide0"],
                    "ide2": config["ide2"],
                }
            )
            transient = dict(config)
            transient["boot"] = state["target"]["config"].get("boot", "order=scsi0")
            if not _configs_equal_redacted(expected_media, transient):
                raise StateError("anexação Cloud-Init alterou configuração não autorizada")
            runner.qm_set(int(vmid), "--boot", "order=ide2")
            config = _cloudinit_refresh(state, state_path, runner)
            _require_stopped(int(vmid), runner)
            validate_target_config(
                config,
                vmid=int(vmid),
                name=target_name_value,
                product_uuid=new_uuid,
                mac=new_mac,
                serial=serial,
                data_serial=state["target"].get("data_serial"),
                bridge=bridge,
                require_offline_iso=True,
                allow_cloudinit_drive=True,
                cloudinit_volume=canonical_ci_volume,
            )
            if config.get("boot") != "order=ide2":
                raise StateError("boot Cloud-Init deve ser exclusivamente ide2")
            _refresh_target_state(state, config)
            state["phase"] = "cloudinit_pending"
            state["boot_guard"] = {"never_started": True, "marker": "not_started"}
            state["output"] = {"state": str(state_path), "target_vmid": int(vmid), "target_name": target_name_value}
            _sync_cloudinit_alias(state)
            atomic_write_json(state_path, state)
            return {
                "result": "cloudinit_created",
                "phase": state["phase"],
                "state": str(state_path),
                "vmid": int(vmid),
                "name": target_name_value,
            }
        except BaseException as exc:
            if state is not None:
                _write_failure(state_path, state, exc)
            raise


def create_cloudinit(**kwargs: Any) -> Dict[str, Any]:
    """API pública equivalente ao subcomando ``create-cloudinit``."""
    return _run_create_cloudinit(**kwargs)


_RECOVERY_FAILURE_MESSAGE = "ide0 CloudInitDrive deve ser media=cdrom,size=4M"


def _validate_cloudinit_recovery_state(state: Mapping[str, Any], state_path: Path) -> Dict[str, Any]:
    """Validar o único registro failed que pode receber recuperação operacional."""
    if state.get("phase") != "failed":
        raise StateError("recover-cloudinit-create exige state na fase failed")
    if state.get("origin_request") != "cloudinit":
        raise StateError("state failed não pertence ao fluxo Cloud-Init GUI")
    vmid = state.get("vmid")
    source_vmid = state.get("source_vmid")
    if (
        isinstance(vmid, bool)
        or not isinstance(vmid, int)
        or isinstance(source_vmid, bool)
        or not isinstance(source_vmid, int)
        or vmid == source_vmid
    ):
        raise StateError("state failed possui VMIDs inválidos")
    ownership = state.get("ownership")
    if ownership != {
        "kind": "truenas-provision-clone/cloudinit",
        "vmid": vmid,
        "source_vmid": source_vmid,
    }:
        raise StateError("state failed não prova ownership Cloud-Init")
    saved_work = state.get("work_dir")
    if not isinstance(saved_work, str) or Path(saved_work).resolve() != state_path.parent:
        raise StateError("state failed não pertence ao work-dir do state")
    error = state.get("error")
    if not isinstance(error, dict) or error.get("type") != "StateError" or error.get("message") != _RECOVERY_FAILURE_MESSAGE:
        raise StateError("state failed não contém a falha CloudInitDrive recuperável")
    if not isinstance(state.get("failed_utc"), str) or not state.get("failed_utc"):
        raise StateError("state failed não contém failed_utc")
    if "recovery_metadata" in state:
        raise StateError("state já possui tentativa de recuperação registrada")

    boot_guard = state.get("boot_guard")
    if (
        not isinstance(boot_guard, dict)
        or set(boot_guard) != {"never_started", "marker"}
        or boot_guard.get("never_started") is not True
        or boot_guard.get("marker") != "not_started"
    ):
        raise StateError("state não prova never_started com marcador explícito")
    ci = _cloudinit_info(state)
    if set(ci) != {
        "volume",
        "username",
        "frozen",
        "media_sha256",
        "config_integrity",
        "request",
        "password_kind",
        "boot_marker",
    }:
        raise StateError("state Cloud-Init contém campos inesperados antes da recuperação")
    if state.get("ci_state") != dict(ci):
        raise StateError("alias Cloud-Init diverge do state owned")
    expected_shorthand = f"{state.get('storage')}:cloudinit"
    if (
        ci.get("volume") != expected_shorthand
        or ci.get("frozen") is not False
        or ci.get("media_sha256") is not None
        or ci.get("config_integrity") is not None
        or ci.get("request") is not None
        or ci.get("password_kind") is not None
        or ci.get("boot_marker") != "not_started"
    ):
        raise StateError("state Cloud-Init já possui progresso e não é recuperável")
    if (
        state.get("request") is not None
        or state.get("manifest") != {}
        or state.get("manifest_sha256") is not None
        or state.get("tools_iso") != {}
        or state.get("hashes") != {}
        or state.get("output") != {}
    ):
        raise StateError("state Cloud-Init já possui request, mídia ou progresso")

    target = state.get("target")
    if not isinstance(target, dict) or target.get("vmid") != vmid or not isinstance(target.get("config"), dict):
        raise StateError("state failed sem snapshot owned do target")
    saved_config = target["config"]
    if not saved_config:
        raise StateError("snapshot failed do target vazio")
    if any(key in saved_config for key in ("ide0", "ide2", "ide3")):
        raise StateError("snapshot failed já contém mídia; não é a falha conhecida")
    if target.get("ide0") is not None or target.get("ide2") is not None or target.get("ide3") is not None:
        raise StateError("snapshot failed registra mídia inesperada")
    for key, value in _target_snapshot(saved_config).items():
        if not _config_values_equal(key, target.get(key), value):
            raise StateError(f"snapshot failed do target diverge: {key}")
    source = state.get("source")
    if not isinstance(source, dict) or source.get("vmid") != source_vmid or not isinstance(source.get("config"), dict):
        raise StateError("state failed sem snapshot da source")
    official = state.get("official_iso")
    if not isinstance(official, dict) or official.get("volume") != state.get("iso_volume"):
        raise StateError("state failed sem ISO oficial owned")
    if state.get("storage") is None or state.get("iso_volume") is None:
        raise StateError("state failed sem storage/ISO owned")
    if saved_config.get("boot") != "order=scsi0":
        raise StateError("snapshot failed não possui boot source order=scsi0")
    return {
        "ci": ci,
        "target": target,
        "saved_config": saved_config,
        "source": source,
        "official": official,
        "vmid": int(vmid),
        "source_vmid": int(source_vmid),
        "canonical_volume": f"{state['storage']}:vm-{int(vmid)}-cloudinit",
    }


def _validate_cloudinit_recovery_config(
    state: Mapping[str, Any],
    config: Mapping[str, str],
    *,
    allowed_boot: Sequence[str],
) -> str:
    """Validar configuração atual permitindo diferenças somente nos três campos da retomada."""
    target = state.get("target")
    if not isinstance(target, dict) or not isinstance(target.get("config"), dict):
        raise StateError("state failed sem snapshot owned do target")
    saved = target["config"]
    vmid = int(state["vmid"])
    canonical_volume = f"{state['storage']}:vm-{vmid}-cloudinit"
    for key in set(saved) | set(config):
        if key in {"ide0", "ide2", "boot"}:
            continue
        if not _config_values_equal(key, saved.get(key), config.get(key)):
            raise StateError(f"configuração recovery mudou campo não autorizado: {key}")
    if config.get("boot") not in set(allowed_boot):
        raise StateError("boot da recuperação não está no conjunto PVE esperado")
    canonical = _validate_cloudinit_drive(
        config.get("ide0", ""),
        vmid=vmid,
        storage=str(state["storage"]),
        expected_volume=canonical_volume,
    )
    _validate_cloudinit_cdrom(config.get("ide2", ""), str(state["iso_volume"]))
    validation_config = dict(config)
    validation_config["boot"] = "order=scsi0"
    validate_target_config(
        validation_config,
        vmid=vmid,
        name=str(target.get("name")),
        product_uuid=target.get("uuid") or None,
        mac=target.get("mac") or None,
        serial=target.get("serial") or None,
        data_serial=target.get("data_serial") or None,
        bridge=state.get("bridge") or None,
        allow_cloudinit_drive=True,
        cloudinit_volume=canonical_volume,
    )
    return canonical


def _validate_recovery_cloudinit_media(state: Mapping[str, Any], runner: Any, canonical_volume: str) -> Dict[str, Any]:
    """Resolver o volid owned e validar o tamanho físico, sem exportar nem ler seed."""
    resolved = str(runner.pvesm_path(canonical_volume)).strip()
    source = _validate_ci_media_source(
        resolved,
        expected_vmid=int(state["vmid"]),
        expected_volume=canonical_volume,
    )
    info = _qemu_img_info(runner, source)
    if info.get("virtual-size") != 4 * 1024 * 1024 and info.get("virtual_size") != 4 * 1024 * 1024:
        raise RefusalError("CloudInitDrive da recuperação deve possuir virtual-size exatamente 4MiB")
    return info


def recover_cloudinit_create(
    state_file: os.PathLike[str] | str,
    *,
    apply: bool = False,
    confirm_never_started: bool = False,
    runner: Optional[Any] = None,
) -> Dict[str, Any]:
    """Completar somente a falha conhecida após clone, rekey e anexação de mídias."""
    state_path = Path(state_file).resolve()
    state = read_state(state_path)
    _validate_cloudinit_recovery_state(state, state_path)
    if not apply:
        return {
            "result": "plan",
            "dry_run": True,
            "recovery": "cloudinit_create_failed_boot_only",
            "state": str(state_path),
            "phase": state["phase"],
            "vmid": int(state["vmid"]),
            "name": state["target"]["name"],
            "actions": [
                "confirmar source pristine/stopped, target stopped e snapshot owned exato",
                "validar ISO oficial e CloudInitDrive raw de exatamente 4MiB",
                "salvar backup exclusivo do state failed",
                "executar somente qm set target --boot order=ide2 e validar read-back",
            ],
        }
    if confirm_never_started is not True:
        raise RefusalError("recover-cloudinit-create exige --confirm-never-started explícito")
    _ensure_root()
    runner = runner or CommandRunner()
    work = state_path.parent
    mutation_started = False
    with ProcessLock(work / ".lock"):
        state = read_state(state_path)
        details = _validate_cloudinit_recovery_state(state, state_path)
        try:
            _validate_cloudinit_source_unchanged(state, runner)
            _require_stopped(details["vmid"], runner)
            current = parse_qm_config(runner.qm_config(details["vmid"]))
            canonical = _validate_cloudinit_recovery_config(
                state,
                current,
                allowed_boot=("order=scsi0", "order=scsi0;ide2"),
            )
            _validate_recovery_cloudinit_media(state, runner, canonical)

            snapshot_path = work / "recovery-failed-state.json"
            snapshot_content = state_path.read_bytes()
            _write_exclusive_snapshot(snapshot_path, snapshot_content)
            original_error = dict(state["error"])
            recovery_metadata: Dict[str, Any] = {
                "action": "recover-cloudinit-create",
                "kind": "operational_recovery",
                "original_error": original_error,
                "original_failed_utc": state["failed_utc"],
                "audit_path": str(snapshot_path),
                "failed_snapshot": str(snapshot_path),
                "confirm_never_started": True,
                "preflight_config": _redact_config(current),
            }
            state["recovery_metadata"] = recovery_metadata
            # A fase permanece failed até a mutação única e seu read-back
            # concluírem. Isto mantém o checkpoint pré-boot honesto.
            atomic_write_json(state_path, state)

            mutation_started = True
            runner.qm_set(details["vmid"], "--boot", "order=ide2")
            _require_stopped(details["vmid"], runner)
            readback = parse_qm_config(runner.qm_config(details["vmid"]))
            expected_readback = dict(current)
            expected_readback["boot"] = "order=ide2"
            if not _configs_equal_redacted(expected_readback, readback):
                raise StateError("read-back da recuperação alterou configuração não autorizada")
            canonical = _validate_cloudinit_recovery_config(
                state,
                readback,
                allowed_boot=("order=ide2",),
            )
            ci = _cloudinit_info(state)
            ci["volume"] = canonical
            _sync_cloudinit_alias(state)
            recovery_metadata["readback_config"] = _redact_config(readback)
            recovery_metadata["completed_utc"] = _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat()
            _refresh_target_state(state, readback)
            state["phase"] = "cloudinit_pending"
            state["output"] = {
                "state": str(state_path),
                "target_vmid": details["vmid"],
                "target_name": state["target"]["name"],
                "recovery_audit": str(snapshot_path),
            }
            _sync_cloudinit_alias(state)
            atomic_write_json(state_path, state)
            return {
                "result": "cloudinit_create_recovered",
                "phase": state["phase"],
                "state": str(state_path),
                "vmid": details["vmid"],
                "name": state["target"]["name"],
            }
        except BaseException as exc:
            if mutation_started:
                _write_failure(state_path, state, exc)
            raise


def _validate_cloudinit_pending_state(
    state: Mapping[str, Any],
    config: Mapping[str, str],
    runner: Any,
    *,
    allow_frozen: bool = False,
) -> Dict[str, str]:
    _phase_guard(state, {"cloudinit_pending"})
    ci = _cloudinit_info(state)
    if ci.get("frozen") and not allow_frozen:
        raise StateError("state Cloud-Init já foi congelado; não regenerar mídia")
    marker = state.get("boot_guard")
    if not isinstance(marker, dict) or marker.get("never_started") is not True or marker.get("marker") != "not_started":
        raise StateError("state não prova que o target nunca foi iniciado")
    _require_stopped(int(state["vmid"]), runner)
    if "ide3" in config:
        raise RefusalError("ide3 permanece reservado até estabilizar Cloud-Init")
    _validate_ci_only_changes(state, config)
    if config.get("ide0", "").split(",", 1)[0] != ci.get("volume"):
        raise StateError("CloudInitDrive owned não está em ide0")
    if config.get("ide2", "").split(",", 1)[0] != state.get("iso_volume"):
        raise StateError("ISO oficial owned não está em ide2")
    if config.get("boot") != "order=ide2":
        raise StateError("prepare-cloudinit exige boot exclusivo ide2")
    return config


def _validate_cloudinit_source_unchanged(state: Mapping[str, Any], runner: Any) -> None:
    source = state.get("source")
    if not isinstance(source, dict) or not isinstance(source.get("config"), dict):
        raise StateError("state Cloud-Init sem snapshot da source")
    source_vmid = int(state["source_vmid"])
    validate_source_status(runner.qm_status(source_vmid))
    current = parse_qm_config(runner.qm_config(source_vmid))
    if not _configs_equal_redacted(source["config"], current):
        raise StateError("source mudou desde create-cloudinit")
    validate_source_config(current, source_vmid)
    official = state.get("official_iso")
    if not isinstance(official, dict) or official.get("volume") != state.get("iso_volume"):
        raise StateError("state não contém ISO oficial owned")
    path = runner.pvesm_path(str(state["iso_volume"]))
    if str(official.get("path")) != str(path):
        raise StateError("caminho da ISO oficial mudou")
    actual = verify_official_iso(path)
    if actual.lower() != str(official.get("sha256", "")).lower():
        raise StateError("hash da ISO oficial mudou")


def _validate_seed_request(state: Mapping[str, Any], seed: Mapping[str, Any]) -> Dict[str, Any]:
    request = seed.get("request")
    if not isinstance(request, dict) or set(request) != REQUEST_KEYS:
        raise ProvisionError("request Cloud-Init inválido")
    normalized = normalize_request(request)
    if normalized["source_vmid"] != int(state["source_vmid"]) or normalized["vmid"] != int(state["vmid"]):
        raise StateError("request Cloud-Init diverge do clone owned")
    if target_name(str(normalized["hostname"])) != str(state["target"]["name"]):
        raise StateError("hostname Cloud-Init diverge do target owned")
    return {key: request[key] for key in sorted(REQUEST_KEYS)}


def _canonical_frozen_request(value: Any, label: str) -> Dict[str, Any]:
    """Validar novamente um request persistido antes de qualquer exceção de hash."""
    if not isinstance(value, dict) or set(value) != REQUEST_KEYS:
        raise StateError(f"{label} não possui as oito chaves")
    try:
        normalize_request(value)
    except ProvisionError:
        raise StateError(f"{label} inválido") from None
    return {key: value[key] for key in sorted(REQUEST_KEYS)}


def _validate_frozen_cloudinit_request(
    state: Mapping[str, Any], ci: Mapping[str, Any], seed: Mapping[str, Any]
) -> Dict[str, Any]:
    """Exigir igualdade exata entre seed, ``cloudinit.request`` e ``state.request``."""
    seed_request = _validate_seed_request(state, seed)
    ci_request = _canonical_frozen_request(ci.get("request"), "request cloudinit congelado")
    state_request = _canonical_frozen_request(state.get("request"), "request state congelado")
    if seed_request != ci_request or ci_request != state_request:
        raise StateError("request Cloud-Init mudou após o congelamento")
    return seed_request


def _validate_cloudinit_read_credentials(ci: Mapping[str, Any], seed: Mapping[str, Any]) -> str:
    """Validar identidade/tipo da credencial sem persistir ou comparar segredos em logs."""
    if ci.get("username") != CI_USERNAME or seed.get("username") != CI_USERNAME:
        raise StateError("usuário Cloud-Init mudou após o congelamento")
    frozen_kind = ci.get("password_kind")
    seed_kind = seed.get("password_kind")
    if frozen_kind not in {"hash", "unset", "plaintext"} or seed_kind not in {
        "hash",
        "unset",
        "plaintext",
    }:
        raise StateError("metadados de credencial Cloud-Init inválidos")
    if seed_kind != frozen_kind:
        raise StateError("metadados de credencial Cloud-Init mudaram")
    password = seed.get("password")
    if seed_kind == "unset":
        if password is not None:
            raise StateError("senha unset deve ser nula")
    elif not isinstance(password, str) or not password:
        raise StateError("senha Cloud-Init ausente")
    return str(seed_kind)


def _validate_frozen_cloudinit_media_size(ci: Mapping[str, Any], media_meta: Mapping[str, Any]) -> None:
    """Exigir o mesmo tamanho real e manter os limites raw já verificados pelo qemu-img."""
    frozen_size = ci.get("media_size")
    current_size = media_meta.get("size")
    valid_size = lambda value: (
        isinstance(value, int) and not isinstance(value, bool) and 0 < value <= CI_MAX_MEDIA_BYTES
    )
    if not valid_size(frozen_size):
        raise StateError("state não contém media_size raw inteiro congelado")
    if not valid_size(current_size):
        raise StateError("mídia Cloud-Init possui tamanho raw inválido")
    if current_size != frozen_size:
        raise StateError("tamanho da mídia Cloud-Init mudou")

    info = media_meta.get("info")
    if not isinstance(info, dict) or info.get("format") != "raw":
        raise StateError("CloudInitDrive não permaneceu raw")
    virtual_size = info.get("virtual-size", info.get("virtual_size"))
    if (
        isinstance(virtual_size, bool)
        or not isinstance(virtual_size, int)
        or virtual_size <= 0
        or virtual_size > CI_MAX_MEDIA_BYTES
    ):
        raise StateError("virtual-size raw da mídia Cloud-Init inválido")
    if any(info.get(key) for key in ("backing-filename", "full-backing-filename", "backing_file")):
        raise StateError("CloudInitDrive não pode possuir backing file")


def _validate_cloudinit_cdrom(value: str, expected_volume: str) -> None:
    volume, options = _split_options(value)
    fields = _options_map(options)
    if volume != expected_volume or fields.get("media") != "cdrom" or set(fields) - {"media", "size"}:
        raise StateError("CDROM Cloud-Init diverge do volume/opções solicitados")
    if "size" in fields and not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?[KMGT]?", fields["size"]):
        raise StateError("tamanho de CDROM Cloud-Init inválido")


def _validate_cloudinit_tools_attachment(
    state: Mapping[str, Any],
    before: Mapping[str, str],
    current: Mapping[str, str],
    tools_volume: str,
) -> None:
    ci = _cloudinit_info(state)
    expected = dict(before)
    _validate_cloudinit_cdrom(current.get("ide3", ""), tools_volume)
    expected["ide3"] = current["ide3"]
    expected["boot"] = "order=ide2"
    if not _configs_equal_redacted(expected, current):
        raise StateError("anexação da ISO auxiliar alterou configuração não autorizada")
    validate_target_config(
        current,
        vmid=int(state["vmid"]),
        name=str(state["target"]["name"]),
        product_uuid=state["target"].get("uuid"),
        mac=state["target"].get("mac"),
        serial=state["target"].get("serial"),
        data_serial=state["target"].get("data_serial"),
        bridge=state.get("bridge"),
        require_offline_iso=True,
        allow_cloudinit_drive=True,
        cloudinit_volume=ci["volume"],
    )


def _cloudinit_public_error(exc: BaseException, secret: Optional[str] = None) -> BaseException:
    """Produzir erro seguro para state/CLI sem apagar classes de guard úteis."""
    message = str(exc)
    if secret:
        message = message.replace(secret, "<redacted>")
    if isinstance(exc, (StateError, RefusalError, ProvisionError, CommandError, GuestOutputError)):
        if isinstance(exc, StateError):
            return StateError(message)
        if isinstance(exc, RefusalError):
            return RefusalError(message)
        if isinstance(exc, CommandError):
            return CommandError("comando Cloud-Init falhou")
        if isinstance(exc, GuestOutputError):
            return GuestOutputError("resultado Cloud-Init inválido")
        return ProvisionError(message if message else "preparo Cloud-Init falhou")
    return ProvisionError("preparo Cloud-Init falhou")


def _run_prepare_cloudinit(
    state_file: str,
    *,
    validation_host: Optional[str] = None,
    validation_port: int = 53,
    apply: bool = False,
    runner: Optional[Any] = None,
) -> Dict[str, Any]:
    if isinstance(validation_port, bool) or not isinstance(validation_port, int) or not 1 <= validation_port <= 65535:
        raise ProvisionError("validation-port deve estar entre 1 e 65535")
    state_path = Path(state_file).resolve()
    state = read_state(state_path)
    _cloudinit_info(state)
    if not apply:
        return {
            "result": "plan",
            "dry_run": True,
            "origin_request": "cloudinit",
            "state": str(state_path),
            "phase": state.get("phase"),
            "actions": [
                "confirmar target stopped/owned e source unchanged",
                "qm cloudinit update sem expor segredo em argv",
                "exportar ide0 por qemu-img para ISO raw privada <=16MiB",
                "validar request NoCloud e congelar payload/config/media",
                "gerar/anexar ISO auxiliar em ide3 sem repetir clone",
            ],
        }
    _ensure_root()
    _check_dependencies()
    runner = runner or CommandRunner()
    work = state_path.parent
    secret: Optional[str] = None
    with ProcessLock(work / ".lock"):
        state = read_state(state_path)
        try:
            _cloudinit_info(state)
            config = parse_qm_config(runner.qm_config(int(state["vmid"])))
            _validate_cloudinit_pending_state(state, config, runner)
            _validate_cloudinit_source_unchanged(state, runner)
            # A única mutação antes da leitura real é a operação nativa do PVE;
            # nenhum valor de cipassword entra nos argumentos.
            runner.run(["qm", "cloudinit", "update", str(state["vmid"])], timeout=180)
            config = parse_qm_config(runner.qm_config(int(state["vmid"])))
            _validate_cloudinit_pending_state(state, config, runner)

            output_path, temporary_dir, media_meta = _export_cloudinit_media(state, runner, work)
            try:
                try:
                    seed = read_seed_iso(
                        output_path,
                        int(state["source_vmid"]),
                        int(state["vmid"]),
                        str(state["target"]["mac"]),
                        str(state["target"]["name"]),
                        validation_host=validation_host,
                        validation_port=validation_port,
                    )
                except BaseException:
                    raise ProvisionError("mídia Cloud-Init inválida") from None
                secret = seed.get("password") if isinstance(seed.get("password"), str) else None
                request = _validate_seed_request(state, seed)
                normalized = normalize_request(request)
                manifest = materialize_manifest(
                    normalized,
                    str(state["target"]["uuid"]),
                    str(state["target"]["mac"]),
                )
                media_hash = str(seed["media_sha256"]).lower()
                if not re.fullmatch(r"[0-9a-f]{64}", media_hash):
                    raise ProvisionError("hash de mídia Cloud-Init inválido")
                ci = _cloudinit_info(state)
                frozen = {
                    "volume": ci["volume"],
                    "username": CI_USERNAME,
                    "frozen": True,
                    "media_sha256": media_hash,
                    "image_data_sha256": media_hash,
                    "media_size": int(media_meta["size"]),
                    "config_integrity": _ci_config_integrity(config),
                    "request": request,
                    "password_kind": seed.get("password_kind"),
                    "boot_marker": "not_started",
                }
                state["cloudinit"] = frozen
                _sync_cloudinit_alias(state)
                state["request"] = request
                state["manifest"] = manifest
                state["manifest_sha256"] = manifest_digest(manifest)
                atomic_write_json(state_path, state)
            finally:
                _cleanup_cloudinit_media(temporary_dir)

            tools = build_aux_iso(
                work_dir=work,
                vmid=int(state["vmid"]),
                manifest=state["manifest"],
                tools_storage=str(state["tools_storage"]),
                datadisk_serial=state["target"].get("data_serial"),
                runner=runner,
            )
            state["tools_iso"] = tools
            state["hashes"] = {
                "manifest": state["manifest_sha256"],
                "tools_iso": tools["sha256"],
                **tools["files"],
            }
            atomic_write_json(state_path, state)

            config = parse_qm_config(runner.qm_config(int(state["vmid"])))
            _validate_cloudinit_pending_state(state, config, runner, allow_frozen=True)
            before = dict(config)
            runner.run(
                ["qm", "set", str(state["vmid"]), "--ide3", f"{tools['volume']},media=cdrom"],
                timeout=60,
            )
            config = parse_qm_config(runner.qm_config(int(state["vmid"])))
            _require_stopped(int(state["vmid"]), runner)
            # PVE pode acrescentar ide3 ao boot durante a chamada de mídia;
            # normalize em chamada isolada, sem jamais iniciar a VM.
            runner.qm_set(int(state["vmid"]), "--boot", "order=ide2")
            config = parse_qm_config(runner.qm_config(int(state["vmid"])))
            _require_stopped(int(state["vmid"]), runner)
            _validate_cloudinit_tools_attachment(state, before, config, str(tools["volume"]))
            _refresh_target_state(state, config)
            state["phase"] = "tools_attached"
            state["output"] = {
                "state": str(state_path),
                "target_vmid": int(state["vmid"]),
                "target_name": state["target"]["name"],
            }
            _sync_cloudinit_alias(state)
            atomic_write_json(state_path, state)
            return {
                "result": "cloudinit_prepared",
                "phase": state["phase"],
                "state": str(state_path),
                "vmid": int(state["vmid"]),
                "name": state["target"]["name"],
            }
        except BaseException as exc:
            safe = _cloudinit_public_error(exc, secret)
            _write_failure(state_path, state, safe)
            if safe is not exc:
                raise safe from None
            raise


def prepare_cloudinit(**kwargs: Any) -> Dict[str, Any]:
    """API pública equivalente ao subcomando ``prepare-cloudinit``."""
    return _run_prepare_cloudinit(**kwargs)


def read_cloudinit_seed(state_path: os.PathLike[str] | str, runner: Optional[Any] = None) -> Dict[str, Any]:
    """Ler novamente a mídia NoCloud congelada, sem ``qm cloudinit update``.

    O retorno contém a senha somente na memória do chamador. Nenhuma parte do
    objeto é serializada pelo host e o método exige state estabilizado,
    snapshot owned, fingerprint de configuração e hash de mídia inalterado,
    exceto quando o PVE reconstrói uma mídia sem credencial: nesse único caso,
    o conteúdo NoCloud estrito e o tamanho raw congelado precisam ser iguais.
    """
    path = Path(state_path).resolve()
    state = read_state(path)
    ci = _cloudinit_info(state)
    if state.get("phase") not in {"tools_attached", "identity_prepared", "network_applied"}:
        raise StateError("state ainda não possui mídia Cloud-Init congelada")
    if ci.get("frozen") is not True or not re.fullmatch(r"[0-9a-f]{64}", str(ci.get("media_sha256", ""))):
        raise StateError("state não contém fingerprint congelado da mídia Cloud-Init")
    runner = runner or CommandRunner()
    config = parse_qm_config(runner.qm_config(int(state["vmid"])))
    validate_owned_state(state, config)
    if _ci_config_integrity(config) != ci.get("config_integrity"):
        raise StateError("configuração Cloud-Init mudou após o congelamento")
    output_path, temporary_dir, media_meta = _export_cloudinit_media(state, runner, path.parent)
    try:
        frozen_request = ci.get("request")
        validation = frozen_request.get("validation", {}) if isinstance(frozen_request, dict) else {}
        validation_host = validation.get("tcp_host") if isinstance(validation, dict) else None
        validation_port = validation.get("tcp_port", 53) if isinstance(validation, dict) else 53
        seed = read_seed_iso(
            output_path,
            int(state["source_vmid"]),
            int(state["vmid"]),
            str(state["target"]["mac"]),
            str(state["target"]["name"]),
            validation_host=validation_host,
            validation_port=validation_port,
        )
        # Validar primeiro o conteúdo estrito e os metadados de credencial. A
        # ordem é intencional: só um seed semanticamente idêntico e sem senha
        # pode seguir para a exceção de bytes reconstruídos pelo PVE.
        _validate_frozen_cloudinit_request(state, ci, seed)
        password_kind = _validate_cloudinit_read_credentials(ci, seed)
        _validate_frozen_cloudinit_media_size(ci, media_meta)

        media_hash = str(seed.get("media_sha256", "")).lower()
        if not re.fullmatch(r"[0-9a-f]{64}", media_hash):
            raise StateError("hash da mídia Cloud-Init inválido")
        frozen_hash = str(ci["media_sha256"]).lower()
        if media_hash == frozen_hash:
            media_validation = "byte_exact"
        elif (
            password_kind == "unset"
            and ci.get("password_kind") == "unset"
            and seed.get("password") is None
            and seed.get("username") == CI_USERNAME
        ):
            # Não é uma prova de que somente timestamps mudaram. O parser já
            # conferiu o conteúdo suportado; o tamanho, raw/backing e todos os
            # guards de state/configuração também foram conferidos acima.
            media_validation = "credential_free_semantic_match"
        else:
            raise StateError("hash da mídia Cloud-Init mudou")

        # Metadados de diagnóstico ficam somente no objeto em memória. Não
        # reescrever state/media_sha/phase e não devolver qualquer segredo novo.
        seed["media_validation"] = media_validation
        seed["frozen_media_sha256"] = frozen_hash
        return seed
    finally:
        _cleanup_cloudinit_media(temporary_dir)


def _prepare_preflight(
    request: Mapping[str, Any],
    *,
    bridge: str,
    storage: str,
    iso_volume: str,
    tools_storage: str,
    work_dir: Path,
    runner: CommandRunner,
    pve_config_root: Optional[str] = None,
    skip_target_free: bool = False,
) -> Tuple[Dict[str, Any], str, str]:
    normalized = normalize_request(request)
    _validate_bridge(bridge)
    _validate_storage(storage, "storage")
    _validate_storage(tools_storage, "tools-storage")
    validate_iso_volume(iso_volume)
    if not skip_target_free:
        ensure_target_free(normalized["vmid"], pve_config_root)
    validate_source_status(runner.qm_status(normalized["source_vmid"]))
    source_text = runner.qm_config(normalized["source_vmid"])
    source_config = parse_qm_config(source_text)
    validate_source_config(source_config, normalized["source_vmid"])
    official_path = runner.pvesm_path(iso_volume)
    official_hash = verify_official_iso(official_path)
    if work_dir.exists() and work_dir.is_symlink():
        raise RefusalError("work-dir é symlink")
    return source_config, official_path, official_hash


def _validate_resume_cloned_state(
    state: Mapping[str, Any],
    normalized: Mapping[str, Any],
    *,
    bridge: str,
    storage: str,
    iso_volume: str,
    tools_storage: str,
    work_dir: Path,
    source_config: Mapping[str, str],
    official_path: str,
    official_hash: str,
    runner: CommandRunner,
) -> Dict[str, str]:
    """Validate the narrowly-scoped recovery after clone and before qm set.

    This is intentionally not a generic failed-state resume.  It accepts only
    the interruption point where qm clone has completed, no identity/media
    mutation has happened, and the target remains an exact stopped snapshot.
    """
    if state.get("phase") != "failed":
        raise StateError("--resume-cloned exige state na fase failed")
    if state.get("source_vmid") != normalized["source_vmid"] or state.get("vmid") != normalized["vmid"]:
        raise StateError("state pertence a VMIDs diferentes")
    expected_request = {key: normalized[key] for key in sorted(REQUEST_KEYS)}
    if state.get("request") != expected_request or state.get("manifest") != dict(normalized):
        raise StateError("state não corresponde ao request atual")
    if state.get("bridge") != bridge or state.get("storage") != storage:
        raise StateError("state não corresponde à bridge/storage atual")
    if state.get("tools_storage") != tools_storage or state.get("iso_volume") != iso_volume:
        raise StateError("state não corresponde às opções de ISO/storage atuais")
    saved_work_dir = state.get("work_dir")
    if saved_work_dir is not None and str(saved_work_dir) != str(work_dir):
        raise StateError("state não corresponde ao work-dir atual")
    if state.get("manifest_sha256") != manifest_digest(normalized):
        raise StateError("manifest do state mudou")

    source_state = state.get("source")
    if (
        not isinstance(source_state, dict)
        or source_state.get("vmid") != normalized["source_vmid"]
        or source_state.get("config") != dict(source_config)
    ):
        raise StateError("source mudou desde a criação do state")
    official_state = state.get("official_iso")
    if (
        not isinstance(official_state, dict)
        or official_state.get("volume") != iso_volume
        or official_state.get("path") != official_path
        or str(official_state.get("sha256", "")).lower() != official_hash.lower()
    ):
        raise StateError("ISO oficial ou hash registrado não confere")

    # A presença de qualquer desses registros prova que a execução avançou
    # além do ponto seguro de recuperação.
    if state.get("tools_iso") != {} or state.get("hashes") != {} or state.get("output") != {}:
        raise StateError("state não representa falha imediatamente após clone")

    target = state.get("target")
    saved_config = target.get("config") if isinstance(target, dict) else None
    if not isinstance(target, dict) or not isinstance(saved_config, dict) or not saved_config:
        raise StateError("state failed não contém snapshot do target")
    target_vmid = int(normalized["vmid"])
    if target.get("vmid") != target_vmid or target.get("name") != target_name(str(normalized["hostname"])):
        raise StateError("identidade do target no state não confere")

    status = runner.qm_status(target_vmid).lower()
    if not re.search(r"(?:^|\n)status:\s*stopped\s*(?:\n|$)", status):
        raise StateError("target precisa estar stopped para --resume-cloned")
    actual = parse_qm_config(runner.qm_config(target_vmid))
    if actual != dict(saved_config):
        raise StateError("configuração qm do target mudou fora do state")

    source_serial = f"{EXPECTED_SOURCE_SERIAL_PREFIX}{normalized['source_vmid']}"
    source_uuid = _get_uuid(source_config)
    source_mac = _get_mac(source_config)
    source_bridge = _get_bridge(source_config)
    if not source_uuid or not source_mac or not source_bridge:
        raise StateError("source não contém identidade/bridge recuperáveis")
    if _get_serial(actual) != source_serial:
        raise StateError("serial do clone já não é o serial da source")
    source_data_serial = _get_disk_serial(source_config, "scsi1")
    if source_data_serial is not None and _get_disk_serial(actual, "scsi1") != source_data_serial:
        raise StateError("serial do scsi1 do clone já não é o serial da source")
    if _get_bridge(actual) != source_bridge:
        raise StateError("bridge herdada da source mudou antes da recuperação")
    if "template" in actual:
        raise StateError("target clonado não pode permanecer template")
    network_keys = {key for key in actual if re.fullmatch(r"net\d+", key)}
    if network_keys != {"net0"}:
        raise StateError("target possui MAC/NIC extra")
    disk_keys = {key for key in actual if _is_disk_key(key)}
    expected_disk_keys = {"scsi0", "efidisk0"}
    if source_data_serial is not None:
        expected_disk_keys.add("scsi1")
    if disk_keys != expected_disk_keys:
        raise StateError("target possui disco extra antes da recuperação")
    if actual.get("boot") != source_config.get("boot"):
        raise StateError("boot do target mudou antes da recuperação")
    if "ide2" in actual or "ide3" in actual:
        raise StateError("target já possui ISO anexada")

    validate_target_config(
        actual,
        vmid=target_vmid,
        name=target_name(str(normalized["hostname"])),
        # qm clone já gera UUID/MAC próprios; comparar com o snapshot do
        # alvo, não exigir que essas identidades sejam iguais às da origem.
        product_uuid=target.get("uuid"),
        mac=target.get("mac"),
        serial=source_serial,
        data_serial=source_data_serial,
        bridge=source_bridge,
    )
    snapshot = _target_snapshot(actual)
    for key, value in snapshot.items():
        if target.get(key) != value:
            raise StateError(f"snapshot do target mudou: {key}")
    return actual


def _refresh_target_state(state: Dict[str, Any], config: Mapping[str, str]) -> None:
    target = state["target"]
    target.update(_target_snapshot(config))
    target["vmid"] = state["vmid"]
    target["config"] = _redact_config(config)
    if isinstance(state.get("manifest"), dict) and state.get("manifest"):
        state["manifest"] = dict(state["manifest"])
        state["manifest_sha256"] = manifest_digest(state["manifest"])
    else:
        state["manifest"] = {}
        state["manifest_sha256"] = None


def _run_prepare(
    request: Mapping[str, Any],
    *,
    bridge: str,
    storage: str,
    iso_volume: str,
    tools_storage: str,
    work_dir: str,
    runner: Optional[CommandRunner] = None,
    pve_config_root: Optional[str] = None,
    apply: bool = False,
    resume_cloned: bool = False,
) -> Dict[str, Any]:
    normalized = normalize_request(request)
    work = _absolute_work_dir(work_dir)
    plan = build_plan(request, bridge=bridge, storage=storage, iso_volume=iso_volume, tools_storage=tools_storage, work_dir=str(work))
    if not apply:
        return plan
    _ensure_root()
    _check_dependencies()
    runner = runner or CommandRunner()
    work.mkdir(parents=True, exist_ok=True)
    os.chmod(work, 0o700)
    state_path = _state_path(work)
    with ProcessLock(work / ".lock"):
        state: Optional[Dict[str, Any]] = None
        try:
            source_config, official_path, official_hash = _prepare_preflight(
                request,
                bridge=bridge,
                storage=storage,
                iso_volume=iso_volume,
                tools_storage=tools_storage,
                work_dir=work,
                runner=runner,
                pve_config_root=pve_config_root,
                skip_target_free=resume_cloned,
            )
            if state_path.exists():
                state = read_state(state_path)
                if resume_cloned:
                    config = _validate_resume_cloned_state(
                        state,
                        normalized,
                        bridge=bridge,
                        storage=storage,
                        iso_volume=iso_volume,
                        tools_storage=tools_storage,
                        work_dir=work,
                        source_config=source_config,
                        official_path=official_path,
                        official_hash=official_hash,
                        runner=runner,
                    )
                    state["phase"] = "cloned"
                    state["error"] = None
                    state["resume_utc"] = _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat()
                    atomic_write_json(state_path, state)
                else:
                    if state.get("phase") != "planned":
                        raise StateError("work-dir já contém um clone; não repetir qm clone nem sobrescrever recursos")
                    if state.get("vmid") != normalized["vmid"] or state.get("source_vmid") != normalized["source_vmid"]:
                        raise StateError("state pertence a VMIDs diferentes")
                    if (
                        state.get("manifest") != normalized
                        or state.get("bridge") != bridge
                        or state.get("storage") != storage
                        or state.get("tools_storage") != tools_storage
                        or state.get("iso_volume") != iso_volume
                    ):
                        raise StateError("state planned não corresponde ao request/bridge/storage atual")
            else:
                if resume_cloned:
                    raise StateError("--resume-cloned exige state.json existente")
                state = _base_state(
                    normalized,
                    work_dir=work,
                    bridge=bridge,
                    storage=storage,
                    iso_volume=iso_volume,
                    tools_storage=tools_storage,
                    source_config=source_config,
                    official_iso_path=official_path,
                    official_iso_hash=official_hash,
                )
                atomic_write_json(state_path, state)
            if state.get("phase") == "tools_attached":
                return {"result": "already_prepared", "state": str(state_path), "phase": state["phase"]}

            target = normalized["vmid"]
            name = target_name(normalized["hostname"])
            if not resume_cloned:
                runner.run(["qm", "clone", str(normalized["source_vmid"]), str(target), "--full", "1", "--storage", storage, "--name", name], timeout=600)
                config = parse_qm_config(runner.qm_config(target))
                state["phase"] = "cloned"
                _refresh_target_state(state, config)
                atomic_write_json(state_path, state)

            source_mac = _get_mac(source_config)
            new_uuid = str(uuid.uuid4())
            new_mac = _random_mac(source_mac)
            if new_mac == source_mac:
                raise RefusalError("MAC gerado coincide com source")

            validate_owned_state(state, config)
            runner.qm_set(target, "--smbios1", f"uuid={new_uuid}")
            config = parse_qm_config(runner.qm_config(target))
            _refresh_target_state(state, config)
            if _get_uuid(config) != new_uuid.lower():
                raise StateError("qm não confirmou UUID gerado")
            atomic_write_json(state_path, state)

            validate_owned_state(state, config)
            net = f"virtio={new_mac},bridge={bridge},firewall=1,link_down=1"
            runner.qm_set(target, "--net0", net)
            config = parse_qm_config(runner.qm_config(target))
            _refresh_target_state(state, config)
            if _get_mac(config) != new_mac.lower() or _get_bridge(config) != bridge:
                raise StateError("qm não confirmou MAC/bridge gerados")
            atomic_write_json(state_path, state)

            validate_owned_state(state, config)
            serial = f"{EXPECTED_SOURCE_SERIAL_PREFIX}{target}"
            # Antes da mutação, somente as opções não relacionadas ao serial
            # precisam coincidir com a source; a confirmação do serial alvo é
            # feita no read-back após qm set.
            source_volume, source_options = _split_options(source_config["scsi0"])
            target_volume, target_options = _split_options(config["scsi0"])
            source_map, target_map = _options_map(source_options), _options_map(target_options)
            source_map.pop("serial", None)
            target_map.pop("serial", None)
            if source_map != target_map or not target_volume:
                raise RefusalError("clone alterou opções de scsi0 além do volume/serial")
            runner.qm_set(target, "--scsi0", source_disk_with_serial(config, serial))
            config = parse_qm_config(runner.qm_config(target))
            validate_only_serial_changed(source_config["scsi0"], config["scsi0"], serial)
            _refresh_target_state(state, config)
            atomic_write_json(state_path, state)

            source_data_serial = _get_disk_serial(source_config, "scsi1")
            if source_data_serial is not None:
                data_serial = f"{EXPECTED_DATA_SERIAL_PREFIX}{target}"
                validate_owned_state(state, config)
                if _disk_size(config.get("scsi1", "")) != "32G":
                    raise RefusalError("clone alterou o tamanho do scsi1")
                runner.qm_set(target, "--scsi1", disk_with_serial(config, "scsi1", data_serial))
                config = parse_qm_config(runner.qm_config(target))
                validate_only_serial_changed(source_config["scsi1"], config["scsi1"], data_serial)
                _refresh_target_state(state, config)
                atomic_write_json(state_path, state)

            validate_owned_state(state, config)
            runner.qm_set(target, "--onboot", "0")
            config = parse_qm_config(runner.qm_config(target))
            _refresh_target_state(state, config)
            atomic_write_json(state_path, state)

            validate_owned_state(state, config)
            runner.qm_set(target, "--agent", "0")
            config = parse_qm_config(runner.qm_config(target))
            _refresh_target_state(state, config)
            atomic_write_json(state_path, state)

            validate_owned_state(state, config)
            runner.qm_set(target, "--serial0", "socket")
            config = parse_qm_config(runner.qm_config(target))
            validate_target_config(
                config,
                vmid=target,
                name=name,
                product_uuid=new_uuid,
                mac=new_mac,
                serial=serial,
                data_serial=state["target"].get("data_serial"),
                bridge=bridge,
            )
            _refresh_target_state(state, config)
            state["manifest"] = materialize_manifest(normalized, new_uuid, new_mac)
            state["manifest_sha256"] = manifest_digest(state["manifest"])
            atomic_write_json(state_path, state)

            tools = build_aux_iso(
                work_dir=work,
                vmid=target,
                manifest=state["manifest"],
                tools_storage=tools_storage,
                datadisk_serial=_get_disk_serial(config, "scsi1"),
                runner=runner,
            )
            state["tools_iso"] = tools
            state["hashes"] = {"manifest": state["manifest_sha256"], "tools_iso": tools["sha256"], **tools["files"]}
            atomic_write_json(state_path, state)

            validate_owned_state(state, config)
            _require_stopped(target, runner)
            # PVE 8.4.5 pode sobrescrever --boot na mesma chamada que anexa
            # CDs, pois processa parâmetros em ordem não definida. Nunca
            # iniciar aqui: anexar parado, validar SOMENTE os CDs esperados
            # e o append transitório, depois definir boot em chamada isolada.
            runner.run([
                "qm", "set", str(target),
                "--ide2", f"{iso_volume},media=cdrom",
                "--ide3", f"{tools['volume']},media=cdrom",
            ], timeout=60)
            config = parse_qm_config(runner.qm_config(target))
            _require_stopped(target, runner)
            validate_media_attachment(state, config)
            prepared_snapshot = dict(config)
            prepared_snapshot["boot"] = "order=ide2"
            runner.qm_set(target, "--boot", "order=ide2")
            config = parse_qm_config(runner.qm_config(target))
            _require_stopped(target, runner)
            if config.get("boot") != "order=ide2":
                raise StateError("PVE não confirmou boot exclusivo da ISO")
            if config != prepared_snapshot:
                raise StateError("configuração mudou além da anexação e boot solicitados")
            validate_target_config(
                config,
                vmid=target,
                name=name,
                product_uuid=new_uuid,
                mac=new_mac,
                serial=serial,
                data_serial=state["target"].get("data_serial"),
                bridge=bridge,
                require_offline_iso=True,
            )
            _refresh_target_state(state, config)
            state["phase"] = "tools_attached"
            state["output"] = {"state": str(state_path), "target_vmid": target, "target_name": name}
            atomic_write_json(state_path, state)
            # Não iniciar a VM: o operador abre o shell ISO manualmente.
            return {"result": "prepared", "phase": state["phase"], "state": str(state_path), "vmid": target, "name": name, "manifest_sha256": state["manifest_sha256"]}
        except BaseException as exc:
            if state is not None:
                _write_failure(state_path, state, exc)
            raise


# ---------------------------------------------------------------------------
# Fases console-assisted
# ---------------------------------------------------------------------------


def _state_and_config(state_path: Path, runner: CommandRunner) -> Tuple[Dict[str, Any], Dict[str, str]]:
    state = read_state(state_path)
    config = parse_qm_config(runner.qm_config(int(state["vmid"])))
    validate_owned_state(state, config)
    return state, config


def _save_guest_report(work: Path, name: str, result: Mapping[str, Any]) -> Path:
    path = work / name
    atomic_write_json(path, dict(result))
    return path


def _save_guest_raw(work: Path, name: str, output: str) -> Path:
    """Preserva a saída serial exatamente antes de tentar interpretá-la."""
    path = work / name
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        os.fchmod(fd, stat.S_IRUSR | stat.S_IWUSR)
        with os.fdopen(fd, "wb") as handle:
            handle.write(output.encode("utf-8", errors="replace"))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise
    return path


def _offline_command(vmid: int) -> str:
    audit = f"/run/tn-offline-{vmid}.json"
    return (
        f"set +e; rm -f -- {audit}; mkdir -p /run/tn-tools; "
        f"mountpoint -q /run/tn-tools || mount -o ro /dev/disk/by-label/TNPROV{vmid} /run/tn-tools; "
        "cd /run/tn-tools && sha256sum -c SHA256SUMS && "
        # A receita v3 acrescenta -<VMID> ao basename de --audit.
        "bash /run/tn-tools/offline.sh --input /run/tn-tools/identity.json --audit /run/tn-offline.json --apply; "
        "rc=$?; printf '\\nMANUS_BOOTSTRAP_BEGIN\\n'; "
        f"if [ -f {audit} ]; then cat {audit}; else printf '%s' '{{\"result\":\"failure\",\"error\":\"offline audit missing\"}}'; fi; "
        "printf '\\nMANUS_BOOTSTRAP_END\\n'; printf '\\nMANUS_OFFLINE_RC_%s\\n' \"$rc\""
    )


def _network_command(vmid: int, mode: str) -> str:
    action = "--apply" if mode == "apply" else "--verify"
    audit = f"/run/tn-network-{vmid}.json"
    return (
        "set +e; mkdir -p /run/tn-tools; "
        f"mountpoint -q /run/tn-tools || mount -o ro /dev/disk/by-label/TNPROV{vmid} /run/tn-tools; "
        "cd /run/tn-tools && sha256sum -c SHA256SUMS && "
        f"python3 /run/tn-tools/guestnetwork.py --input /run/tn-tools/network.json --audit {audit} {action}; "
        "rc=$?; printf '\\nMANUS_NETWORK_RC=%s\\n' \"$rc\""
    )


def _wait_stopped(vmid: int, runner: CommandRunner, timeout: int = 120) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            status = runner.qm_status(vmid)
        except ProvisionError:
            status = ""
        if re.search(r"(?:^|\n)status:\s*stopped\s*(?:\n|$)", status.lower()):
            return
        time.sleep(1)
    raise ProvisionError("VM não ficou stopped dentro do prazo")


def _require_running(vmid: int, runner: CommandRunner) -> None:
    if not re.search(r"(?:^|\n)status:\s*running\s*(?:\n|$)", runner.qm_status(vmid).lower()):
        raise RefusalError("target precisa estar running; o operador deve iniciar a VM")


def _require_stopped(vmid: int, runner: CommandRunner) -> None:
    if not re.search(r"(?:^|\n)status:\s*stopped\s*(?:\n|$)", runner.qm_status(vmid).lower()):
        raise RefusalError("target deve permanecer stopped durante a preparação de mídia")


def run_offline(
    state_file: str,
    *,
    apply: bool,
    console_ready: bool,
    runner: Optional[CommandRunner] = None,
    qmp_socket_dir: str = "/var/run/qemu-server",
    serial_socket_dir: str = "/var/run/qemu-server",
    console_timeout: int = 900,
    report_path: Optional[str] = None,
    serial_shell: bool = False,
) -> Dict[str, Any]:
    if not apply:
        raise RefusalError("offline exige --apply")
    if not console_ready:
        raise RefusalError("offline exige --console-ready; nenhum menu será digitado automaticamente")
    _ensure_root()
    runner = runner or CommandRunner()
    state_path = Path(state_file).resolve()
    work = state_path.parent
    with ProcessLock(work / ".lock"):
        state, config = _state_and_config(state_path, runner)
        _phase_guard(state, {"tools_attached"})
        verify_tools_iso_unchanged(state, runner)
        if config.get("ide2", "").split(",", 1)[0] != state.get("iso_volume"):
            raise StateError("ISO oficial esperada não está em ide2")
        if config.get("ide3", "").split(",", 1)[0] != state.get("tools_iso", {}).get("volume"):
            raise StateError("ISO auxiliar esperada não está em ide3")
        _require_running(int(state["vmid"]), runner)
        try:
            report = Path(report_path).resolve() if report_path else work / f"offline-audit-{state['vmid']}.json"
            state.setdefault("output", {})["offline_report"] = str(report)
            atomic_write_json(state_path, state)
            output = _console_run(
                int(state["vmid"]),
                _offline_command(int(state["vmid"])),
                timeout=console_timeout,
                console_ready=True,
                qmp_socket_dir=qmp_socket_dir,
                serial_socket_dir=serial_socket_dir,
                serial_shell=serial_shell,
            )
            raw_path = _save_guest_raw(work, f"offline-serial-{state['vmid']}.log", output)
            state.setdefault("output", {})["offline_raw"] = str(raw_path)
            atomic_write_json(state_path, state)
            result, rc = parse_framed_guest_result(output, "MANUS_OFFLINE_RC_")
            _save_guest_report(report.parent, report.name, result)
            if rc != 0 or result.get("result") != "success":
                raise GuestOutputError("personalização offline não terminou com success")
            # Primeiro preservar a evidência e desligar graciosamente no ISO;
            # somente depois, com a VM stopped, retirar a ISO oficial.
            runner.run(["qm", "shutdown", str(state["vmid"]), "--timeout", "120"], timeout=130)
            _wait_stopped(int(state["vmid"]), runner)

            config = parse_qm_config(runner.qm_config(int(state["vmid"])))
            validate_owned_state(state, config)
            if config.get("ide2", "").split(",", 1)[0] != state.get("iso_volume"):
                raise StateError("ide2 deixou de apontar para a ISO oficial antes da remoção")
            runner.run([
                "qm", "set", str(state["vmid"]), "--delete", "ide2",
                "--boot", "order=scsi0",
            ], timeout=60)
            config = parse_qm_config(runner.qm_config(int(state["vmid"])))
            expected_after_offline = dict(state["target"]["config"])
            expected_after_offline.pop("ide2", None)
            expected_after_offline["boot"] = "order=scsi0"
            if not _configs_equal_redacted(expected_after_offline, config):
                raise StateError("remoção da ISO oficial alterou configuração não autorizada")
            state["target"]["config"] = _redact_config(config)
            validate_target_config(
                config,
                vmid=int(state["vmid"]),
                name=state["target"]["name"],
                product_uuid=state["target"]["uuid"],
                mac=state["target"]["mac"],
                serial=state["target"]["serial"],
                data_serial=state["target"].get("data_serial"),
                bridge=state["bridge"],
                allow_cloudinit_drive=isinstance(state.get("cloudinit"), dict),
                cloudinit_volume=(state.get("cloudinit") or {}).get("volume") if isinstance(state.get("cloudinit"), dict) else None,
            )
            atomic_write_json(state_path, state)
            validate_owned_state(state, config)
            _refresh_target_state(state, config)
            state["phase"] = "identity_prepared"
            atomic_write_json(state_path, state)
            return {
                "result": "offline_success",
                "phase": state["phase"],
                "state": str(state_path),
                "report": str(report),
                "raw_output": str(raw_path),
            }
        except BaseException as exc:
            _write_failure(state_path, state, exc)
            raise


def _network_failure_disable(state: Dict[str, Any], state_path: Path, runner: CommandRunner) -> None:
    try:
        config = parse_qm_config(runner.qm_config(int(state["vmid"])))
        validate_target_config(
            config,
            vmid=int(state["vmid"]),
            name=state["target"]["name"],
            product_uuid=state["target"]["uuid"],
            mac=state["target"]["mac"],
            serial=state["target"]["serial"],
            data_serial=state["target"].get("data_serial"),
            bridge=state["bridge"],
        )
        net = config.get("net0", "")
        if net:
            net = _with_option(net, "link_down", "1")
            runner.qm_set(int(state["vmid"]), "--net0", net)
            config = parse_qm_config(runner.qm_config(int(state["vmid"])))
            _refresh_target_state(state, config)
    except BaseException as exc:
        state.setdefault("error", {})["disable_link_error"] = str(exc)[:500]
    atomic_write_json(state_path, state)


def run_network(
    state_file: str,
    *,
    mode: str,
    restricted_network: bool = False,
    enable_link: bool = False,
    console_ready: bool = False,
    runner: Optional[CommandRunner] = None,
    qmp_socket_dir: str = "/var/run/qemu-server",
    serial_socket_dir: str = "/var/run/qemu-server",
    console_timeout: int = 300,
    report_path: Optional[str] = None,
    serial_shell: bool = False,
) -> Dict[str, Any]:
    if mode not in {"apply", "verify"}:
        raise ProvisionError("modo de rede inválido")
    if mode == "apply" and not restricted_network:
        raise RefusalError("apply-network exige declaração --restricted-network")
    if not console_ready:
        raise RefusalError("rede exige --console-ready; nenhum menu será digitado automaticamente")
    if mode == "apply" and not enable_link:
        # link_down será verificado abaixo; a flag é necessária somente quando
        # o target ainda está isolado, permitindo no-op em uma NIC já ativa.
        pass
    _ensure_root()
    runner = runner or CommandRunner()
    state_path = Path(state_file).resolve()
    work = state_path.parent
    with ProcessLock(work / ".lock"):
        state = read_state(state_path)
        _phase_guard(state, {"identity_prepared", "network_applied"})
        verify_tools_iso_unchanged(state, runner)
        config = parse_qm_config(runner.qm_config(int(state["vmid"])))
        validate_owned_state(state, config)
        if "ide2" in config:
            raise StateError("ISO oficial ainda está anexada")
        if config.get("boot", "") != "order=scsi0":
            raise StateError("boot order do instalado deve ser scsi0")
        _require_running(int(state["vmid"]), runner)
        link_down = re.search(r"(?:^|,)link_down=1(?:,|$)", config.get("net0", "")) is not None
        link_changed = False
        try:
            report = Path(report_path).resolve() if report_path else work / f"network-{mode}-{state['vmid']}.json"
            state.setdefault("output", {})["network_report"] = str(report)
            atomic_write_json(state_path, state)
            if mode == "apply" and link_down:
                if not enable_link:
                    raise RefusalError("NIC está link_down=1; use --enable-link explicitamente")
                if not restricted_network:
                    raise RefusalError("uplink requer --restricted-network")
                validate_owned_state(state, config)
                runner.qm_set(int(state["vmid"]), "--net0", _with_option(config["net0"], "link_down", "0"))
                config = parse_qm_config(runner.qm_config(int(state["vmid"])))
                _refresh_target_state(state, config)
                atomic_write_json(state_path, state)
                link_changed = True
            output = _console_run(
                int(state["vmid"]),
                _network_command(int(state["vmid"]), mode),
                timeout=console_timeout,
                console_ready=True,
                qmp_socket_dir=qmp_socket_dir,
                serial_socket_dir=serial_socket_dir,
                serial_shell=serial_shell,
            )
            raw_path = _save_guest_raw(work, f"network-{mode}-serial-{state['vmid']}.log", output)
            state.setdefault("output", {})["network_raw"] = str(raw_path)
            atomic_write_json(state_path, state)
            result, rc = parse_framed_guest_result(output, "MANUS_NETWORK_RC=")
            _save_guest_report(report.parent, report.name, result)
            wanted = "success_apply" if mode == "apply" else "verify_ok"
            accepted = {"success_apply", "no_op"} if mode == "apply" else {"verify_ok"}
            if (
                rc != 0
                or result.get("status") != "ok"
                or result.get("manifestsha") != state.get("manifest_sha256")
                or result.get("result") not in accepted
            ):
                raise GuestOutputError(f"guest {mode} não terminou com {wanted}")
            if mode == "apply":
                state["phase"] = "network_applied"
                atomic_write_json(state_path, state)
            return {
                "result": "network_applied" if mode == "apply" else "network_verified",
                "phase": state["phase"],
                "state": str(state_path),
                "report": str(report),
                "raw_output": str(raw_path),
            }
        except BaseException as exc:
            if mode == "apply" and (link_changed or not link_down):
                _network_failure_disable(state, state_path, runner)
            if mode == "apply":
                _write_failure(state_path, state, exc)
            raise


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Full clone TrueNAS CE 25.10.8; fluxo assistido sem SSH/pacote guest Cloud-Init/cluster."
    )
    sub = parser.add_subparsers(dest="action", required=True)

    def common(item: argparse.ArgumentParser, request: bool = False) -> None:
        if request:
            item.add_argument("--request", required=True, help="JSON host com exatamente as oito chaves do contrato")
        item.add_argument("--bridge", required=True)
        item.add_argument("--storage", required=True)
        item.add_argument("--iso-volume", required=True)
        item.add_argument("--tools-storage", required=True)
        item.add_argument("--work-dir", required=True)

    p_plan = sub.add_parser("plan", help="validar e imprimir plano sem comandos externos")
    common(p_plan, True)
    p_prepare = sub.add_parser("prepare", help="clonar e anexar mídias; sem --apply é somente plano")
    common(p_prepare, True)
    p_prepare.add_argument("--apply", action="store_true")
    p_prepare.add_argument(
        "--resume-cloned",
        action="store_true",
        help="recuperar somente falha after qm clone e antes do primeiro qm set",
    )

    p_create_ci = sub.add_parser(
        "create-cloudinit",
        help="clonar uma vez e deixar CloudInitDrive GUI em ide0, sem iniciar a VM",
    )
    p_create_ci.add_argument("--source-vmid", required=True, type=int)
    p_create_ci.add_argument("--vmid", required=True, type=int)
    p_create_ci.add_argument("--name", required=True, help="hostname desejado, sem request.json")
    p_create_ci.add_argument("--bridge", required=True)
    p_create_ci.add_argument("--storage", required=True)
    p_create_ci.add_argument("--iso-volume", required=True)
    p_create_ci.add_argument("--tools-storage", required=True)
    p_create_ci.add_argument("--work-dir", required=True)
    p_create_ci.add_argument("--pve-config-root")
    p_create_ci.add_argument("--apply", action="store_true")

    p_recover_ci = sub.add_parser(
        "recover-cloudinit-create",
        help="completar somente falha conhecida de boot após clone/anexação, sem reclonar",
    )
    p_recover_ci.add_argument("--state", required=True)
    p_recover_ci.add_argument("--apply", action="store_true")
    p_recover_ci.add_argument(
        "--confirm-never-started",
        action="store_true",
        help="atestar explicitamente que o target nunca foi iniciado",
    )

    p_prepare_ci = sub.add_parser(
        "prepare-cloudinit",
        help="ler a mídia GUI Cloud-Init, congelá-la e anexar a ISO auxiliar sem reclonar",
    )
    p_prepare_ci.add_argument("--state", required=True)
    p_prepare_ci.add_argument("--validation-host")
    p_prepare_ci.add_argument("--validation-port", type=int, default=53)
    p_prepare_ci.add_argument("--apply", action="store_true")

    p_offline = sub.add_parser("offline", help="rodar personalização offline pelo shell ISO já aberto")
    p_offline.add_argument("--state", required=True)
    p_offline.add_argument("--apply", action="store_true")
    p_offline.add_argument("--console-ready", action="store_true")
    p_offline.add_argument("--serial-shell", action="store_true", help="shell root já aberto na serial; não digitar no VGA")
    p_offline.add_argument("--qmp-socket-dir", default="/var/run/qemu-server")
    p_offline.add_argument("--serial-socket-dir", default="/var/run/qemu-server")
    p_offline.add_argument("--audit", help="relatório local da auditoria offline")

    for name in ("apply-network", "verify-network"):
        item = sub.add_parser(name, help="aplicar/verificar rede no TrueNAS instalado pelo shell root")
        item.add_argument("--state", required=True)
        item.add_argument("--console-ready", action="store_true")
        item.add_argument("--serial-shell", action="store_true", help="shell root já aberto na serial; não digitar no VGA")
        item.add_argument("--qmp-socket-dir", default="/var/run/qemu-server")
        item.add_argument("--serial-socket-dir", default="/var/run/qemu-server")
        item.add_argument("--report")
        if name == "apply-network":
            item.add_argument("--apply", action="store_true")
            item.add_argument("--enable-link", action="store_true")
            item.add_argument("--restricted-network", action="store_true")
    return parser


def _emit(record: Mapping[str, Any]) -> None:
    print("MANUS_PROVISION_BEGIN")
    print(_json_for_stdout(record))
    print("MANUS_PROVISION_END")


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.action in {"plan", "prepare"}:
            request = load_request(args.request)
            plan = build_plan(
                request,
                bridge=args.bridge,
                storage=args.storage,
                iso_volume=args.iso_volume,
                tools_storage=args.tools_storage,
                work_dir=args.work_dir,
            )
            if args.action == "plan" or not args.apply:
                _emit(plan)
                return 0
            result = _run_prepare(
                request,
                bridge=args.bridge,
                storage=args.storage,
                iso_volume=args.iso_volume,
                tools_storage=args.tools_storage,
                work_dir=args.work_dir,
                apply=True,
                resume_cloned=args.resume_cloned,
            )
            _emit(result)
            return 0
        if args.action == "create-cloudinit":
            plan = build_cloudinit_plan(
                source_vmid=args.source_vmid,
                vmid=args.vmid,
                name=args.name,
                bridge=args.bridge,
                storage=args.storage,
                iso_volume=args.iso_volume,
                tools_storage=args.tools_storage,
                work_dir=args.work_dir,
            )
            if not args.apply:
                _emit(plan)
                return 0
            result = _run_create_cloudinit(
                source_vmid=args.source_vmid,
                vmid=args.vmid,
                name=args.name,
                bridge=args.bridge,
                storage=args.storage,
                iso_volume=args.iso_volume,
                tools_storage=args.tools_storage,
                work_dir=args.work_dir,
                pve_config_root=args.pve_config_root,
                apply=True,
            )
            _emit(result)
            return 0
        if args.action == "recover-cloudinit-create":
            result = recover_cloudinit_create(
                args.state,
                apply=args.apply,
                confirm_never_started=args.confirm_never_started,
            )
            _emit(result)
            return 0
        if args.action == "prepare-cloudinit":
            result = _run_prepare_cloudinit(
                args.state,
                validation_host=args.validation_host,
                validation_port=args.validation_port,
                apply=args.apply,
            )
            _emit(result)
            return 0
        if args.action == "offline":
            result = run_offline(args.state, apply=args.apply, console_ready=args.console_ready, qmp_socket_dir=args.qmp_socket_dir, serial_socket_dir=args.serial_socket_dir, report_path=args.audit, serial_shell=args.serial_shell)
            _emit(result)
            return 0
        if args.action == "apply-network":
            if not args.apply:
                raise RefusalError("apply-network exige --apply")
            result = run_network(args.state, mode="apply", restricted_network=args.restricted_network, enable_link=args.enable_link, console_ready=args.console_ready, qmp_socket_dir=args.qmp_socket_dir, serial_socket_dir=args.serial_socket_dir, report_path=args.report, serial_shell=args.serial_shell)
            _emit(result)
            return 0
        if args.action == "verify-network":
            result = run_network(args.state, mode="verify", console_ready=args.console_ready, qmp_socket_dir=args.qmp_socket_dir, serial_socket_dir=args.serial_socket_dir, report_path=args.report, serial_shell=args.serial_shell)
            _emit(result)
            return 0
        raise ProvisionError("ação não implementada")
    except BaseException as exc:
        record = {"result": "failure", "status": "failed", "error": str(exc)[:1000], "error_type": type(exc).__name__}
        _emit(record)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
