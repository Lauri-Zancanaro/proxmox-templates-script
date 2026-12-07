#!/usr/bin/env python3
"""Provisionamento host-assistido da conta ``truenas_admin``.

Este módulo é deliberadamente separado de ``truenas-provision-clone.py``:
recebe somente um state já na fase ``network_applied`` e não altera a VM,
a rede, o state original ou as rotinas offline/rede.  A fronteira guest é um
shell root já observado na serial.  Código e manifesto são transportados em
um receptor fixo; a senha nunca entra no comando, no bundle, no ambiente ou
em arquivo host.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import datetime as _dt
import hashlib
import importlib.util
import json
import os
import re
import secrets
import shlex
import stat
import sys
import time
import unicodedata
import zlib
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple


SCRIPT_DIR = Path(__file__).resolve().parent
CLONE_SOURCE = SCRIPT_DIR / "truenas-provision-clone.py"
NETWORK_SOURCE = SCRIPT_DIR / "truenas-bootstrap-network.py"
GUEST_ADMIN_SOURCE = SCRIPT_DIR / "truenas-bootstrap-admin.py"

SCHEMA = "truenas-provision-admin/v1"
ADMIN_USERNAME = "truenas_admin"
DEFAULT_TIMEOUT = 180
MAX_TIMEOUT = 180
MAX_SECRET_LINE = 4096
MAX_SERIAL_OUTPUT = 256 * 1024
MAX_BUNDLE_BYTES = 1024 * 1024
MAX_CHUNK = 1800

RECEIPT_KEYS = frozenset(
    {
        "schema",
        "vmid",
        "product_uuid",
        "manifestsha",
        "username",
        "user_id",
        "status",
        "code_sha",
        "operation",
        "result",
        "changed",
        "admin_changed",
        "checks",
        "created_utc",
    }
)
REPORT_KEYS = frozenset(
    {
        "status",
        "result",
        "changed",
        "admin_changed",
        "manifestsha",
        "username",
        "user_id",
        "checks",
        "error",
    }
)
RECEIPT_STATUSES = frozenset({"configured", "attempted", "ambiguous"})
APPLY_RESULTS = frozenset({"admin_created", "success_apply", "no_op"})
VERIFY_RESULTS = frozenset({"verify_ok", "no_op"})


# ---------------------------------------------------------------------------
# Importlib-only sibling integration
# ---------------------------------------------------------------------------


def _load_sibling(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"não foi possível carregar módulo sibling: {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_CLONE = _load_sibling("truenas_provision_clone_for_admin", CLONE_SOURCE)
_NETWORK = _load_sibling("truenas_bootstrap_network_for_admin", NETWORK_SOURCE)

# These names are intentionally public: tests and callers can replace the
# command/serial boundaries without invoking any external program.
CommandRunner = _CLONE.CommandRunner
ProcessLock = _CLONE.ProcessLock
SerialConsole = _CLONE.SerialConsole
ProvisionError = _CLONE.ProvisionError
RefusalError = _CLONE.RefusalError
StateError = _CLONE.StateError
GuestOutputError = _CLONE.GuestOutputError


def read_state(path: os.PathLike[str] | str) -> Dict[str, Any]:
    return _CLONE.read_state(path)


def validate_owned_state(state: Mapping[str, Any], current_config: Mapping[str, str]) -> None:
    _CLONE.validate_owned_state(state, current_config)


def manifest_digest(manifest: Mapping[str, Any]) -> str:
    return _NETWORK.manifest_digest(manifest)


def parse_qm_config(text: str) -> Dict[str, str]:
    return _CLONE.parse_qm_config(text)


def _get_uuid(config: Mapping[str, str]) -> Optional[str]:
    return _CLONE._get_uuid(config)


def _get_mac(config: Mapping[str, str], key: str = "net0") -> Optional[str]:
    return _CLONE._get_mac(config, key)


def _get_bridge(config: Mapping[str, str], key: str = "net0") -> Optional[str]:
    return _CLONE._get_bridge(config, key)


def _json_loads_strict(text: str) -> Any:
    def duplicate_pairs(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
        result: Dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise GuestOutputError("JSON guest contém chave duplicada")
            result[key] = value
        return result

    def reject_constant(value: str) -> None:
        raise GuestOutputError(f"constante JSON inválida: {value}")

    try:
        return json.loads(text, object_pairs_hook=duplicate_pairs, parse_constant=reject_constant)
    except GuestOutputError:
        raise
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise GuestOutputError("JSON guest inválido") from exc


def _reject_unicode_controls(value: Any, error_type: Any = ProvisionError) -> None:
    """Reject Unicode category C values before they reach a serializer."""
    if isinstance(value, str):
        if any(unicodedata.category(character).startswith("C") for character in value):
            raise error_type("valor contém caractere de controle Unicode")
        return
    if isinstance(value, Mapping):
        for key, item in value.items():
            _reject_unicode_controls(key, error_type)
            _reject_unicode_controls(item, error_type)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _reject_unicode_controls(item, error_type)


def _canonical_json(value: Any, *, reject_controls: bool = True) -> bytes:
    if reject_controls:
        _reject_unicode_controls(value, ProvisionError)
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ProvisionError("JSON não é serializável de forma segura") from exc


# ---------------------------------------------------------------------------
# State and receipt guards
# ---------------------------------------------------------------------------


def _require_timeout(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_TIMEOUT:
        raise RefusalError(f"timeout deve estar entre 1 e {MAX_TIMEOUT} segundos")
    return value


def _ensure_root() -> None:
    if os.geteuid() != 0:
        raise RefusalError("admin apply/verify exigem root no nó PVE")


def _require_vmid(value: Any, field: str = "vmid") -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 100 <= value <= 999_999_999:
        raise StateError(f"{field} inválido")
    return value


def _safe_user_id(value: Any, *, allow_none: bool = False) -> Any:
    if value is None and allow_none:
        return None
    if isinstance(value, bool):
        raise GuestOutputError("user_id inválido")
    if isinstance(value, int):
        if 1 <= value <= 2**31 - 1:
            return value
        raise GuestOutputError("user_id fora do intervalo")
    raise GuestOutputError("user_id inválido")


def _safe_sha(value: Any, field: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", value):
        raise StateError(f"{field} inválido")
    return value.lower()


def _safe_identity(state: Mapping[str, Any]) -> Tuple[int, Dict[str, Any], Dict[str, Any], str]:
    if state.get("phase") != "network_applied":
        raise StateError("admin exige state na fase network_applied")
    source_vmid = _require_vmid(state.get("source_vmid"), "source_vmid")
    vmid = _require_vmid(state.get("vmid"))
    if source_vmid == vmid:
        raise StateError("target deve ser diferente da source")
    target = state.get("target")
    if not isinstance(target, dict):
        raise StateError("state sem target")
    if target.get("vmid") != vmid:
        raise StateError("target/vmid inconsistente")
    if "template" in target.get("config", {}):
        raise StateError("target não pode ser template")
    saved = target.get("config")
    if not isinstance(saved, dict) or not saved:
        raise StateError("state sem configuração qm salva")
    manifest = state.get("manifest")
    if not isinstance(manifest, dict):
        raise StateError("state sem manifesto")
    try:
        normalized = _NETWORK.validate_manifest(manifest)
    except Exception as exc:
        raise StateError("manifesto do state inválido") from exc
    digest = manifest_digest(normalized)
    if digest != str(state.get("manifest_sha256", "")).lower():
        raise StateError("manifesto do state mudou")
    if normalized.get("vmid") != vmid:
        raise StateError("manifesto não pertence ao target")
    product_uuid = target.get("uuid")
    if not isinstance(product_uuid, str) or not re.fullmatch(
        r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}",
        product_uuid,
    ):
        raise StateError("UUID do target ausente")
    if normalized.get("product_uuid", "").lower() != product_uuid.lower():
        raise StateError("UUID do manifesto diverge do target")
    target_mac = target.get("mac")
    if not isinstance(target_mac, str) or not re.fullmatch(r"[0-9a-fA-F]{2}(?::[0-9a-fA-F]{2}){5}", target_mac):
        raise StateError("MAC do target ausente ou inválido")
    if target.get("serial") != f"MANUS-TN-{vmid}":
        raise StateError("serial do target ausente ou divergente")
    bridge = state.get("bridge")
    if not isinstance(bridge, str) or not bridge:
        raise StateError("bridge do target ausente")
    return vmid, target, normalized, digest


def _require_running(vmid: int, runner: Any) -> None:
    status = runner.qm_status(vmid)
    if not isinstance(status, str) or not re.search(r"(?:^|\n)status:\s*running\s*(?:\n|$)", status.lower()):
        raise RefusalError("target precisa estar running")


def validate_admin_preflight(state: Mapping[str, Any], current_config: Mapping[str, str], runner: Any) -> Dict[str, Any]:
    """Validate all host-owned identity/config guards before serial I/O."""
    vmid, target, manifest, digest = _safe_identity(state)
    # This shared guard proves that the live qm config is exactly the saved
    # target snapshot and re-checks UUID, MAC, serial, bridge, disks and NICs.
    validate_owned_state(state, current_config)
    if not _CLONE._configs_equal_redacted(target["config"], current_config):
        raise StateError("configuração qm atual não é exatamente a salva")
    if "template" in current_config:
        raise StateError("target não pode ser template")
    if current_config.get("boot") != "order=scsi0":
        raise StateError("boot order deve ser exatamente scsi0")
    if "ide2" in current_config:
        raise StateError("ISO ide2 não pode permanecer anexada")
    actual_uuid = _get_uuid(current_config)
    actual_mac = _get_mac(current_config)
    actual_serial = _CLONE._get_serial(current_config)
    actual_bridge = _get_bridge(current_config)
    if actual_uuid != str(target["uuid"]).lower():
        raise StateError("UUID do target mudou")
    if actual_mac != str(target["mac"]).lower():
        raise StateError("MAC do target mudou")
    if actual_serial != str(target["serial"]):
        raise StateError("serial do target mudou")
    if actual_bridge != str(state["bridge"]):
        raise StateError("bridge do target mudou")
    _require_running(vmid, runner)
    return {
        "vmid": vmid,
        "target": target,
        "manifest": manifest,
        "manifestsha": digest,
        "product_uuid": str(target["uuid"]).lower(),
        "checks": {
            "phase_network_applied": True,
            "target_distinct": True,
            "target_not_template": True,
            "qm_config_exact": True,
            "running": True,
            "boot_scsi0": True,
            "no_ide2": True,
            "mac": True,
            "uuid": True,
            "serial": True,
            "bridge": True,
        },
    }


def receipt_path(state_file: os.PathLike[str] | str) -> Path:
    return Path(state_file).parent / "admin-state.json"


def _validate_receipt(value: Any) -> Dict[str, Any]:
    if not isinstance(value, dict) or set(value) != RECEIPT_KEYS:
        raise StateError("admin-state.json possui schema/chaves inválidos")
    if value.get("schema") != SCHEMA:
        raise StateError("admin-state.json possui schema inválido")
    _require_vmid(value.get("vmid"))
    if not isinstance(value.get("product_uuid"), str) or not re.fullmatch(
        r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}",
        value["product_uuid"],
    ):
        raise StateError("product_uuid do recibo inválido")
    _safe_sha(value.get("manifestsha"), "manifestsha")
    if value.get("username") != ADMIN_USERNAME:
        raise StateError("username do recibo inválido")
    _safe_user_id(value.get("user_id"), allow_none=value.get("status") in {"ambiguous", "attempted"})
    if value.get("status") not in RECEIPT_STATUSES:
        raise StateError("status do recibo inválido")
    _safe_sha(value.get("code_sha"), "code_sha")
    if value.get("operation") not in {"apply", "verify"}:
        raise StateError("operation do recibo inválida")
    if not isinstance(value.get("result"), str) or len(value["result"]) > 64:
        raise StateError("result do recibo inválido")
    for key in ("changed", "admin_changed"):
        if not isinstance(value.get(key), bool):
            raise StateError(f"{key} do recibo inválido")
    if not isinstance(value.get("checks"), dict):
        raise StateError("checks do recibo inválido")
    if not isinstance(value.get("created_utc"), str) or "\n" in value["created_utc"]:
        raise StateError("created_utc do recibo inválido")
    return dict(value)


def read_receipt(path: os.PathLike[str] | str) -> Optional[Dict[str, Any]]:
    target = Path(path)
    if not target.exists() and not target.is_symlink():
        return None
    info = target.lstat()
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise RefusalError("admin-state.json deve ser arquivo regular sem symlink")
    if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600:
        raise RefusalError("admin-state.json deve pertencer ao usuário atual e ter modo 0600")
    try:
        raw = target.read_bytes()
        if len(raw) > 128 * 1024:
            raise StateError("admin-state.json excede o limite")
        value = _json_loads_strict(raw.decode("utf-8"))
    except (OSError, UnicodeError) as exc:
        raise StateError("não foi possível ler admin-state.json") from exc
    return _validate_receipt(value)


def _write_owned_json(path: Path, value: Mapping[str, Any]) -> None:
    _reject_unicode_controls(value, ProvisionError)
    if path.exists() or path.is_symlink():
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            raise RefusalError(f"destino não é arquivo regular sem symlink: {path.name}")
    _CLONE.atomic_write_json(path, dict(value), mode=0o600)
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
        raise RefusalError("artefato escrito não é arquivo regular do usuário atual")
    os.chmod(path, 0o600)


def _utc_now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat()


# ---------------------------------------------------------------------------
# Non-secret code bundle and serial receiver
# ---------------------------------------------------------------------------


def _read_source(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise ProvisionError(f"código guest ausente ou ilegível: {path.name}") from exc


def build_code_bundle(manifest: Mapping[str, Any]) -> Tuple[str, str, Dict[str, Any]]:
    """Return compressed base64 bundle, digest and its exact safe object."""
    try:
        normalized = _NETWORK.validate_manifest(dict(manifest))
    except Exception as exc:
        raise ProvisionError("manifesto inválido para bundle") from exc
    bundle: Dict[str, Any] = {
        "guestadmin": _read_source(GUEST_ADMIN_SOURCE),
        "bootstrapnetwork": _read_source(NETWORK_SOURCE),
        "manifest.json": normalized,
    }
    # Source files are trusted transport payloads and necessarily contain LF;
    # the manifest remains subject to the host's Unicode-control gate.
    _reject_unicode_controls(normalized, ProvisionError)
    payload = _canonical_json(bundle, reject_controls=False)
    if len(payload) > MAX_BUNDLE_BYTES:
        raise ProvisionError("bundle guest excede o limite")
    compressed = zlib.compress(payload, 9)
    encoded = base64.b64encode(compressed).decode("ascii")
    return encoded, hashlib.sha256(compressed).hexdigest(), bundle


def _receiver_source() -> str:
    # Keep this receiver fixed and key-whitelisted.  It never evaluates a
    # bundle value as code and never accepts a path from the bundle.
    return r'''import base64,json,os,sys,tempfile,zlib
root=sys.argv[1]; nonce=sys.argv[2]
keys={"guestadmin":"truenas-bootstrap-admin.py","bootstrapnetwork":"truenas-bootstrap-network.py","manifest.json":"manifest.json"}
def out(v):
    sys.stdout.write(v+"\n"); sys.stdout.flush()
def fail():
    out("ADMIN_CODE_ERROR_"+nonce); raise SystemExit(2)
out("ADMIN_CODE_READY_"+nonce)
parts=[]; i=0
while True:
    line=sys.stdin.readline()
    if not line: fail()
    line=line.rstrip("\r\n")
    if len(line)>1800: fail()
    if line=="END"+nonce: break
    if not line or any(c not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/=" for c in line): fail()
    parts.append(line); out("ADMIN_CODE_ACK_"+nonce+"_"+str(i)); i+=1
try:
    raw=zlib.decompress(base64.b64decode("".join(parts),validate=True))
    if len(raw)>1048576: fail()
    obj=json.loads(raw.decode("utf-8"))
    if not isinstance(obj,dict) or set(obj)!=set(keys): fail()
    os.makedirs(root,mode=0o700,exist_ok=True)
    if os.path.islink(root): fail()
    for key,name in keys.items():
        value=obj[key]
        if key=="manifest.json": data=json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(",",":"),allow_nan=False).encode("utf-8")
        else:
            if not isinstance(value,str): fail()
            data=value.encode("utf-8")
        if len(data)>1048576: fail()
        dest=os.path.join(root,name)
        fd,tmp=tempfile.mkstemp(prefix=".admin-",dir=root)
        try:
            os.fchmod(fd,0o600)
            with os.fdopen(fd,"wb") as h:
                h.write(data); h.flush(); os.fsync(h.fileno())
            os.replace(tmp,dest); os.chmod(dest,0o600)
        finally:
            try: os.unlink(tmp)
            except OSError: pass
    out("ADMIN_CODE_DONE_"+nonce)
except Exception:
    fail()
'''


def build_receiver_command(vmid: int, nonce: str) -> str:
    _require_vmid(vmid)
    if not re.fullmatch(r"[0-9a-f]{16,64}", nonce):
        raise ProvisionError("nonce inválido")
    receiver_b64 = base64.b64encode(_receiver_source().encode("utf-8")).decode("ascii")
    one_line = "import base64;exec(base64.b64decode(" + repr(receiver_b64) + "))"
    code = shlex.quote(one_line)
    root = f"/run/truenas-admin-{vmid}"
    return f"python3 -c {code} {shlex.quote(root)} {shlex.quote(nonce)}"


def _chunked(value: str, size: int = MAX_CHUNK) -> List[str]:
    if size < 1 or size > MAX_CHUNK:
        raise ProvisionError("tamanho de chunk inválido")
    return [value[index : index + size] for index in range(0, len(value), size)] or [""]


class _ProtocolReader:
    """Bounded serial reader retaining protocol output only in memory."""

    def __init__(self, serial: Any, limit: int = MAX_SERIAL_OUTPUT):
        self.serial = serial
        self.limit = limit
        self.data = ""

    def _append(self, chunk: Any) -> None:
        if isinstance(chunk, bytes):
            text = chunk.decode("utf-8", errors="replace")
        else:
            text = str(chunk)
        self.data += text
        if len(self.data.encode("utf-8", errors="replace")) > self.limit:
            raise GuestOutputError("saída serial excede limite")

    def wait_any(self, markers: Sequence[str], deadline: float, start: int = 0) -> Tuple[str, str]:
        wanted = [marker for marker in markers if marker]
        if not wanted:
            raise ProvisionError("marcadores seriais ausentes")
        while True:
            for marker in wanted:
                if self.data.find(marker, start) >= 0:
                    return self.data, marker
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ProvisionError("timeout aguardando marcador serial")
            sock = getattr(self.serial, "sock", None)
            if sock is not None:
                try:
                    chunk = sock.recv(16 * 1024)
                except TimeoutError:
                    continue
                except OSError as exc:
                    raise ProvisionError("falha lendo serial") from exc
                if not chunk:
                    raise ProvisionError("serial encerrou a conexão")
                self._append(chunk)
                continue
            # Fakes may expose the OR operation directly.  This is also useful
            # for deterministic tests without creating a UNIX socket.
            collect_any = getattr(self.serial, "collect_until_any", None)
            if callable(collect_any):
                try:
                    value = collect_any(wanted, timeout=max(1, int(remaining)), limit=self.limit)
                except TypeError:
                    value = collect_any(wanted, max(1, int(remaining)), self.limit)
                if isinstance(value, tuple) and len(value) == 2:
                    chunk, matched = value
                else:
                    chunk, matched = value, None
                self._append(chunk)
                # An adapter's match hint is not evidence by itself: a tty
                # echo (or a fragmented hint) must not satisfy the ACK unless
                # the complete marker is present in the accumulated bytes.
                if matched in wanted and self.data.find(str(matched), start) >= 0:
                    return self.data, str(matched)
                for marker in wanted:
                    if self.data.find(marker, start) >= 0:
                        return self.data, marker
                continue
            collect = getattr(self.serial, "collect_until", None)
            if callable(collect):
                # A fake with only the sibling API normally returns when its
                # requested marker appears; scan the returned text for OR.
                try:
                    value = collect([wanted[0]], timeout=max(1, int(remaining)), limit=self.limit)
                except TypeError:
                    value = collect([wanted[0]], max(1, int(remaining)), self.limit)
                self._append(value)
                for marker in wanted:
                    if self.data.find(marker, start) >= 0:
                        return self.data, marker
                continue
            raise ProvisionError("console serial sem adaptador de leitura")


def _send_line(serial: Any, value: str) -> None:
    if "\n" in value or "\r" in value:
        raise ProvisionError("linha serial contém quebra de linha inesperada")
    serial.send(value + "\n")


def _new_nonce() -> str:
    # secrets is intentionally not imported into command construction; a
    # nonce is an opaque marker, never a credential.
    return secrets.token_hex(8)


def _shell_ready_command(nonce: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{16,64}", nonce):
        raise ProvisionError("nonce inválido")
    return (
        "__MANUS_ADMIN_STTY=$(stty -g) && "
        "__MANUS_ADMIN_ECHO=$(python3 -c "
        "'import termios,sys; print(1 if termios.tcgetattr(sys.stdin.fileno())[3] & termios.ECHO else 0)') && "
        "stty -echo && set +o history && "
        "unset HISTFILE && printf '%s%s\\n' 'ADMIN_SHELL_' " + shlex.quote("READY_" + nonce)
    )


def _shell_cleanup_command() -> str:
    # Restore only the captured ECHO bit.  Replaying stty -g would overwrite
    # baud, line discipline and input flags changed by the guest meanwhile.
    # The fallback keeps echo on if the shell lost the variable; history is
    # intentionally not restored and no secret is ever sent again.
    return (
        'if [ "${__MANUS_ADMIN_ECHO:-}" = 1 ]; then stty echo; '
        'elif [ "${__MANUS_ADMIN_ECHO:-}" = 0 ]; then stty -echo; '
        'else stty echo; fi; '
        'unset __MANUS_ADMIN_ECHO __MANUS_ADMIN_STTY'
    )


def _restore_shell(serial: Any) -> None:
    """Best-effort tty cleanup; transport failures must not mask the cause."""
    with contextlib.suppress(Exception):
        nonce = _new_nonce()
        marker = "ADMIN_CLEANUP_DONE_" + nonce
        # Keep the complete ACK out of the command text: an echoed command
        # may contain its fragments, but can never contain this marker.
        command = (
            _shell_cleanup_command()
            + "; printf '%s%s%s\\n' 'ADMIN_CLEANUP_' 'DONE_' "
            + shlex.quote(nonce)
        )
        _send_line(serial, command)
        _ProtocolReader(serial).wait_any([marker], time.monotonic() + 5)


def _deploy_code(
    serial: Any,
    vmid: int,
    encoded: str,
    nonce: str,
    timeout: int,
    shell_guard: Optional[List[bool]] = None,
) -> str:
    deadline = time.monotonic() + timeout
    reader = _ProtocolReader(serial)
    if shell_guard is not None:
        # Mark before sending: even a timeout before the ready marker may have
        # changed tty state, so the finally block must still attempt cleanup.
        shell_guard[:] = [True]
    _send_line(serial, _shell_ready_command(nonce))
    reader.wait_any(["ADMIN_SHELL_READY_" + nonce], deadline)
    _send_line(serial, build_receiver_command(vmid, nonce))
    reader.wait_any(["ADMIN_CODE_READY_" + nonce, "ADMIN_CODE_ERROR_" + nonce], deadline)
    if "ADMIN_CODE_ERROR_" + nonce in reader.data and "ADMIN_CODE_READY_" + nonce not in reader.data:
        raise GuestOutputError("receiver guest recusou o bundle")
    for index, chunk in enumerate(_chunked(encoded)):
        _send_line(serial, chunk)
        data, marker = reader.wait_any(
            ["ADMIN_CODE_ACK_" + nonce + "_" + str(index), "ADMIN_CODE_ERROR_" + nonce], deadline
        )
        if marker == "ADMIN_CODE_ERROR_" + nonce:
            raise GuestOutputError("receiver guest recusou um chunk")
    _send_line(serial, "END" + nonce)
    reader.wait_any(["ADMIN_CODE_DONE_" + nonce, "ADMIN_CODE_ERROR_" + nonce], deadline)
    if "ADMIN_CODE_ERROR_" + nonce in reader.data and "ADMIN_CODE_DONE_" + nonce not in reader.data:
        raise GuestOutputError("receiver guest não concluiu o bundle")
    return reader.data


def build_guest_command(vmid: int, operation: str, nonce: str, expected_user_id: Any = None) -> str:
    _require_vmid(vmid)
    if operation not in {"apply", "verify"}:
        raise ProvisionError("operation inválida")
    if not re.fullmatch(r"[0-9a-f]{16,64}", nonce):
        raise ProvisionError("nonce inválido")
    root = f"/run/truenas-admin-{vmid}"
    pieces = [
        "python3",
        f"{root}/truenas-bootstrap-admin.py",
        "--manifest",
        f"{root}/manifest.json",
        "--operation",
        operation,
        "--nonce",
        nonce,
        "--password-stdin",
    ]
    if expected_user_id is not None:
        safe_id = _safe_user_id(expected_user_id)
        pieces.extend(["--expected-user-id", str(safe_id)])
    command = " ".join(shlex.quote(item) for item in pieces)
    rc_marker = "HOST_GUEST_RC_" + nonce + "="
    return command + "; rc=$?; printf '\\n" + rc_marker + "%s\\n' \"$rc\""


def read_password_stdin(stream: Any = None) -> str:
    """Read exactly one bounded JSON line; never use env/argv/files."""
    stream = sys.stdin if stream is None else stream
    try:
        raw = stream.read(MAX_SECRET_LINE + 1)
    except Exception as exc:
        raise RefusalError("não foi possível ler --password-stdin") from exc
    if isinstance(raw, bytes):
        try:
            raw = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise RefusalError("senha stdin não é UTF-8") from exc
    if not isinstance(raw, str) or len(raw.encode("utf-8")) > MAX_SECRET_LINE:
        raise RefusalError("linha de senha excede 4096 bytes")
    if not raw.endswith("\n") or raw.count("\n") != 1 or "\r" in raw:
        raise RefusalError("senha stdin deve ser uma única linha JSON")
    value = _json_loads_strict(raw[:-1])
    if not isinstance(value, dict) or set(value) != {"password"} or not isinstance(value["password"], str):
        raise RefusalError("stdin deve conter JSON {password: str}")
    password = value["password"]
    if not password or "\x00" in password or "\r" in password or "\n" in password:
        raise RefusalError("senha inválida")
    if any(unicodedata.category(character).startswith("C") for character in password):
        raise RefusalError("senha contém caractere de controle")
    return password


def _secret_in_value(value: Any, secret: Optional[str] = None, key: str = "") -> bool:
    lowered = key.lower()
    if any(word in lowered for word in ("password", "passwd", "secret", "token", "credential")):
        return True
    if secret and isinstance(value, str) and (value == secret or (len(secret) >= 4 and secret in value)):
        return True
    if isinstance(value, Mapping):
        return any(_secret_in_value(item, secret, str(name)) for name, item in value.items())
    if isinstance(value, (list, tuple)):
        return any(_secret_in_value(item, secret, key) for item in value)
    return False


def _secret_echoed(output: str, secret: Optional[str]) -> bool:
    if not secret:
        return False
    encoded = json.dumps(secret, ensure_ascii=False)
    if re.search(r'"password"\s*:\s*' + re.escape(encoded), output):
        return True
    return any(line.rstrip("\r") == secret for line in output.splitlines())


def _extract_frame(output: str, nonce: str) -> Tuple[Dict[str, Any], int]:
    begin = "ADMIN_RESULT_BEGIN_" + nonce
    end = "ADMIN_RESULT_END_" + nonce
    starts = [match.start() for match in re.finditer(re.escape(begin), output)]
    ends = [match.start() for match in re.finditer(re.escape(end), output)]
    if len(starts) != 1 or len(ends) != 1 or ends[0] <= starts[0]:
        raise GuestOutputError("resultado admin sem frame único")
    payload = output[starts[0] + len(begin) : ends[0]].strip()
    value = _json_loads_strict(payload.replace("\r", "").replace("\n", ""))
    if not isinstance(value, dict):
        raise GuestOutputError("resultado admin não é objeto")
    marker = "HOST_GUEST_RC_" + nonce + "="
    matches = re.findall(re.escape(marker) + r"(-?[0-9]+)", output)
    if len(matches) != 1:
        raise GuestOutputError("RC guest ausente ou duplicado")
    return value, int(matches[0])


def _safe_error_code(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, Mapping):
        value = value.get("code")
    if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,80}", value):
        return value
    return "guest_error"


def _safe_report(result: Mapping[str, Any], secret: Optional[str] = None) -> Dict[str, Any]:
    _reject_unicode_controls(result, GuestOutputError)
    if _secret_in_value(result, secret):
        raise GuestOutputError("resultado guest contém campo secreto")
    report: Dict[str, Any] = {}
    for key in REPORT_KEYS:
        if key not in result or key == "error":
            continue
        value = result[key]
        if key in {"changed", "admin_changed"}:
            if type(value) is not bool:
                raise GuestOutputError(f"campo guest inválido: {key}")
        elif key in {"manifestsha"}:
            _safe_sha(value, key)
        elif key == "username" and value != ADMIN_USERNAME:
            raise GuestOutputError("username guest divergente")
        elif key in {"status", "result"}:
            if not isinstance(value, str) or not value or len(value) > 64:
                raise GuestOutputError(f"campo guest inválido: {key}")
        elif key == "user_id":
            if value is not None:
                _safe_user_id(value)
        report[key] = value
    if "error" in result:
        report["error"] = _safe_error_code(result.get("error"))
    return report


def validate_guest_result(
    result: Mapping[str, Any],
    *,
    operation: str,
    manifestsha: str,
    product_uuid: str,
    expected_user_id: Any = None,
    secret: Optional[str] = None,
) -> Dict[str, Any]:
    if not isinstance(result, dict):
        raise GuestOutputError("resultado guest inválido")
    _reject_unicode_controls(result, GuestOutputError)
    if _secret_in_value(result, secret):
        raise GuestOutputError("resultado guest contém segredo")
    if result.get("status") != "ok":
        raise GuestOutputError("guest não terminou com status ok")
    if result.get("manifestsha") != manifestsha:
        raise GuestOutputError("manifestsha guest divergente")
    if result.get("username") != ADMIN_USERNAME:
        raise GuestOutputError("username guest divergente")
    user_id = _safe_user_id(result.get("user_id"))
    if expected_user_id is not None and str(user_id) != str(_safe_user_id(expected_user_id)):
        raise GuestOutputError("user_id guest divergente do recibo")
    wanted = APPLY_RESULTS if operation == "apply" else VERIFY_RESULTS
    result_name = result.get("result")
    if result_name not in wanted:
        raise GuestOutputError("resultado guest não aprovado")
    changed = result.get("changed")
    admin_changed = result.get("admin_changed")
    if type(changed) is not bool or type(admin_changed) is not bool:
        raise GuestOutputError("flags guest devem ser booleanos reais")
    if result_name == "no_op" and (changed is not False or admin_changed is not False):
        raise GuestOutputError("no_op guest deve declarar flags falsas")
    if operation == "verify" and (changed is not False or admin_changed is not False):
        raise GuestOutputError("verify guest deve declarar flags falsas")
    if operation == "apply" and result_name != "no_op" and (changed is not True or admin_changed is not True):
        raise GuestOutputError("criação guest deve declarar flags verdadeiras")
    if operation == "apply" and result_name == "no_op" and expected_user_id is None:
        raise GuestOutputError("no_op exige user_id previamente conhecido no recibo")
    checks = result.get("checks")
    if not isinstance(checks, dict) or not checks:
        raise GuestOutputError("guest não forneceu checks de identidade")
    required = {"account_verified", "full_admin", "root_disabled", "ssh_disabled", "network_unchanged", "identity_verified"}
    if set(checks) != required | {"authenticated"} or any(type(value) is not bool for value in checks.values()):
        raise GuestOutputError("schema dos checks guest divergente")
    if any(checks[name] is not True for name in required):
        raise GuestOutputError("checks de identidade guest não aprovados")
    if result.get("result") != "no_op" and checks["authenticated"] is not True:
        raise GuestOutputError("autenticação administrativa não aprovada")
    # Host-side identity is intentionally required in addition to guest checks.
    if result.get("product_uuid", product_uuid).lower() != product_uuid.lower() if isinstance(result.get("product_uuid", product_uuid), str) else True:
        raise GuestOutputError("product_uuid guest divergente")
    return {
        "status": "ok",
        "result": str(result_name),
        "changed": changed,
        "admin_changed": admin_changed,
        "manifestsha": manifestsha,
        "username": ADMIN_USERNAME,
        "user_id": user_id,
        "checks": checks,
        "report": _safe_report(result, secret),
    }


def _trusted_postfailure_user_id(
    report: Any,
    *,
    operation: str,
    manifestsha: str,
) -> Optional[int]:
    """Return only a proven newly-created id from an initial apply failure."""
    if operation != "apply" or not isinstance(report, dict):
        return None
    if report.get("status") != "postfailure" or report.get("result") != "postfailure":
        return None
    if report.get("username") != ADMIN_USERNAME:
        return None
    report_manifest = report.get("manifestsha")
    if not isinstance(report_manifest, str) or report_manifest.lower() != manifestsha.lower():
        return None
    if type(report.get("changed")) is not bool or type(report.get("admin_changed")) is not bool:
        return None
    if report.get("changed") is not True or report.get("admin_changed") is not True:
        return None
    checks = report.get("checks")
    required = {
        "account_verified",
        "full_admin",
        "root_disabled",
        "ssh_disabled",
        "network_unchanged",
        "identity_verified",
        "authenticated",
    }
    if (
        not isinstance(checks, dict)
        or set(checks) != required
        or any(type(value) is not bool for value in checks.values())
        or any(checks[name] is not True for name in {"identity_verified", "account_verified", "full_admin"})
    ):
        return None
    user_id = report.get("user_id")
    if user_id is None:
        return None
    try:
        return _safe_user_id(user_id)
    except GuestOutputError:
        return None


def _receipt_from_result(
    preflight: Mapping[str, Any],
    result: Mapping[str, Any],
    *,
    operation: str,
    code_sha: str,
    status: str = "configured",
) -> Dict[str, Any]:
    value = {
        "schema": SCHEMA,
        "vmid": int(preflight["vmid"]),
        "product_uuid": str(preflight["product_uuid"]).lower(),
        "manifestsha": str(preflight["manifestsha"]).lower(),
        "username": ADMIN_USERNAME,
        "user_id": result.get("user_id"),
        "status": status,
        "code_sha": code_sha,
        "operation": operation,
        "result": str(result.get("result", "attempted")),
        "changed": bool(result.get("changed", False)),
        "admin_changed": bool(result.get("admin_changed", False)),
        "checks": dict(result.get("checks", {})) if isinstance(result.get("checks"), dict) else {},
        "created_utc": _utc_now(),
    }
    return _validate_receipt(value)


# ---------------------------------------------------------------------------
# Guest protocol and public operation
# ---------------------------------------------------------------------------


def _guest_protocol_once(
    serial: Any,
    *,
    preflight: Mapping[str, Any],
    operation: str,
    encoded_bundle: str,
    code_sha: str,
    timeout: int,
    password_stdin: bool,
    password_stream: Any = None,
    expected_user_id: Any = None,
    started_flag: Optional[List[bool]] = None,
    shell_guard: Optional[List[bool]] = None,
) -> Tuple[Dict[str, Any], Dict[str, Any], bool]:
    vmid = int(preflight["vmid"])
    nonce = _new_nonce()
    operation_deadline = time.monotonic() + timeout
    remaining = max(1, int(operation_deadline - time.monotonic()))
    _deploy_code(serial, vmid, encoded_bundle, nonce, remaining, shell_guard=shell_guard)
    command = build_guest_command(vmid, operation, nonce, expected_user_id)
    reader = _ProtocolReader(serial)
    # This command has no credential.  It is safe to retain only in memory.
    _send_line(serial, command)
    guest_started = True
    if started_flag is not None:
        started_flag[:] = [True]
    deadline = operation_deadline
    password_sent = False
    result_end_seen = False
    cursor = 0
    secret_value: Optional[str] = None
    while True:
        markers = [
            "ADMIN_PASSWORD_READY_" + nonce,
            "ADMIN_RESULT_END_" + nonce,
            "HOST_GUEST_RC_" + nonce + "=",
        ]
        data, marker = reader.wait_any(markers, deadline, start=cursor)
        marker_position = data.find(marker, cursor)
        cursor = marker_position + len(marker)
        if marker == "ADMIN_PASSWORD_READY_" + nonce:
            if password_sent:
                raise GuestOutputError("guest solicitou senha duplicadamente")
            if not password_stdin:
                raise RefusalError("guest solicitou senha; use --password-stdin")
            # Reading starts only after the host shell-ready marker and the
            # guest's explicit password-ready marker.  The line is bounded and
            # is sent as stdin, never as an argument or command fragment.
            password = read_password_stdin(password_stream)
            secret_value = password
            secret_line = json.dumps({"password": password}, ensure_ascii=False, separators=(",", ":")) + "\n"
            if len(secret_line.encode("utf-8")) > MAX_SECRET_LINE:
                raise RefusalError("linha de senha excede 4096 bytes")
            serial.send(secret_line)
            password_sent = True
            continue
        if marker == "ADMIN_RESULT_END_" + nonce:
            result_end_seen = True
            # The shell appends HOST_GUEST_RC after the guest exits.  Continue
            # reading rather than treating the result frame as completion.
            if "HOST_GUEST_RC_" + nonce + "=" not in data:
                data, _ = reader.wait_any(["HOST_GUEST_RC_" + nonce + "="], deadline, start=cursor)
                cursor = data.find("HOST_GUEST_RC_" + nonce + "=", cursor) + len("HOST_GUEST_RC_" + nonce + "=")
            break
        if marker == "HOST_GUEST_RC_" + nonce + "=" and result_end_seen:
            break
        if marker == "HOST_GUEST_RC_" + nonce + "=" and not result_end_seen:
            raise GuestOutputError("RC guest chegou antes do resultado")
    # O prefixo pode chegar num pacote separado do número/newline. Não inferir RC.
    rc_pattern = re.escape("HOST_GUEST_RC_" + nonce + "=") + r"-?\d+\r?\n"
    while re.search(rc_pattern, reader.data) is None:
        reader.wait_any(["\n"], deadline, start=len(reader.data))
    output = reader.data
    # Never persist or report this raw output.  A password echo is a hard
    # protocol failure, not something to redact into an artifact.
    if _secret_echoed(output, secret_value):
        raise GuestOutputError("saída serial contém campo secreto")
    result, rc = _extract_frame(output, nonce)
    safe_report = _safe_report(result, secret_value)
    if rc != 0:
        error = GuestOutputError("guest retornou código de erro")
        setattr(error, "safe_report", safe_report)
        raise error
    try:
        approved = validate_guest_result(
            result,
            operation=operation,
            manifestsha=str(preflight["manifestsha"]),
            product_uuid=str(preflight["product_uuid"]),
            expected_user_id=expected_user_id,
            # Secret is intentionally not retained after the send; result fields
            # are checked structurally and the raw stream is never saved.
            secret=secret_value,
        )
    except BaseException as exc:
        setattr(exc, "safe_report", safe_report)
        raise
    return approved, result, guest_started


def _guest_protocol(
    serial: Any,
    *,
    preflight: Mapping[str, Any],
    operation: str,
    encoded_bundle: str,
    code_sha: str,
    timeout: int,
    password_stdin: bool,
    password_stream: Any = None,
    expected_user_id: Any = None,
    started_flag: Optional[List[bool]] = None,
) -> Tuple[Dict[str, Any], Dict[str, Any], bool]:
    shell_guard: List[bool] = [False]
    try:
        return _guest_protocol_once(
            serial,
            preflight=preflight,
            operation=operation,
            encoded_bundle=encoded_bundle,
            code_sha=code_sha,
            timeout=timeout,
            password_stdin=password_stdin,
            password_stream=password_stream,
            expected_user_id=expected_user_id,
            started_flag=started_flag,
            shell_guard=shell_guard,
        )
    finally:
        if shell_guard[0]:
            _restore_shell(serial)


def build_plan(state_file: os.PathLike[str] | str, operation: str, timeout: int = DEFAULT_TIMEOUT) -> Dict[str, Any]:
    timeout = _require_timeout(timeout)
    if operation not in {"apply", "verify"}:
        raise ProvisionError("operation inválida")
    state = read_state(state_file)
    vmid = state.get("vmid")
    return {
        "result": "plan",
        "dry_run": True,
        "operation": operation,
        "state": str(Path(state_file)),
        "vmid": vmid,
        "actions": [
            "read and validate network_applied target state",
            "read qm config/status without qm set",
            "deploy fixed non-secret admin bundle over observed serial shell",
            "run guest admin protocol and write only a separate admin-state receipt",
        ],
    }


def run_admin(
    state_file: os.PathLike[str] | str,
    *,
    operation: str,
    apply: bool = False,
    console_ready: bool = False,
    serial_shell: bool = False,
    password_stdin: bool = False,
    password_stream: Any = None,
    report_path: Optional[os.PathLike[str] | str] = None,
    timeout: int = DEFAULT_TIMEOUT,
    runner: Any = None,
    serial_factory: Any = None,
) -> Dict[str, Any]:
    """Apply or verify admin through the serial-only guest protocol.

    ``apply=False`` is a host dry-run for the apply operation.  Verify is
    inherently read-only on PVE and may be executed without the apply flag.
    """
    timeout = _require_timeout(timeout)
    if operation not in {"apply", "verify"}:
        raise ProvisionError("operation inválida")
    if operation == "apply" and not apply:
        return build_plan(state_file, operation, timeout)
    if not console_ready or not serial_shell:
        raise RefusalError("operação admin exige --console-ready e --serial-shell")
    _ensure_root()
    state_path = Path(state_file)
    work = state_path.parent
    receipt_file = receipt_path(state_path)
    if report_path is not None and Path(report_path).resolve() in {state_path.resolve(), receipt_file.resolve()}:
        raise RefusalError("report não pode sobrescrever state original nem recibo administrativo")
    existing = read_receipt(receipt_file)
    runner = runner or CommandRunner()
    serial_factory = serial_factory or SerialConsole
    with ProcessLock(work / ".lock"):
        # Re-read after acquiring the lock so two invocations cannot both
        # decide to create the same receipt.
        existing = read_receipt(receipt_file)
        state = read_state(state_path)
        current_config = parse_qm_config(runner.qm_config(int(state["vmid"])))
        preflight = validate_admin_preflight(state, current_config, runner)
        if existing is not None:
            if existing["vmid"] != preflight["vmid"] or existing["product_uuid"].lower() != preflight["product_uuid"].lower() or existing["manifestsha"].lower() != preflight["manifestsha"].lower():
                raise StateError("admin-state.json não pertence ao target atual")
            if operation == "apply" and existing["status"] in {"ambiguous", "attempted"}:
                raise RefusalError("admin-state.json impede retry; execute --operation verify")
            if operation == "verify" and existing["status"] in {"ambiguous", "attempted"} and existing["user_id"] is None:
                raise RefusalError("verify exige user_id conhecido no receipt ambiguous")
        encoded, code_sha, bundle = build_code_bundle(preflight["manifest"])
        # Explicitly keep the bundle object alive only for this call; it has no
        # password field and is not written to disk or placed in argv.
        del bundle
        expected_user_id = existing.get("user_id") if existing is not None else None
        if expected_user_id is not None:
            _safe_user_id(expected_user_id)
        serial_context = serial_factory(preflight["vmid"]) if callable(serial_factory) else serial_factory
        guest_started = False
        started_flag: List[bool] = [False]
        try:
            with serial_context as serial:
                approved, raw_result, guest_started = _guest_protocol(
                    serial,
                    preflight=preflight,
                    operation=operation,
                    encoded_bundle=encoded,
                    code_sha=code_sha,
                    timeout=timeout,
                    password_stdin=password_stdin,
                    password_stream=password_stream,
                    expected_user_id=expected_user_id,
                    started_flag=started_flag,
                )
            report = approved["report"]
            if report_path is not None:
                report_file = Path(report_path)
                if report_file.resolve() == receipt_file.resolve():
                    raise RefusalError("report não pode sobrescrever admin-state.json")
                _write_owned_json(report_file, report)
            receipt = _receipt_from_result(preflight, approved, operation=operation, code_sha=code_sha)
            _write_owned_json(receipt_file, receipt)
            return {
                "result": "admin_configured" if operation == "apply" else "admin_verified",
                "status": "ok",
                "receipt": str(receipt_file),
                "report": str(report_path) if report_path is not None else None,
                "vmid": preflight["vmid"],
                "user_id": approved["user_id"],
                "manifestsha": preflight["manifestsha"],
                "changed": approved["changed"],
                "guest_result": approved["result"],
            }
        except (TimeoutError, ProvisionError, RefusalError, StateError, GuestOutputError) as exc:
            # Once the guest command was sent a timeout/transport failure can
            # follow a successful mutation.  Mark ambiguity and forbid retry;
            # do not reset the VM, disable the network or touch original state.
            guest_started = guest_started or started_flag[0]
            safe_report = getattr(exc, "safe_report", None)
            if report_path is not None and isinstance(safe_report, dict):
                with contextlib.suppress(Exception):
                    _write_owned_json(Path(report_path), safe_report)
            if guest_started and (existing is None or existing.get("status") != "ambiguous"):
                safe_status = safe_report.get("status") if isinstance(safe_report, dict) else None
                receipt_status = "attempted" if safe_status in {"refusal", "postfailure"} else "ambiguous"
                safe_user_id_value = expected_user_id
                if safe_user_id_value is None:
                    safe_user_id_value = _trusted_postfailure_user_id(
                        safe_report,
                        operation=operation,
                        manifestsha=str(preflight["manifestsha"]),
                    )
                ambiguous = {
                    "schema": SCHEMA,
                    "vmid": preflight["vmid"],
                    "product_uuid": preflight["product_uuid"],
                    "manifestsha": preflight["manifestsha"],
                    "username": ADMIN_USERNAME,
                    "user_id": safe_user_id_value,
                    "status": receipt_status,
                    "code_sha": code_sha,
                    "operation": operation,
                    "result": safe_report.get("result", receipt_status) if isinstance(safe_report, dict) else receipt_status,
                    "changed": bool(safe_report.get("changed", False)) if isinstance(safe_report, dict) else False,
                    "admin_changed": bool(safe_report.get("admin_changed", False)) if isinstance(safe_report, dict) else False,
                    "checks": dict(preflight["checks"]),
                    "created_utc": _utc_now(),
                }
                with contextlib.suppress(Exception):
                    _write_owned_json(receipt_file, _validate_receipt(ambiguous))
            raise


def _emit(record: Mapping[str, Any]) -> None:
    _reject_unicode_controls(record, ProvisionError)
    print("MANUS_ADMIN_BEGIN")
    print(json.dumps(dict(record), ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False))
    print("MANUS_ADMIN_END")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Provisionar truenas_admin pelo shell root serial observado")
    parser.add_argument("--state", required=True)
    parser.add_argument("--operation", choices=("apply", "verify"), required=True)
    parser.add_argument("--apply", action="store_true", help="executar apply real; sem esta flag apply é somente plano")
    parser.add_argument("--console-ready", action="store_true")
    parser.add_argument("--serial-shell", action="store_true")
    parser.add_argument("--password-stdin", action="store_true")
    parser.add_argument("--report")
    parser.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parser().parse_args(argv)
    try:
        # Apply without --apply is the only dry-run path and deliberately does
        # not read stdin, open serial, check root or invoke a command runner.
        result = run_admin(
            args.state,
            operation=args.operation,
            apply=args.apply,
            console_ready=args.console_ready,
            serial_shell=args.serial_shell,
            password_stdin=args.password_stdin,
            report_path=args.report,
            timeout=args.timeout,
        )
        _emit(result)
        return 0
    except BaseException as exc:
        _emit({"result": "failure", "status": "failed", "error": "admin_operation_failed", "error_type": type(exc).__name__})
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
