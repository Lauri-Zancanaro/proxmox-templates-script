#!/usr/bin/env python3
"""Bootstrap local de rede para TrueNAS SCALE CE 25.10.8.

O módulo é deliberadamente importável sem executar comandos.  O único caminho
que conversa com o guest é o adaptador :class:`Runtime`, que usa somente
comandos locais com listas de argumentos e chamadas ``midclt`` fixas.  Não há
Cloud-Init, user-data, cluster, API remota, credenciais ou execução de entrada
do operador.
"""

from __future__ import annotations

import argparse
import ast
import contextlib
import fcntl
import hashlib
import ipaddress
import json
import os
import re
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

EXPECTED_VERSION = "25.10.8"
_KNOWN_VERSION_STRINGS = {
    EXPECTED_VERSION: EXPECTED_VERSION,
    f"TrueNAS-{EXPECTED_VERSION}": EXPECTED_VERSION,
}
MAX_JSON_BYTES = 64 * 1024
DEFAULT_READY_TIMEOUT = 180
DEFAULT_CHECKIN_TIMEOUT = 120
DEFAULT_LOCK_PATH = "/run/truenas-bootstrap-network.lock"
AUDIT_BEGIN = "MANUS_BOOTSTRAP_BEGIN"
AUDIT_END = "MANUS_BOOTSTRAP_END"
MANIFEST_KEYS = frozenset(
    {
        "source_vmid",
        "vmid",
        "product_uuid",
        "bootdisk_serial",
        "mac",
        "hostname",
        "domain",
        "ipv4",
        "gateway",
        "dns",
        "validation",
    }
)
VALIDATION_KEYS = frozenset({"tcp_host", "tcp_port"})


class BootstrapError(Exception):
    """Erro operacional ou de contrato sem expor saída bruta do guest."""


class ManifestError(BootstrapError):
    """Manifesto inválido, ambíguo ou com tipos incorretos."""


class RefusalError(BootstrapError):
    """Pré-condição insegura: a operação é recusada antes de mutar o guest."""


class VerificationError(BootstrapError):
    """A configuração aplicada não passou na verificação final."""


def normalize_truenas_version(value: Any) -> Optional[str]:
    """Normaliza somente os identificadores de versão documentados."""
    if not isinstance(value, str):
        return None
    return _KNOWN_VERSION_STRINGS.get(value)


def _strict_object_pairs(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
    result: Dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ManifestError(f"chave JSON duplicada: {key}")
        result[key] = value
    return result


def _reject_constant(value: str) -> None:
    raise ManifestError(f"constante JSON inválida: {value}")


def _strict_json_bytes(raw: bytes) -> Any:
    if len(raw) > MAX_JSON_BYTES:
        raise ManifestError("manifesto excede 64 KiB")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ManifestError("manifesto não é UTF-8") from exc
    try:
        return json.loads(
            text,
            object_pairs_hook=_strict_object_pairs,
            parse_constant=_reject_constant,
        )
    except ManifestError:
        raise
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise ManifestError("JSON do manifesto inválido") from exc


def _require_string(value: Any, field: str) -> str:
    if not isinstance(value, str):
        raise ManifestError(f"{field} deve ser string")
    if not value:
        raise ManifestError(f"{field} não pode ser vazio")
    if "\x00" in value or "\r" in value or "\n" in value:
        raise ManifestError(f"{field} contém caractere proibido")
    return value


def _require_int(value: Any, field: str, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ManifestError(f"{field} deve ser inteiro")
    if value < minimum or value > maximum:
        raise ManifestError(f"{field} fora do intervalo permitido")
    return value


def _canonical_uuid(value: Any, field: str) -> str:
    text = _require_string(value, field)
    try:
        parsed = uuid.UUID(text)
    except (ValueError, AttributeError) as exc:
        raise ManifestError(f"{field} deve ser UUID canônico") from exc
    # UUID(...).urn aceita formas não canônicas; exigir exatamente a forma com
    # hífens, mas normalizar letras para que o digest seja determinístico.
    if not re.fullmatch(
        r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}",
        text,
    ):
        raise ManifestError(f"{field} deve usar UUID hexadecimal com hífens")
    if parsed.int == 0:
        raise ManifestError(f"{field} não pode ser UUID zero")
    return str(parsed)


def _canonical_mac(value: Any) -> str:
    text = _require_string(value, "mac")
    compact = re.sub(r"[-:.]", "", text)
    if not re.fullmatch(r"[0-9a-fA-F]{12}", compact):
        raise ManifestError("mac deve ser um endereço MAC hexadecimal")
    raw = bytes.fromhex(compact)
    if raw == b"\x00" * 6 or raw[0] & 1:
        raise ManifestError("mac deve ser unicast e diferente de 00:00:00:00:00:00")
    return ":".join(f"{byte:02x}" for byte in raw)


_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$", re.IGNORECASE)


def _canonical_hostname(value: Any) -> str:
    text = _require_string(value, "hostname").lower()
    if len(text) > 63 or not _LABEL_RE.fullmatch(text):
        raise ManifestError("hostname deve ser um único label DNS válido")
    return text


def _canonical_domain(value: Any) -> str:
    text = _require_string(value, "domain").lower()
    if len(text) > 253 or text.endswith(".") or ".." in text:
        raise ManifestError("domain deve ser um domínio DNS válido")
    with contextlib.suppress(ValueError):
        ipaddress.ip_address(text)
        raise ManifestError("domain não pode ser endereço IP")
    labels = text.split(".")
    if any(len(label) > 63 or not _LABEL_RE.fullmatch(label) for label in labels):
        raise ManifestError("domain contém label DNS inválido")
    return text


def _ipv4_unicast(value: Any, field: str) -> ipaddress.IPv4Address:
    text = _require_string(value, field)
    try:
        address = ipaddress.ip_address(text)
    except ValueError as exc:
        raise ManifestError(f"{field} deve ser IPv4") from exc
    if not isinstance(address, ipaddress.IPv4Address):
        raise ManifestError(f"{field} deve ser IPv4")
    # Redes privadas são válidas; endereços especiais não são um endpoint de
    # bootstrap.  0/8 não é coberto por todas as versões do ipaddress.
    if (
        address.is_unspecified
        or address.is_loopback
        or address.is_multicast
        or address.is_reserved
        or address.is_link_local
        or int(str(address).split(".", 1)[0]) == 0
    ):
        raise ManifestError(f"{field} deve ser IPv4 unicast")
    return address


def _canonical_ipv4_cidr(value: Any) -> Tuple[str, ipaddress.IPv4Address, int]:
    text = _require_string(value, "ipv4")
    if text.count("/") != 1:
        raise ManifestError("ipv4 deve estar no formato host/prefixo CIDR")
    host_text, prefix_text = text.split("/")
    host = _ipv4_unicast(host_text, "ipv4")
    if not re.fullmatch(r"(?:0|[1-9][0-9]{0,2})", prefix_text):
        raise ManifestError("prefixo IPv4 inválido")
    prefix = int(prefix_text)
    if not 0 <= prefix <= 32:
        raise ManifestError("prefixo IPv4 fora de 0..32")
    network = ipaddress.ip_network(f"{host}/{prefix}", strict=False)
    if prefix < 31 and (host == network.network_address or host == network.broadcast_address):
        raise ManifestError("ipv4 não pode ser endereço de rede ou broadcast")
    return f"{host}/{prefix}", host, prefix


def _canonical_dns(value: Any) -> List[str]:
    if not isinstance(value, list) or not 1 <= len(value) <= 3:
        raise ManifestError("dns deve conter de 1 a 3 endereços IPv4")
    result: List[str] = []
    seen = set()
    for index, item in enumerate(value):
        address = _ipv4_unicast(item, f"dns[{index}]")
        text = str(address)
        if text in seen:
            raise ManifestError("dns não pode conter duplicatas")
        seen.add(text)
        result.append(text)
    return result


def validate_manifest(manifest: Mapping[str, Any]) -> Dict[str, Any]:
    """Valida e normaliza um manifesto sem executar efeitos colaterais.

    O objeto retornado possui exatamente as chaves do contrato e valores
    canônicos adequados para JSON/digest.  ``bool`` nunca é aceito como inteiro.
    """
    if not isinstance(manifest, dict):
        raise ManifestError("manifesto deve ser objeto JSON")
    if set(manifest) != MANIFEST_KEYS:
        unknown = sorted(set(manifest) - MANIFEST_KEYS)
        missing = sorted(MANIFEST_KEYS - set(manifest))
        details = []
        if unknown:
            details.append("desconhecidas=" + ",".join(unknown))
        if missing:
            details.append("ausentes=" + ",".join(missing))
        raise ManifestError("chaves do manifesto inválidas (" + "; ".join(details) + ")")

    source_vmid = _require_int(manifest["source_vmid"], "source_vmid", 100, 999_999_999)
    vmid = _require_int(manifest["vmid"], "vmid", 100, 999_999_999)
    if source_vmid == vmid:
        raise ManifestError("source_vmid e vmid devem ser distintos")
    product_uuid = _canonical_uuid(manifest["product_uuid"], "product_uuid")
    serial = _require_string(manifest["bootdisk_serial"], "bootdisk_serial")
    expected_serial = f"MANUS-TN-{vmid}"
    if serial != expected_serial:
        raise ManifestError(f"bootdisk_serial deve ser exatamente {expected_serial}")
    mac = _canonical_mac(manifest["mac"])
    hostname = _canonical_hostname(manifest["hostname"])
    domain = _canonical_domain(manifest["domain"])
    ipv4_text, address, prefix = _canonical_ipv4_cidr(manifest["ipv4"])
    gateway = _ipv4_unicast(manifest["gateway"], "gateway")
    network = ipaddress.ip_network(f"{address}/{prefix}", strict=False)
    if gateway == address or gateway not in network:
        raise ManifestError("gateway deve ser IPv4 unicast diferente e na mesma subnet")
    if prefix < 31 and (gateway == network.network_address or gateway == network.broadcast_address):
        raise ManifestError("gateway não pode ser rede ou broadcast")
    dns = _canonical_dns(manifest["dns"])
    validation = manifest["validation"]
    if not isinstance(validation, dict) or set(validation) != VALIDATION_KEYS:
        raise ManifestError("validation deve conter exatamente tcp_host e tcp_port")
    tcp_host = _ipv4_unicast(validation["tcp_host"], "validation.tcp_host")
    tcp_port = _require_int(validation["tcp_port"], "validation.tcp_port", 1, 65_535)
    return {
        "source_vmid": source_vmid,
        "vmid": vmid,
        "product_uuid": product_uuid,
        "bootdisk_serial": serial,
        "mac": mac,
        "hostname": hostname,
        "domain": domain,
        "ipv4": ipv4_text,
        "gateway": str(gateway),
        "dns": dns,
        "validation": {"tcp_host": str(tcp_host), "tcp_port": tcp_port},
    }


def load_manifest(path: os.PathLike[str] | str) -> Dict[str, Any]:
    """Carrega, limita, rejeita duplicatas/NaN e normaliza um manifesto."""
    manifest_path = Path(path)
    try:
        with manifest_path.open("rb") as handle:
            raw = handle.read(MAX_JSON_BYTES + 1)
    except (OSError, ValueError) as exc:
        raise ManifestError("não foi possível ler o manifesto") from exc
    return validate_manifest(_strict_json_bytes(raw))


def _canonical_json(value: Any) -> bytes:
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ManifestError("manifesto não é JSON canônico") from exc


def manifest_digest(manifest: Mapping[str, Any]) -> str:
    """Retorna SHA-256 do manifesto normalizado em JSON canônico."""
    normalized = validate_manifest(manifest)
    return hashlib.sha256(_canonical_json(normalized)).hexdigest()


# Alias explícito para consumidores que preferem o nome descritivo.
manifest_sha256 = manifest_digest


def parse_midclt_value(text: str) -> Any:
    """Interpreta JSON e os literais Python emitidos por versões do midclt."""
    value = text.strip()
    if value == "True":
        return True
    if value == "False":
        return False
    if value == "None":
        return None
    try:
        return json.loads(value, parse_constant=_reject_constant)
    except (TypeError, ValueError, json.JSONDecodeError):
        pass
    try:
        parsed = ast.literal_eval(value)
    except (ValueError, SyntaxError, MemoryError, RecursionError) as exc:
        raise BootstrapError("resposta local midclt inválida") from exc
    if isinstance(parsed, (str, int, float, bool)) or parsed is None or isinstance(parsed, (dict, list)):
        return parsed
    raise BootstrapError("resposta local midclt possui tipo inválido")


def _safe_bool(value: Any, field: str) -> bool:
    if not isinstance(value, bool):
        raise BootstrapError(f"{field} não retornou booleano")
    return value


def _canonical_runtime_mac(value: Any) -> Optional[str]:
    if not isinstance(value, str):
        return None
    compact = re.sub(r"[-:.]", "", value)
    if not re.fullmatch(r"[0-9a-fA-F]{12}", compact):
        return None
    return ":".join(f"{b:02x}" for b in bytes.fromhex(compact))


def _alias_is_ipv4(alias: Mapping[str, Any]) -> bool:
    if alias.get("type") == "INET":
        return True
    if alias.get("type") == "INET6":
        return False
    try:
        return ipaddress.ip_address(str(alias.get("address", "")).split("/", 1)[0]).version == 4
    except ValueError:
        return False


def _alias_ipv4_tuple(alias: Mapping[str, Any]) -> Optional[Tuple[str, int]]:
    if not _alias_is_ipv4(alias):
        return None
    try:
        address = ipaddress.ip_address(str(alias["address"]).split("/", 1)[0])
        netmask = int(alias["netmask"])
    except (KeyError, TypeError, ValueError):
        return None
    if not isinstance(address, ipaddress.IPv4Address) or not 0 <= netmask <= 32:
        return None
    return str(address), netmask


def interface_config_status(interface: Mapping[str, Any], manifest: Mapping[str, Any]) -> Dict[str, Any]:
    """Analisa configuração API sem a alterar; IPv4 inesperado é recusável."""
    desired_ip, desired_prefix_text = str(manifest["ipv4"]).split("/")
    desired_prefix = int(desired_prefix_text)
    aliases = interface.get("aliases", [])
    if not isinstance(aliases, list):
        raise RefusalError("aliases da interface não são uma lista")
    ipv4_aliases = [alias for alias in aliases if isinstance(alias, dict) and _alias_is_ipv4(alias)]
    parsed_ipv4 = [_alias_ipv4_tuple(alias) for alias in ipv4_aliases]
    if any(item is None for item in parsed_ipv4):
        raise RefusalError("interface possui configuração IPv4 ilegível")
    if len(parsed_ipv4) > 1 or (parsed_ipv4 and parsed_ipv4[0] != (desired_ip, desired_prefix)):
        raise RefusalError("interface já possui configuração IPv4 inesperada; não sobrescrever")
    dhcp = interface.get("ipv4_dhcp")
    # Em um clone novo, TrueNAS pode expor DHCP=True enquanto ainda não há
    # aliases IPv4 persistidos. Isso é elegível para a transição DHCP->static;
    # DHCP junto de qualquer alias IPv4 não é uma configuração segura para
    # sobrescrever.
    if dhcp is True and parsed_ipv4:
        raise RefusalError("interface usa DHCP com configuração IPv4 persistida")
    exact = parsed_ipv4 == [(desired_ip, desired_prefix)] and dhcp is False
    if not parsed_ipv4 and dhcp not in (False, None, True):
        raise RefusalError("estado IPv4 da interface é ambíguo")
    return {
        "exact": exact,
        "has_desired_ipv4": bool(parsed_ipv4),
        "aliases": aliases,
        "ipv4_dhcp": dhcp,
    }


def _global_matches(config: Mapping[str, Any], manifest: Mapping[str, Any]) -> bool:
    expected = {
        "hostname": manifest["hostname"],
        "domain": manifest["domain"],
        "ipv4gateway": manifest["gateway"],
        "nameserver1": manifest["dns"][0],
        "nameserver2": manifest["dns"][1] if len(manifest["dns"]) > 1 else "",
        "nameserver3": manifest["dns"][2] if len(manifest["dns"]) > 2 else "",
    }
    return all(config.get(key, "") == value for key, value in expected.items())


def _global_payload(manifest: Mapping[str, Any]) -> Dict[str, Any]:
    return {
        "hostname": manifest["hostname"],
        "domain": manifest["domain"],
        "ipv4gateway": manifest["gateway"],
        "nameserver1": manifest["dns"][0],
        "nameserver2": manifest["dns"][1] if len(manifest["dns"]) > 1 else "",
        "nameserver3": manifest["dns"][2] if len(manifest["dns"]) > 2 else "",
    }


def _global_restore_payload(snapshot: Mapping[str, Any]) -> Dict[str, Any]:
    return {
        key: snapshot.get(key, "")
        for key in ("hostname", "domain", "ipv4gateway", "nameserver1", "nameserver2", "nameserver3")
    }


def _network_aliases_for_update(status: Mapping[str, Any], manifest: Mapping[str, Any]) -> List[Dict[str, Any]]:
    desired_ip, prefix_text = str(manifest["ipv4"]).split("/")
    desired_prefix = int(prefix_text)
    aliases: List[Dict[str, Any]] = []
    found = False
    for original in status["aliases"]:
        if not isinstance(original, dict):
            raise RefusalError("alias de interface não é objeto")
        alias = dict(original)
        if _alias_is_ipv4(alias):
            # A configuração IPv4 existente já foi validada como a desejada.
            alias["type"] = "INET"
            alias["address"] = desired_ip
            alias["netmask"] = desired_prefix
            found = True
        aliases.append(alias)
    if not found:
        aliases.append({"type": "INET", "address": desired_ip, "netmask": desired_prefix})
    return aliases


class Runtime:
    """Adaptador do guest. Todos os pontos de I/O podem ser substituídos em testes."""

    fixed_commands = ("midclt", "ip", "lsblk", "zpool")

    def __init__(self, command_runner: Any = None, clock: Any = None, sleeper: Any = None):
        self._command_runner = command_runner or subprocess.run
        self._clock = clock or time.monotonic
        self._sleeper = sleeper or time.sleep

    def run(self, args: Sequence[str], timeout: int = 30, input_text: Optional[str] = None) -> str:
        if not isinstance(args, (list, tuple)) or not args or any(not isinstance(a, str) for a in args):
            raise BootstrapError("comando local inválido")
        try:
            completed = self._command_runner(
                list(args),
                input=input_text,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
                shell=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise BootstrapError(f"comando local indisponível: {args[0]}") from exc
        if completed.returncode != 0:
            raise BootstrapError(f"comando local falhou: {args[0]}")
        return completed.stdout.strip()

    def ensure_root(self) -> None:
        if os.geteuid() != 0:
            raise RefusalError("--apply/--verify exigem root")

    def ensure_commands(self) -> None:
        for command in self.fixed_commands:
            if not any((Path(directory) / command).is_file() and os.access(Path(directory) / command, os.X_OK) for directory in os.environ.get("PATH", "").split(os.pathsep) if directory):
                raise RefusalError(f"comando local ausente: {command}")

    def call(self, method: str, *params: Any) -> Any:
        return self.call_with_timeout(method, *params, timeout=45)

    def call_with_timeout(self, method: str, *params: Any, timeout: int = 45) -> Any:
        if not re.fullmatch(r"[a-z][a-z0-9_.]+", method):
            raise BootstrapError("método local não permitido")
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
            raise BootstrapError("timeout local inválido")
        args = ["midclt", "call", method]
        for param in params:
            args.append(json.dumps(param, ensure_ascii=False, separators=(",", ":"), allow_nan=False))
        raw = self.run(args, timeout=timeout)
        # O midclt 25.10.8 imprime strings escalares sem aspas. Aceitar
        # somente a versão reconhecida neste método; nunca relaxar o parser
        # dos objetos/booleanos usados nos guards e nas transações de rede.
        if method == "system.version" and normalize_truenas_version(raw) is not None:
            return raw
        return parse_midclt_value(raw)

    def system_version(self) -> str:
        value = self.call("system.version")
        if not isinstance(value, str):
            raise RefusalError("system.version não retornou string")
        return value

    def wait_ready(self, timeout: int) -> None:
        deadline = self._clock() + timeout
        while True:
            if _safe_bool(self.call("system.ready"), "system.ready"):
                return
            if self._clock() >= deadline:
                raise RefusalError("TrueNAS não ficou pronto dentro do prazo")
            self._sleeper(min(0.25, max(0.01, deadline - self._clock())))

    def _read_text(self, path: str, required: bool = True) -> str:
        try:
            return Path(path).read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError) as exc:
            if required:
                raise RefusalError(f"não foi possível ler evidência local: {path}") from exc
            return ""

    def _disk_serial_matches(self, expected: str) -> List[str]:
        try:
            value = json.loads(self.run(["lsblk", "-J", "-o", "NAME,TYPE,SERIAL,PKNAME"], timeout=30))
        except (BootstrapError, json.JSONDecodeError, TypeError, ValueError) as exc:
            raise RefusalError("lsblk não retornou JSON válido") from exc
        matches: List[str] = []

        def visit(nodes: Any) -> None:
            if not isinstance(nodes, list):
                return
            for item in nodes:
                if not isinstance(item, dict):
                    continue
                if item.get("type") == "disk" and item.get("serial") == expected:
                    matches.append(str(item.get("name", "")))
                visit(item.get("children"))

        visit(value.get("blockdevices") if isinstance(value, dict) else None)
        return matches

    def _mac_matches(self, expected: str) -> List[str]:
        try:
            value = json.loads(self.run(["ip", "-j", "link", "show"], timeout=30))
        except (BootstrapError, json.JSONDecodeError, TypeError, ValueError) as exc:
            raise RefusalError("ip link não retornou JSON válido") from exc
        matches = []
        if not isinstance(value, list):
            raise RefusalError("ip link não retornou lista")
        for item in value:
            if not isinstance(item, dict):
                continue
            name = item.get("ifname") or item.get("name")
            address = _canonical_runtime_mac(item.get("address"))
            if name and name != "lo" and address == expected:
                matches.append(str(name))
        return matches

    def _source_marker(self) -> Optional[str]:
        for path in ("/etc/truenas-template-source-vmid", "/etc/proxmox-source-vmid", "/data/truenas-template-source-vmid"):
            marker = self._read_text(path, required=False)
            if marker:
                return marker
        return None

    def collect_identity(self, manifest: Mapping[str, Any]) -> Dict[str, Any]:
        machine_id = self._read_text("/etc/machine-id")
        machine_valid = bool(re.fullmatch(r"[0-9a-f]{32}", machine_id))
        firstboot_pending = Path("/data/first-boot").exists()
        try:
            pool_text = self.run(["zpool", "list", "-H", "-o", "name,health"], timeout=30)
        except BootstrapError as exc:
            raise RefusalError("não foi possível consultar boot-pool") from exc
        pools = []
        for line in pool_text.splitlines():
            fields = line.split()
            if len(fields) >= 2:
                pools.append((fields[0], fields[1]))
        dmi_uuid = self._read_text("/sys/class/dmi/id/product_uuid").lower()
        disk_matches = self._disk_serial_matches(manifest["bootdisk_serial"])
        mac_matches = self._mac_matches(manifest["mac"])
        source_id = self._source_marker()
        only_bootpool_online = pools == [("boot-pool", "ONLINE")]
        raw_version = self.system_version()
        normalized_version = normalize_truenas_version(raw_version)
        if normalized_version is None:
            raise RefusalError("versão TrueNAS diferente de 25.10.8")
        return {
            "version": normalized_version,
            "version_raw": raw_version,
            "machine_id_valid": machine_valid,
            "firstboot_consumed": not firstboot_pending,
            "only_bootpool_online": only_bootpool_online,
            "dmi_uuid_matches": dmi_uuid == manifest["product_uuid"],
            "disk_serial_matches": len(disk_matches) == 1,
            "mac_matches": len(mac_matches) == 1,
            "base_source_id": source_id,
            "interface": mac_matches[0] if len(mac_matches) == 1 else None,
        }

    def pending_precheck(self) -> None:
        waiting = self.call("interface.checkin_waiting")
        if waiting is not None:
            raise RefusalError("já existe interface.checkin_waiting")
        pending = self.call("interface.has_pending_changes")
        if not isinstance(pending, bool):
            raise RefusalError("interface.has_pending_changes não retornou booleano")
        if pending:
            raise RefusalError("já existem mudanças de interface pendentes")

    def resolve_interface(self, manifest: Mapping[str, Any]) -> str:
        matches = self._mac_matches(manifest["mac"])
        if len(matches) != 1:
            raise RefusalError("MAC não resolve exatamente uma interface")
        return matches[0]

    def read_network_state(self, interface_name: str) -> Dict[str, Any]:
        interfaces = self.call("interface.query", [], {"extra": {"retrieve_names_only": False}})
        if not isinstance(interfaces, list):
            raise BootstrapError("interface.query não retornou lista")
        selected = [item for item in interfaces if isinstance(item, dict) and item.get("name") == interface_name]
        if len(selected) != 1:
            raise RefusalError("interface API não resolve exatamente uma interface")
        global_config = self.call("network.configuration.config")
        if not isinstance(global_config, dict):
            raise BootstrapError("network.configuration.config não retornou objeto")
        return {"interface": selected[0], "global": global_config}

    def _runtime_ipv4(self, interface_name: str) -> Tuple[bool, bool]:
        try:
            addresses = json.loads(self.run(["ip", "-j", "address", "show", "dev", interface_name], timeout=30))
            routes = json.loads(self.run(["ip", "-j", "route", "show", "default"], timeout=30))
        except (BootstrapError, json.JSONDecodeError, TypeError, ValueError) as exc:
            raise BootstrapError("ip não retornou JSON de runtime válido") from exc
        return addresses, routes

    def _tcp_connectivity(self, host: str, port: int, timeout: float = 3.0) -> bool:
        try:
            with socket.create_connection((host, port), timeout=timeout):
                return True
        except (OSError, ValueError):
            return False

    def _network_runtime_checks(self, interface_name: str, manifest: Mapping[str, Any]) -> Dict[str, bool]:
        addresses, routes = self._runtime_ipv4(interface_name)
        expected_ip, expected_prefix_text = manifest["ipv4"].split("/")
        expected_prefix = int(expected_prefix_text)
        ipv4: List[Tuple[str, int]] = []
        if isinstance(addresses, list):
            for link in addresses:
                if not isinstance(link, dict):
                    continue
                for info in link.get("addr_info", []) or []:
                    if isinstance(info, dict) and info.get("family") == "inet":
                        try:
                            ipv4.append((str(ipaddress.ip_address(info["local"])), int(info["prefixlen"])))
                        except (KeyError, TypeError, ValueError):
                            return {"ipv4": False, "default_route": False, "nameservers": False}
        address_ok = ipv4 == [(expected_ip, expected_prefix)]
        route_ok = False
        if isinstance(routes, list):
            defaults = []
            for route in routes:
                if isinstance(route, dict) and route.get("dst", "default") in ("default", "0.0.0.0/0"):
                    defaults.append(route)
            route_ok = len(defaults) == 1 and defaults[0].get("gateway") == manifest["gateway"] and defaults[0].get("dev") == interface_name
        nameservers: List[str] = []
        try:
            for line in Path("/etc/resolv.conf").read_text(encoding="utf-8").splitlines():
                fields = line.split()
                if len(fields) == 2 and fields[0] == "nameserver":
                    nameservers.append(str(ipaddress.ip_address(fields[1])))
        except (OSError, UnicodeError, ValueError):
            nameservers = []
        nameserver_ok = nameservers == manifest["dns"]
        return {"ipv4": address_ok, "default_route": route_ok, "nameservers": nameserver_ok}

    def verify_state(self, manifest: Mapping[str, Any], interface_name: str) -> Dict[str, Any]:
        state = self.read_network_state(interface_name)
        interface_status = interface_config_status(state["interface"], manifest)
        runtime = self._network_runtime_checks(interface_name, manifest)
        global_ok = _global_matches(state["global"], manifest)
        tcp_ok = self._tcp_connectivity(manifest["validation"]["tcp_host"], manifest["validation"]["tcp_port"])
        result: Dict[str, Any] = {
            "interface_config": bool(interface_status["exact"]),
            "global_config": global_ok,
            "ipv4": runtime["ipv4"],
            "default_route": runtime["default_route"],
            "nameservers": runtime["nameservers"],
            "tcp": tcp_ok,
        }
        result["ok"] = all(bool(value) for value in result.values())
        return result


class _ProcessLock:
    def __init__(self, path: str):
        self.path = path
        self.handle = None

    def __enter__(self) -> "_ProcessLock":
        try:
            parent = Path(self.path).parent
            if not parent.is_dir():
                raise RefusalError("diretório do lock não existe")
            fd = os.open(self.path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
                os.close(fd)
                raise RefusalError("lock deve ser arquivo regular do usuário atual")
            self.handle = os.fdopen(fd, "a+", encoding="ascii")
            os.fchmod(self.handle.fileno(), stat.S_IRUSR | stat.S_IWUSR)
            fcntl.flock(self.handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except RefusalError:
            raise
        except (OSError, ValueError) as exc:
            if self.handle is not None:
                self.handle.close()
                self.handle = None
            raise RefusalError("já existe outro bootstrap em execução") from exc
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self.handle is not None:
            with contextlib.suppress(OSError):
                fcntl.flock(self.handle.fileno(), fcntl.LOCK_UN)
            self.handle.close()


class BootstrapNetwork:
    """Orquestra preflight, no-op/aplicação transacional e verify read-only."""

    def __init__(
        self,
        manifest: Mapping[str, Any],
        runtime: Optional[Runtime] = None,
        ready_timeout: int = DEFAULT_READY_TIMEOUT,
        checkin_timeout: int = DEFAULT_CHECKIN_TIMEOUT,
        lock_path: str = DEFAULT_LOCK_PATH,
        enforce_root: bool = True,
    ):
        self.manifest = validate_manifest(manifest)
        if isinstance(ready_timeout, bool) or not isinstance(ready_timeout, int) or not 1 <= ready_timeout <= 3600:
            raise BootstrapError("ready-timeout deve estar entre 1 e 3600 segundos")
        if isinstance(checkin_timeout, bool) or not isinstance(checkin_timeout, int) or not 1 <= checkin_timeout <= 3600:
            raise BootstrapError("checkin-timeout deve estar entre 1 e 3600 segundos")
        self.runtime = runtime or Runtime()
        self.ready_timeout = ready_timeout
        self.checkin_timeout = checkin_timeout
        self.lock_path = lock_path
        self.enforce_root = enforce_root
        self.interface_name: Optional[str] = None
        self.identity: Dict[str, Any] = {}
        self._pending_possible = False
        self._global_update_attempted = False
        self._global_compensation_needed = False
        self._checked_in = False
        self._rollback_attempted = False
        self._rollback_confirmed = False
        self._rollback_errors: List[str] = []
        self._compensation_attempted = False
        self._compensation_confirmed = False
        self._compensation_errors: List[str] = []
        self._rollback_executed = False
        self._checkin_deadline: Optional[float] = None
        self._last_verification: Dict[str, Any] = {}
        self._old_handlers: Dict[int, Any] = {}

    def _now(self) -> float:
        clock = getattr(self.runtime, "_clock", None)
        return float(clock()) if callable(clock) else time.monotonic()

    def _checkin_budget_available(self) -> float:
        if self._checkin_deadline is None:
            return float("inf")
        remaining = self._checkin_deadline - self._now()
        if remaining <= 0:
            raise VerificationError("janela de checkin expirou antes da confirmação")
        return remaining

    def _checkin_call(self, method: str, *params: Any) -> Any:
        """Executa a chamada de confirmação sem permitir timeout de 45s."""
        remaining = self._checkin_budget_available()
        # Com menos de um segundo não há timeout inteiro seguro para o
        # subprocesso; falhar aqui é preferível a esperar além do timer,
        # inclusive quando um fake de testes não expõe call_with_timeout.
        if remaining <= 1:
            raise VerificationError("janela de checkin insuficiente para confirmação")
        if hasattr(self.runtime, "call_with_timeout"):
            timeout = max(1, min(45, int(remaining)))
            return self.runtime.call_with_timeout(method, *params, timeout=timeout)
        return self.runtime.call(method, *params)

    def _install_signal_handlers(self) -> None:
        def interrupt(signum: int, frame: Any) -> None:
            raise BootstrapError(f"interrupção recebida ({signum})")

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                self._old_handlers[sig] = signal.getsignal(sig)
                signal.signal(sig, interrupt)
            except (OSError, ValueError):
                pass

    def _restore_signal_handlers(self) -> None:
        for sig, handler in self._old_handlers.items():
            with contextlib.suppress(OSError, ValueError):
                signal.signal(sig, handler)
        self._old_handlers.clear()

    def _validate_identity(self) -> None:
        expected = {
            "version": EXPECTED_VERSION,
            "machine_id_valid": True,
            "firstboot_consumed": True,
            "only_bootpool_online": True,
            "dmi_uuid_matches": True,
            "disk_serial_matches": True,
            "mac_matches": True,
        }
        normalized_version = normalize_truenas_version(self.identity.get("version"))
        if normalized_version is None:
            raise RefusalError("versão TrueNAS diferente de 25.10.8")
        self.identity["version"] = normalized_version
        for key, wanted in expected.items():
            if key != "version" and self.identity.get(key) is not wanted:
                raise RefusalError(f"evidência de identidade inválida: {key}")
        source_id = self.identity.get("base_source_id")
        if source_id not in (None, "", False):
            raise RefusalError("base/sourceid presente; clone não está elegível")
        for source_key in ("source_id", "base_id", "template_vmid", "source_vmid"):
            if self.identity.get(source_key) not in (None, "", False):
                raise RefusalError("base/sourceid presente; clone não está elegível")
        if not self.identity.get("interface"):
            raise RefusalError("interface correspondente ao MAC não foi resolvida")

    def _preflight(self) -> Dict[str, Any]:
        if self.enforce_root:
            self.runtime.ensure_root()
            self.runtime.ensure_commands()
        self.runtime.pending_precheck()
        version = normalize_truenas_version(self.runtime.system_version())
        if version is None:
            raise RefusalError("versão TrueNAS diferente de 25.10.8")
        self.runtime.wait_ready(self.ready_timeout)
        self.identity = dict(self.runtime.collect_identity(self.manifest))
        self._validate_identity()
        self.interface_name = self.runtime.resolve_interface(self.manifest)
        state = self.runtime.read_network_state(self.interface_name)
        if not isinstance(state, dict) or not isinstance(state.get("interface"), dict) or not isinstance(state.get("global"), dict):
            raise BootstrapError("estado de rede local inválido")
        interface_status = interface_config_status(state["interface"], self.manifest)
        return {"state": state, "interface_status": interface_status}

    def _verification_with_identity(self) -> Dict[str, Any]:
        if not self.interface_name:
            raise BootstrapError("interface não resolvida")
        verification = dict(self.runtime.verify_state(self.manifest, self.interface_name))
        verification["identity"] = all(
            self.identity.get(key) is True
            for key in ("machine_id_valid", "firstboot_consumed", "only_bootpool_online", "dmi_uuid_matches", "disk_serial_matches", "mac_matches")
        ) and self.identity.get("version") == EXPECTED_VERSION and self.identity.get("base_source_id") in (None, "", False)
        verification["ok"] = bool(verification.get("ok")) and bool(verification["identity"])
        self._last_verification = dict(verification)
        return verification

    def _rollback(self, global_snapshot: Optional[Mapping[str, Any]]) -> None:
        if self._checked_in:
            return
        # O rollback nativo restaura interfaces e gateway IPv4. DNS, hostname
        # e domínio não pertencem a esse snapshot; exigem compensação global.
        # Uma chamada confirmada não é prova universal de conectividade antiga.
        if self._pending_possible:
            self._rollback_attempted = True
            try:
                self.runtime.call("interface.rollback")
            except BaseException:
                self._rollback_errors.append("interface.rollback failed")
            else:
                self._rollback_confirmed = True
        if self._global_compensation_needed and global_snapshot is not None:
            self._compensation_attempted = True
            try:
                self.runtime.call("network.configuration.update", _global_restore_payload(global_snapshot))
            except BaseException:
                self._compensation_errors.append("network.configuration.update compensation failed")
            else:
                self._compensation_confirmed = True
        # This legacy field means a confirmed interface rollback, not merely an
        # attempted call (and never a suppressed exception).
        self._rollback_executed = self._rollback_confirmed

    def _outcome(self, changed: bool) -> Dict[str, Any]:
        return {
            "identity": dict(self.identity),
            "verification": dict(self._last_verification),
            "changed": bool(changed),
            "rollback_attempted": self._rollback_attempted,
            "rollback_confirmed": self._rollback_confirmed,
            "rollback_errors": list(self._rollback_errors),
            "compensation_attempted": self._compensation_attempted,
            "compensation_confirmed": self._compensation_confirmed,
            "compensation_errors": list(self._compensation_errors),
            "rollback_executed": self._rollback_executed,
        }

    def _carry_outcome(self, error: BaseException, changed: bool) -> None:
        try:
            setattr(error, "outcome", self._outcome(changed))
        except (AttributeError, TypeError):
            pass

    def apply(self) -> Dict[str, Any]:
        global_snapshot: Optional[Mapping[str, Any]] = None
        changed = False
        try:
            with _ProcessLock(self.lock_path):
                self._install_signal_handlers()
                try:
                    preflight = self._preflight()
                    state = preflight["state"]
                    interface_status = preflight["interface_status"]
                    global_snapshot = dict(state["global"])
                    verification_before = self._verification_with_identity()
                    if verification_before.get("ok"):
                        outcome = self._outcome(False)
                        outcome.update({
                            "result": "no_op",
                            "status": "ok",
                            "verification": verification_before,
                        })
                        return outcome

                    global_exact = _global_matches(state["global"], self.manifest)
                    needs_interface = not bool(interface_status["exact"])
                    # API exata + runtime ruim não autoriza reparo inesperado;
                    # DHCP sem aliases IPv4, por outro lado, ainda é uma API
                    # não exata e precisa da transição para static.
                    if global_exact and interface_status["exact"] and not any(
                        bool(verification_before.get(key))
                        for key in ("ipv4", "default_route", "nameservers")
                    ):
                        needs_interface = False
                    if needs_interface:
                        self._pending_possible = True
                        # save_network_config persiste gateway/DNS antes do
                        # commit. Só gateway participa do rollback nativo;
                        # a compensação global cobre DNS/hostname/domínio.
                        # Armá-la antes de qualquer chamada de escrita.
                        self._global_compensation_needed = True
                        update = {
                            "ipv4_dhcp": False,
                            "ipv6_auto": bool(state["interface"].get("ipv6_auto", True)),
                            "aliases": _network_aliases_for_update(interface_status, self.manifest),
                        }
                        changed = True
                        self.runtime.call("interface.update", self.interface_name, update)
                        self.runtime.call(
                            "interface.save_network_config",
                            {
                                "ipv4gateway": self.manifest["gateway"],
                                "nameserver1": self.manifest["dns"][0],
                                "nameserver2": self.manifest["dns"][1] if len(self.manifest["dns"]) > 1 else "",
                                "nameserver3": self.manifest["dns"][2] if len(self.manifest["dns"]) > 2 else "",
                            },
                        )
                        self.runtime.call(
                            "interface.commit",
                            {"rollback": True, "checkin_timeout": self.checkin_timeout},
                        )
                        # O timer do middleware começa durante commit; qualquer
                        # validação posterior precisa terminar antes do mesmo
                        # orçamento, sem confiar apenas no valor retornado por
                        # checkin_waiting.
                        self._checkin_deadline = self._now() + self.checkin_timeout

                    if not global_exact:
                        self._checkin_budget_available()
                        self._global_update_attempted = True
                        self._global_compensation_needed = True
                        changed = True
                        if self._checkin_deadline is None:
                            self.runtime.call("network.configuration.update", _global_payload(self.manifest))
                        else:
                            self._checkin_call("network.configuration.update", _global_payload(self.manifest))

                    self._checkin_budget_available()
                    verification = self._verification_with_identity()
                    self._checkin_budget_available()
                    if not verification.get("ok"):
                        raise VerificationError("configuração aplicada não passou nos validadores")
                    if needs_interface:
                        self._checkin_budget_available()
                        waiting = self._checkin_call("interface.checkin_waiting")
                        if isinstance(waiting, bool) or not isinstance(waiting, int) or waiting <= 0:
                            raise VerificationError("janela de checkin não está ativa")
                        self._checkin_budget_available()
                        self._checkin_call("interface.checkin")
                        self._checked_in = True
                        # O check-in encerra a janela de rollback. Releia toda a
                        # configuração depois da confirmação para não declarar
                        # sucesso se o middleware tiver revertido o estado.
                        self._checkin_deadline = None
                        verification = self._verification_with_identity()
                        if not verification.get("ok"):
                            raise VerificationError("configuração revertida após confirmação")
                    outcome = self._outcome(changed)
                    outcome.update({
                        "result": "success_apply",
                        "status": "ok",
                        "verification": verification,
                    })
                    return outcome
                except BaseException as error:
                    self._rollback(global_snapshot)
                    self._carry_outcome(error, changed)
                    raise
                finally:
                    self._restore_signal_handlers()
        except BaseException:
            raise

    def verify(self) -> Dict[str, Any]:
        with _ProcessLock(self.lock_path):
            self._install_signal_handlers()
            try:
                preflight = self._preflight()
                verification = self._verification_with_identity()
                if not verification.get("ok"):
                    raise VerificationError("configuração ou conectividade não é válida")
                outcome = self._outcome(False)
                outcome.update({
                    "result": "verify_ok",
                    "status": "ok",
                    "verification": verification,
                })
                return outcome
            except BaseException as error:
                self._carry_outcome(error, False)
                raise
            finally:
                self._restore_signal_handlers()


def apply_manifest(
    manifest: Mapping[str, Any],
    runtime: Optional[Runtime] = None,
    ready_timeout: int = DEFAULT_READY_TIMEOUT,
    checkin_timeout: int = DEFAULT_CHECKIN_TIMEOUT,
    lock_path: str = DEFAULT_LOCK_PATH,
    enforce_root: bool = True,
) -> Dict[str, Any]:
    """Contrato compartilhado para aplicação em testes/CLI."""
    return BootstrapNetwork(
        manifest,
        runtime=runtime,
        ready_timeout=ready_timeout,
        checkin_timeout=checkin_timeout,
        lock_path=lock_path,
        enforce_root=enforce_root,
    ).apply()


def verify_manifest(
    manifest: Mapping[str, Any],
    runtime: Optional[Runtime] = None,
    ready_timeout: int = DEFAULT_READY_TIMEOUT,
    lock_path: str = DEFAULT_LOCK_PATH,
    enforce_root: bool = True,
) -> Dict[str, Any]:
    """Contrato compartilhado read-only; sucesso exige identidade, rede e TCP."""
    return BootstrapNetwork(
        manifest,
        runtime=runtime,
        ready_timeout=ready_timeout,
        lock_path=lock_path,
        enforce_root=enforce_root,
    ).verify()


def _audit_record(mode: str, result: str, status: str, digest: Optional[str], outcome: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    outcome = outcome or {}
    return {
        "mode": mode,
        "result": result,
        "status": status,
        "manifestsha": digest,
        "identity": outcome.get("identity", {}),
        "verification": outcome.get("verification", {}),
        "changed": bool(outcome.get("changed", False)),
        "rollback_attempted": bool(outcome.get("rollback_attempted", False)),
        "rollback_confirmed": bool(outcome.get("rollback_confirmed", False)),
        "rollback_errors": list(outcome.get("rollback_errors", [])),
        "compensation_attempted": bool(outcome.get("compensation_attempted", False)),
        "compensation_confirmed": bool(outcome.get("compensation_confirmed", False)),
        "compensation_errors": list(outcome.get("compensation_errors", [])),
        "rollback_executed": bool(outcome.get("rollback_executed", False)),
    }


def _validate_audit_path(path: str) -> Tuple[Path, Path]:
    target = Path(path)
    if not target.is_absolute() or target == Path("/run"):
        raise BootstrapError("--audit deve ser um arquivo absoluto")
    # O destino operacional suportado é /run; resolver o pai impede que uma
    # subpasta symlink faça o arquivo temporário escapar do diretório seguro.
    parent = target.parent
    try:
        parent.resolve(strict=True).relative_to(Path("/run"))
    except (OSError, ValueError) as exc:
        raise BootstrapError("--audit deve ficar sob /run") from exc
    if not parent.is_dir():
        raise BootstrapError("diretório de --audit não existe")
    if target.exists() and target.is_symlink():
        raise BootstrapError("--audit não pode ser symlink")
    return target, parent


def _write_audit(path: str, record: Mapping[str, Any]) -> None:
    target, parent = _validate_audit_path(path)
    fd, temporary = tempfile.mkstemp(prefix=f".{target.name}.", dir=str(parent), text=True)
    try:
        os.fchmod(fd, stat.S_IRUSR | stat.S_IWUSR)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(record, handle, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
        os.chmod(target, stat.S_IRUSR | stat.S_IWUSR)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise


def _print_audit(record: Mapping[str, Any]) -> None:
    print(AUDIT_BEGIN)
    print(json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False))
    print(AUDIT_END)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Bootstrap local e transacional de rede TrueNAS CE 25.10.8; não usa Cloud-Init nem user-data."
    )
    parser.add_argument("--input", required=True, help="manifesto JSON local obrigatório")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--validate-input", action="store_true", help="validar somente o manifesto, sem root/comandos")
    modes.add_argument("--apply", action="store_true", help="aplicar rede, hostname e domínio com rollback")
    modes.add_argument("--verify", action="store_true", help="verificar somente configuração, runtime, identidade e TCP")
    parser.add_argument("--audit", help="arquivo JSON atômico sob /run")
    parser.add_argument("--ready-timeout", type=int, default=DEFAULT_READY_TIMEOUT, help="prazo de system.ready em segundos")
    parser.add_argument("--checkin-timeout", type=int, default=DEFAULT_CHECKIN_TIMEOUT, help="janela de rollback/checkin em segundos")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parser().parse_args(argv)
    mode = "validate_input" if args.validate_input else "apply" if args.apply else "verify" if args.verify else "dry_run"
    digest: Optional[str] = None
    outcome: Dict[str, Any] = {}
    result = "failure"
    status = "failed"
    error: Optional[str] = None
    try:
        if not 1 <= args.ready_timeout <= 3600:
            raise BootstrapError("ready-timeout deve estar entre 1 e 3600 segundos")
        if not 1 <= args.checkin_timeout <= 3600:
            raise BootstrapError("checkin-timeout deve estar entre 1 e 3600 segundos")
        if args.audit:
            _validate_audit_path(args.audit)
        manifest = load_manifest(args.input)
        digest = manifest_digest(manifest)
        if mode == "validate_input":
            outcome = {"result": "validated", "status": "ok", "changed": False, "rollback_executed": False}
            result, status = "validated", "ok"
        elif mode == "dry_run":
            outcome = {
                "result": "dry_run",
                "status": "planned",
                "identity": {},
                "verification": {"planned": True, "requires_apply": True},
                "changed": False,
                "rollback_executed": False,
            }
            result, status = "dry_run", "planned"
        elif mode == "apply":
            outcome = apply_manifest(
                manifest,
                ready_timeout=args.ready_timeout,
                checkin_timeout=args.checkin_timeout,
                enforce_root=True,
            )
            result, status = outcome["result"], outcome["status"]
        else:
            outcome = verify_manifest(manifest, ready_timeout=args.ready_timeout, enforce_root=True)
            result, status = outcome["result"], outcome["status"]
    except RefusalError as exc:
        outcome = dict(getattr(exc, "outcome", {}) or {})
        result, status, error = "refused", "refused", str(exc)
    except (ManifestError, VerificationError, BootstrapError) as exc:
        outcome = dict(getattr(exc, "outcome", {}) or {})
        result, status, error = "failure", "failed", str(exc)
    except (KeyboardInterrupt, SystemExit) as exc:
        outcome = dict(getattr(exc, "outcome", {}) or {})
        result, status, error = "failure", "interrupted", "operação interrompida"
    record = _audit_record(mode, result, status, digest, outcome)
    record["error"] = error
    audit_error: Optional[str] = None
    try:
        if args.audit:
            _write_audit(args.audit, record)
    except (BootstrapError, OSError) as exc:
        audit_error = str(exc)
        error = error or audit_error
        result, status = "failure", "failed"
        record = _audit_record(mode, result, status, digest, outcome)
        record["error"] = error
    _print_audit(record)
    if error:
        print(f"FALHA: {error}", file=sys.stderr)
    return 0 if result in {"validated", "dry_run", "success_apply", "no_op", "verify_ok"} else 1


__all__ = [
    "BootstrapError",
    "BootstrapNetwork",
    "EXPECTED_VERSION",
    "ManifestError",
    "RefusalError",
    "Runtime",
    "apply_manifest",
    "interface_config_status",
    "load_manifest",
    "manifest_digest",
    "manifest_sha256",
    "main",
    "normalize_truenas_version",
    "parse_midclt_value",
    "validate_manifest",
    "verify_manifest",
]


if __name__ == "__main__":
    raise SystemExit(main())
