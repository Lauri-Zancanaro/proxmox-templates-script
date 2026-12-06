#!/usr/bin/env python3
"""Provisionamento assistido de full clones TrueNAS CE 25.10.8 no PVE.

Este módulo roda no nó PVE e deliberadamente não implementa SSH, Cloud-Init,
APT, hooks, SQL ou operações de cluster.  A fase de personalização é
console-assisted: o operador inicia a VM no ISO, abre um shell root e chama
``offline --console-ready``.  O host apenas prepara a mídia, valida a
identidade, transporta comandos por QMP/serial e registra evidências.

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
REQUEST_KEYS = frozenset(
    {"source_vmid", "vmid", "hostname", "domain", "ipv4", "gateway", "dns", "validation"}
)
MANIFEST_KEYS = frozenset(
    REQUEST_KEYS | {"product_uuid", "bootdisk_serial", "mac"}
)
PHASES = ("planned", "cloned", "tools_attached", "identity_prepared", "network_applied", "failed")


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
    """Prefixa nomes curtos, sem duplicar ``truenas-`` em pedidos reais."""
    return hostname if hostname.startswith("truenas-") else f"truenas-{hostname}"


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


def _is_disk_key(key: str) -> bool:
    return bool(re.fullmatch(r"(?:scsi|sata|virtio|ide|efidisk|unused)\d+", key))


def _disk_size(value: str) -> Optional[str]:
    try:
        _, options = _split_options(value)
    except RefusalError:
        return None
    return _options_map(options).get("size")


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
        if _is_disk_key(key) and key not in allowed_disks:
            raise StateError(f"target possui drive não autorizado: {key}")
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
            and bool((target.get("config") or {}).get("ide2"))
        ),
    )
    if saved and saved != dict(config):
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
    target["config"] = dict(config)
    state["manifest"] = dict(state["manifest"])
    state["manifest_sha256"] = manifest_digest(state["manifest"])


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
            state["target"]["config"] = dict(config)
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
            state["target"]["config"] = dict(config)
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
        description="Full clone TrueNAS CE 25.10.8; fluxo assistido e explicitamente sem SSH/Cloud-Init/cluster."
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
