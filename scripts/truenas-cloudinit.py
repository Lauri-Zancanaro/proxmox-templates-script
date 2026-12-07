#!/usr/bin/env python3
"""Leitura segura de uma unidade Cloud-Init NoCloud gerada pelo Proxmox.

Este módulo deliberadamente não executa YAML, cloud-init, comandos do guest ou
qualquer conteúdo da mídia. Ele apenas valida os três textos NoCloud em memória
e devolve o pedido de rede que o host pode validar antes de aplicá-lo.

Contrato público:

``parse_seed(meta_text, user_text, network_text, *, source_vmid, vmid,
expected_mac, expected_name, validation_host=None, validation_port=53)``
    Lê metadados, user-data e network-config. O resultado contém exatamente um
    pedido com os oito campos ``source_vmid``, ``vmid``, ``hostname``, ``domain``,
    ``ipv4``, ``gateway``, ``dns`` e ``validation``, além de ``username``,
    ``password_kind`` e ``password``. Quando ``validation_host`` não é
    informado, o primeiro DNS e TCP/53 são usados.

``read_seed_iso(path, **parse_kwargs)``
    Confere uma ISO local de no máximo 16 MiB, exige volume ``CIDATA``
    (case-insensitive), lista e extrai somente ``meta-data``, ``user-data`` e
    ``network-config`` por xorriso em temporários privados removidos após a leitura. O
    retorno também inclui ``media_sha256``.

A senha pode aparecer no retorno porque o chamador a usa em memória. Este
módulo nunca a inclui em exceções, logs, argumentos de xorriso ou saída da CLI.
O ``expected_name`` é propositalmente um hostname curto de um único label; um
FQDN nesse argumento é recusado para evitar ambiguidade.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import ipaddress
import os
import re
import stat
import subprocess
import sys
import tempfile
import unicodedata
import warnings
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

try:  # PyYAML is an explicit runtime dependency, not installed by this module.
    import yaml  # type: ignore
except Exception:  # pragma: no cover - exercised in dependency-negative tests
    yaml = None  # type: ignore

try:  # Python 3.11/3.12; deprecated in 3.13, so keep a ctypes fallback below.
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        import crypt as _python_crypt  # type: ignore
except Exception:  # pragma: no cover - platform dependent
    _python_crypt = None  # type: ignore


ADMIN_USERNAME = "truenas_admin"
MAX_ISO_BYTES = 16 * 1024 * 1024
MAX_SEED_FILE_BYTES = 1024 * 1024
MAX_SEED_TOTAL_BYTES = 3 * MAX_SEED_FILE_BYTES
MAX_YAML_BYTES = 1024 * 1024
MAX_YAML_DEPTH = 32
MAX_YAML_NODES = 4096
MAX_YAML_SCALAR_BYTES = 256 * 1024
MAX_PASSWORD_BYTES = 4096
MAX_HOSTNAME_BYTES = 63
MAX_DOMAIN_BYTES = 253
MAX_VALIDATION_HOST_BYTES = 253
SEED_FILES = ("meta-data", "user-data", "network-config")


class CloudInitError(Exception):
    """Erro público sem dados derivados da mídia ou da senha."""


class _YamlPolicyError(Exception):
    """Internal-only parser policy failure; never exposed to callers."""


# ---------------------------------------------------------------------------
# Strict, bounded YAML
# ---------------------------------------------------------------------------


if yaml is not None:

    class _StrictSafeLoader(yaml.SafeLoader):  # type: ignore[misc,valid-type]
        """SafeLoader with duplicate, alias, explicit-tag and size guards."""

        def __init__(self, stream: Any) -> None:
            super().__init__(stream)
            self._cloudinit_depth = 0
            self._cloudinit_nodes = 0

        def compose_node(self, parent: Any, index: Any) -> Any:
            self._cloudinit_depth += 1
            self._cloudinit_nodes += 1
            if self._cloudinit_depth > MAX_YAML_DEPTH or self._cloudinit_nodes > MAX_YAML_NODES:
                raise _YamlPolicyError("YAML limits")
            try:
                if self.check_event(yaml.events.AliasEvent):  # type: ignore[attr-defined]
                    raise _YamlPolicyError("YAML alias")
                event = self.peek_event()
                if event is not None and getattr(event, "tag", None) is not None:
                    raise _YamlPolicyError("YAML tag")
                return super().compose_node(parent, index)
            finally:
                self._cloudinit_depth -= 1

        def construct_scalar(self, node: Any) -> Any:
            value = super().construct_scalar(node)
            if isinstance(value, str) and len(value.encode("utf-8")) > MAX_YAML_SCALAR_BYTES:
                raise _YamlPolicyError("YAML scalar limit")
            return value

        def construct_mapping(self, node: Any, deep: bool = False) -> Dict[Any, Any]:
            if not isinstance(node, yaml.MappingNode):  # type: ignore[attr-defined]
                raise _YamlPolicyError("YAML mapping")
            mapping: Dict[Any, Any] = {}
            if len(node.value) > MAX_YAML_NODES:
                raise _YamlPolicyError("YAML mapping limit")
            for key_node, value_node in node.value:
                key = self.construct_object(key_node, deep=deep)
                try:
                    duplicate = key in mapping
                except Exception:
                    raise _YamlPolicyError("YAML key") from None
                if duplicate:
                    raise _YamlPolicyError("YAML duplicate key")
                try:
                    mapping[key] = self.construct_object(value_node, deep=deep)
                except TypeError:
                    raise _YamlPolicyError("YAML value") from None
            return mapping

else:
    _StrictSafeLoader = None  # type: ignore[assignment,misc]


def _yaml_error() -> CloudInitError:
    """Return one generic YAML/dependency error, never including source text."""
    if yaml is None:
        return CloudInitError("PyYAML dependency unavailable")
    return CloudInitError("Cloud-Init YAML inválido")


def _load_yaml(text: Any) -> Any:
    if yaml is None:
        raise _yaml_error()
    if not isinstance(text, str):
        raise CloudInitError("Cloud-Init YAML inválido")
    try:
        raw_size = len(text.encode("utf-8"))
    except UnicodeEncodeError:
        raise CloudInitError("Cloud-Init YAML inválido") from None
    if raw_size > MAX_YAML_BYTES:
        raise CloudInitError("Cloud-Init YAML excede o limite")
    yaml_failed = False
    value: Any = None
    try:
        value = yaml.load(text, Loader=_StrictSafeLoader)
    except Exception:
        # Leave the except block before constructing/raising the public error:
        # otherwise Python keeps the PyYAML exception as __context__, where a
        # scanner diagnostic could expose part of a sensitive user-data line.
        yaml_failed = True
    if yaml_failed:
        raise _yaml_error()
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise CloudInitError("Cloud-Init YAML deve ser um objeto")
    try:
        _validate_yaml_value(value)
    except Exception:
        raise CloudInitError("Cloud-Init YAML contém tipo não suportado") from None
    return value


def _validate_yaml_value(value: Any, depth: int = 0) -> None:
    if depth > MAX_YAML_DEPTH:
        raise ValueError
    if isinstance(value, str):
        if len(value.encode("utf-8")) > MAX_YAML_SCALAR_BYTES:
            raise ValueError
        return
    if value is None or isinstance(value, (bool, int)):
        return
    if isinstance(value, list):
        if len(value) > MAX_YAML_NODES:
            raise ValueError
        for item in value:
            _validate_yaml_value(item, depth + 1)
        return
    if isinstance(value, dict):
        if len(value) > MAX_YAML_NODES:
            raise ValueError
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError
            _validate_yaml_value(key, depth + 1)
            _validate_yaml_value(item, depth + 1)
        return
    # This excludes timestamps, floats, sets and all non-safe application types.
    raise ValueError


def _mapping(value: Any, message: str = "Cloud-Init objeto inválido") -> Dict[str, Any]:
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        raise CloudInitError(message)
    return value


def _keys(value: Mapping[str, Any], allowed: Iterable[str], message: str = "Cloud-Init contém opção não suportada") -> None:
    if not set(value).issubset(set(allowed)):
        raise CloudInitError(message)


# ---------------------------------------------------------------------------
# Scalar and identity validation
# ---------------------------------------------------------------------------


_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$", re.IGNORECASE)
_MAC_RE = re.compile(r"^[0-9a-f]{2}(?::[0-9a-f]{2}){5}$", re.IGNORECASE)


def _safe_text(value: Any, *, max_bytes: int, message: str, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or (not allow_empty and not value):
        raise CloudInitError(message)
    try:
        if len(value.encode("utf-8")) > max_bytes:
            raise CloudInitError(message)
    except UnicodeEncodeError:
        raise CloudInitError(message) from None
    if any(unicodedata.category(char).startswith("C") for char in value):
        raise CloudInitError(message)
    return value


def _vmid(value: Any, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 100 <= value <= 999_999_999:
        raise CloudInitError(f"{field} inválido")
    return value


def _mac(value: Any) -> str:
    if not isinstance(value, str):
        raise CloudInitError("MAC inválido")
    normalized = value.strip().lower()
    if not _MAC_RE.fullmatch(normalized):
        raise CloudInitError("MAC inválido")
    return normalized


def _hostname(value: Any, field: str = "hostname") -> str:
    value = _safe_text(value, max_bytes=MAX_HOSTNAME_BYTES, message=f"{field} inválido")
    if "." in value or not _LABEL_RE.fullmatch(value):
        raise CloudInitError(f"{field} deve ser hostname curto")
    return value.lower()


def _domain(value: Any) -> str:
    value = _safe_text(value, max_bytes=MAX_DOMAIN_BYTES, message="domain inválido")
    if value.endswith("."):
        value = value[:-1]
    if not value or len(value.encode("utf-8")) > MAX_DOMAIN_BYTES:
        raise CloudInitError("domain inválido")
    labels = value.split(".")
    if any(not _LABEL_RE.fullmatch(label) for label in labels):
        raise CloudInitError("domain inválido")
    return value.lower()


def _fqdn(value: Any) -> str:
    value = _safe_text(value, max_bytes=MAX_DOMAIN_BYTES, message="fqdn inválido")
    if value.endswith("."):
        value = value[:-1]
    labels = value.split(".")
    if len(labels) < 2 or any(not _LABEL_RE.fullmatch(label) for label in labels):
        raise CloudInitError("fqdn inválido")
    return ".".join(label.lower() for label in labels)


def _ipv4_interface(value: Any) -> ipaddress.IPv4Interface:
    if not isinstance(value, str):
        raise CloudInitError("IPv4 estático inválido")
    try:
        parsed = ipaddress.ip_interface(value)
    except ValueError:
        raise CloudInitError("IPv4 estático inválido") from None
    if not isinstance(parsed, ipaddress.IPv4Interface):
        raise CloudInitError("IPv6 não suportado")
    return parsed


def _ipv4_address(value: Any, message: str = "IPv4 inválido") -> ipaddress.IPv4Address:
    if not isinstance(value, str):
        raise CloudInitError(message)
    try:
        parsed = ipaddress.ip_address(value)
    except ValueError:
        raise CloudInitError(message) from None
    if not isinstance(parsed, ipaddress.IPv4Address):
        raise CloudInitError("IPv6 não suportado")
    return parsed


def _dns_list(value: Any) -> List[str]:
    if not isinstance(value, list) or not value:
        raise CloudInitError("DNS deve ser uma lista IPv4 não vazia")
    result: List[str] = []
    for item in value:
        result.append(str(_ipv4_address(item, "DNS inválido")))
    if len(set(result)) != len(result):
        raise CloudInitError("DNS duplicado")
    return result


def _validation_host(value: Any) -> str:
    if not isinstance(value, str):
        raise CloudInitError("validation_host inválido")
    value = _safe_text(value, max_bytes=MAX_VALIDATION_HOST_BYTES, message="validation_host inválido")
    try:
        parsed = ipaddress.ip_address(value)
    except ValueError:
        parsed = None
    if parsed is not None:
        if not isinstance(parsed, ipaddress.IPv4Address):
            raise CloudInitError("validation_host IPv6 não suportado")
        return str(parsed)
    if value.endswith("."):
        value = value[:-1]
    labels = value.split(".")
    if not value or any(not _LABEL_RE.fullmatch(label) for label in labels):
        raise CloudInitError("validation_host inválido")
    return value.lower()


def _validation_port(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 65535:
        raise CloudInitError("validation_port inválido")
    return value


# ---------------------------------------------------------------------------
# Password hashes
# ---------------------------------------------------------------------------


def _hash_algorithm(stored_hash: str) -> Optional[str]:
    if not isinstance(stored_hash, str) or not stored_hash.startswith("$"):
        return None
    match = re.match(r"^\$([^$]+)\$", stored_hash)
    return match.group(1) if match else None


def _validate_password_hash(stored_hash: str) -> str:
    """Validate only modular crypt formats supported by the available crypt."""
    if not isinstance(stored_hash, str):
        raise CloudInitError("hash de senha inválido")
    try:
        if len(stored_hash.encode("utf-8")) > 512 or any(ord(c) < 32 or ord(c) == 127 for c in stored_hash):
            raise CloudInitError("hash de senha inválido")
    except UnicodeEncodeError:
        raise CloudInitError("hash de senha inválido") from None
    algorithm = _hash_algorithm(stored_hash)
    if algorithm not in {"1", "5", "6", "2a", "2b", "2y"}:
        raise CloudInitError("algoritmo de hash não suportado")
    if algorithm in {"1", "5", "6"}:
        pattern = rf"^\$(?:{re.escape(algorithm)})\$(?:(?:rounds=[0-9]{{1,9}})\$)?([./0-9A-Za-z]{{1,32}})\$([./0-9A-Za-z]{{1,128}})$"
        if not re.fullmatch(pattern, stored_hash):
            raise CloudInitError("hash de senha inválido")
        rounds_match = re.search(r"\$rounds=([0-9]+)\$", stored_hash)
        if rounds_match and not 1000 <= int(rounds_match.group(1)) <= 999_999_999:
            raise CloudInitError("hash de senha inválido")
    else:
        if not re.fullmatch(rf"\$2[aby]\$[0-9]{{2}}\$[./0-9A-Za-z]{{53}}", stored_hash):
            raise CloudInitError("hash de senha inválido")
    return stored_hash


def _crypt_with_python(password: str, stored_hash: str) -> Optional[str]:
    if _python_crypt is None:
        return None
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            return _python_crypt.crypt(password, stored_hash)
    except Exception:
        return None


def _crypt_with_ctypes(password: str, stored_hash: str) -> Optional[str]:
    """Fallback for Python builds without the deprecated ``crypt`` module."""
    try:
        import ctypes
        import ctypes.util

        library_name = ctypes.util.find_library("crypt")
        if not library_name:
            return None
        library = ctypes.CDLL(library_name)
        function = getattr(library, "crypt", None)
        if function is None:
            return None
        function.argtypes = [ctypes.c_char_p, ctypes.c_char_p]
        function.restype = ctypes.c_char_p
        result = function(password.encode("utf-8"), stored_hash.encode("ascii"))
        return result.decode("ascii") if result is not None else None
    except Exception:
        return None


def verify_password(password: str, stored_hash: str) -> bool:
    """Verify a plaintext password against a supported modular crypt hash.

    Invalid or unsupported hashes return ``False``. In particular, an input
    hash is never accepted as its own password and no low-level error escapes.
    """
    if not isinstance(password, str) or not isinstance(stored_hash, str):
        return False
    if not password or not stored_hash or password == stored_hash:
        return False
    try:
        _validate_password_hash(stored_hash)
        if any(ord(char) < 32 or ord(char) == 127 for char in password):
            return False
        if "\x00" in password:
            return False
        calculated = _crypt_with_python(password, stored_hash)
        if calculated is None:
            calculated = _crypt_with_ctypes(password, stored_hash)
        return bool(calculated and hmac.compare_digest(calculated, stored_hash))
    except Exception:
        return False


def _password(value: Any) -> Tuple[str, Optional[str]]:
    if value is None:
        return "unset", None
    if not isinstance(value, str):
        raise CloudInitError("password inválida")
    if value in {"", "!", "*", "!!"}:
        return "unset", None
    value = _safe_text(value, max_bytes=MAX_PASSWORD_BYTES, message="password inválida")
    if value.startswith("$"):
        return "hash", _validate_password_hash(value)
    return "plaintext", value


# ---------------------------------------------------------------------------
# NoCloud document parsing
# ---------------------------------------------------------------------------


def _parse_meta(meta_text: str, expected_name: str) -> None:
    meta = _mapping(_load_yaml(meta_text), "meta-data inválido")
    _keys(meta, {"instance-id", "local-hostname", "dsmode", "cloud-name"}, "meta-data contém opção não suportada")
    if "instance-id" in meta:
        _safe_text(meta["instance-id"], max_bytes=256, message="instance-id inválido")
    if "local-hostname" in meta:
        local_hostname = _hostname(meta["local-hostname"], "local-hostname")
        if local_hostname != expected_name:
            raise CloudInitError("local-hostname divergente")
    if "dsmode" in meta:
        _safe_text(meta["dsmode"], max_bytes=64, message="dsmode inválido")
    if "cloud-name" in meta:
        _safe_text(meta["cloud-name"], max_bytes=64, message="cloud-name inválido")


def _parse_user(user_text: str, expected_name: str) -> Tuple[str, Optional[str], str]:
    user = _mapping(_load_yaml(user_text), "user-data inválido")
    _keys(
        user,
        {"user", "users", "password", "chpasswd", "hostname", "fqdn", "manage_etc_hosts", "package_upgrade"},
        "user-data contém opção não suportada",
    )
    if user.get("user") != ADMIN_USERNAME:
        raise CloudInitError("user-data não define truenas_admin")
    if "users" in user:
        users = user["users"]
        if not isinstance(users, list) or users != ["default"]:
            raise CloudInitError("users não suportado")
    if "hostname" not in user or "fqdn" not in user:
        raise CloudInitError("hostname/fqdn ausente")
    hostname = _hostname(user["hostname"])
    if hostname != expected_name:
        raise CloudInitError("hostname divergente")
    fqdn = _fqdn(user["fqdn"])
    fqdn_labels = fqdn.split(".")
    if fqdn_labels[0] != hostname:
        raise CloudInitError("fqdn divergente")
    domain = ".".join(fqdn_labels[1:])
    _domain(domain)
    if "chpasswd" not in user:
        raise CloudInitError("chpasswd ausente")
    chpasswd = _mapping(user["chpasswd"], "chpasswd inválido")
    if set(chpasswd) != {"expire"} or chpasswd["expire"] is not False:
        raise CloudInitError("chpasswd não suportado")
    for key in ("manage_etc_hosts", "package_upgrade"):
        if key in user and type(user[key]) is not bool:
            raise CloudInitError(f"{key} inválido")
    password_kind, password = _password(user.get("password"))
    return password_kind, password, domain


def _parse_network_v1(network: Mapping[str, Any], expected_mac: str) -> Tuple[str, str, List[str], List[str]]:
    _keys(network, {"version", "config"}, "network-config v1 contém opção não suportada")
    if network.get("version") != 1:
        raise CloudInitError("network-config v1 inválido")
    config = network.get("config")
    if not isinstance(config, list) or not config:
        raise CloudInitError("network-config deve conter uma interface física")
    physical = [item for item in config if isinstance(item, dict) and item.get("type") == "physical"]
    if len(physical) != 1:
        raise CloudInitError("network-config deve conter uma interface física")
    if any(not isinstance(item, dict) for item in config):
        raise CloudInitError("item de network-config inválido")
    interface = _mapping(physical[0], "interface inválida")
    _keys(interface, {"type", "name", "mac_address", "subnets"}, "interface contém opção não suportada")
    if interface.get("type") != "physical":
        raise CloudInitError("interface não é physical")
    _safe_text(interface.get("name"), max_bytes=128, message="nome de interface inválido")
    actual_mac = _mac(interface.get("mac_address"))
    if actual_mac != expected_mac:
        raise CloudInitError("MAC da mídia não confere")
    subnets = interface.get("subnets")
    if not isinstance(subnets, list) or len(subnets) != 1:
        raise CloudInitError("uma subnet estática IPv4 é obrigatória")
    subnet = _mapping(subnets[0], "subnet inválida")
    _keys(subnet, {"type", "address", "netmask", "gateway", "dns_nameservers"}, "subnet contém opção não suportada")
    if subnet.get("type") != "static":
        raise CloudInitError("DHCP ou subnet não suportada")
    address = subnet.get("address")
    if not isinstance(address, str):
        raise CloudInitError("IPv4 estático inválido")
    if "netmask" in subnet:
        netmask = _ipv4_address(subnet.get("netmask"), "netmask inválido")
        if "/" in address:
            raise CloudInitError("IPv4/netmask ambíguos")
        try:
            ipv4 = ipaddress.ip_interface(f"{address}/{netmask}")
        except ValueError:
            raise CloudInitError("IPv4 estático inválido") from None
        if not isinstance(ipv4, ipaddress.IPv4Interface):
            raise CloudInitError("IPv6 não suportado")
    else:
        ipv4 = _ipv4_interface(address)
    gateway = _ipv4_address(subnet.get("gateway"), "gateway inválido")
    if gateway not in ipv4.network:
        raise CloudInitError("gateway fora da subnet")
    dns: Optional[List[str]] = None
    if "dns_nameservers" in subnet:
        dns = _dns_list(subnet.get("dns_nameservers"))
    search_domains: List[str] = []
    for item in config:
        if item is physical[0]:
            continue
        kind = item.get("type")
        if kind != "nameserver" or any(other is not item and isinstance(other, dict) and other.get("type") == "nameserver" for other in config):
            if kind != "nameserver":
                raise CloudInitError("network-config contém item não suportado")
            # The explicit check above also rejects multiple nameserver blocks.
            raise CloudInitError("network-config contém nameserver duplicado")
        _keys(item, {"type", "address", "search"}, "nameserver contém opção não suportada")
        if "address" in item:
            nameserver_dns = _dns_list(item["address"])
            if dns is not None and dns != nameserver_dns:
                raise CloudInitError("DNS ambíguo")
            dns = nameserver_dns
        if "search" in item:
            search = item["search"]
            if not isinstance(search, list) or len(search) > 1:
                raise CloudInitError("mais de um domínio não suportado")
            search_domains = [_domain(value) for value in search]
    if dns is None:
        raise CloudInitError("DNS ausente")
    return str(ipv4), str(gateway), dns, search_domains


def _parse_network_v2(network: Mapping[str, Any], expected_mac: str) -> Tuple[str, str, List[str], List[str]]:
    _keys(network, {"version", "ethernets"}, "network-config v2 contém opção não suportada")
    if network.get("version") != 2:
        raise CloudInitError("network-config v2 inválido")
    ethernets = network.get("ethernets")
    if not isinstance(ethernets, dict) or len(ethernets) != 1:
        raise CloudInitError("network-config deve conter uma interface")
    name, raw_interface = next(iter(ethernets.items()))
    _safe_text(name, max_bytes=128, message="nome de interface inválido")
    interface = _mapping(raw_interface, "interface inválida")
    _keys(interface, {"match", "macaddress", "set-name", "dhcp4", "dhcp6", "addresses", "gateway4", "nameservers"}, "interface v2 contém opção não suportada")
    if "set-name" in interface:
        _safe_text(interface["set-name"], max_bytes=128, message="set-name inválido")
    actual_mac: Optional[str] = None
    if "match" in interface:
        match = _mapping(interface["match"], "match de interface inválido")
        _keys(match, {"macaddress"}, "match de interface não suportado")
        actual_mac = _mac(match.get("macaddress"))
    if "macaddress" in interface:
        direct_mac = _mac(interface.get("macaddress"))
        if actual_mac is not None and direct_mac != actual_mac:
            raise CloudInitError("MAC v2 ambíguo")
        actual_mac = direct_mac
    if actual_mac != expected_mac:
        raise CloudInitError("MAC da mídia não confere")
    if interface.get("dhcp4") is True or interface.get("dhcp6") is True:
        raise CloudInitError("DHCP não suportado")
    if "dhcp4" in interface and type(interface["dhcp4"]) is not bool:
        raise CloudInitError("dhcp4 inválido")
    if "dhcp6" in interface and type(interface["dhcp6"]) is not bool:
        raise CloudInitError("dhcp6 inválido")
    addresses = interface.get("addresses")
    if not isinstance(addresses, list) or len(addresses) != 1:
        raise CloudInitError("uma única address IPv4 é obrigatória")
    ipv4 = _ipv4_interface(addresses[0])
    gateway = _ipv4_address(interface.get("gateway4"), "gateway4 inválido")
    if gateway not in ipv4.network:
        raise CloudInitError("gateway fora da subnet")
    nameservers = _mapping(interface.get("nameservers"), "nameservers inválido")
    if set(nameservers) - {"addresses", "search"}:
        raise CloudInitError("nameservers não suportado")
    dns = _dns_list(nameservers["addresses"])
    search_domains: List[str] = []
    if "search" in nameservers:
        search = nameservers["search"]
        if not isinstance(search, list) or len(search) > 1:
            raise CloudInitError("mais de um domínio não suportado")
        search_domains = [_domain(value) for value in search]
    return str(ipv4), str(gateway), dns, search_domains


def _parse_network(network_text: str, expected_mac: str) -> Tuple[str, str, List[str], List[str]]:
    network = _mapping(_load_yaml(network_text), "network-config inválido")
    version = network.get("version")
    if version == 1:
        ipv4, gateway, dns, search_domains = _parse_network_v1(network, expected_mac)
    elif version == 2:
        ipv4, gateway, dns, search_domains = _parse_network_v2(network, expected_mac)
    else:
        raise CloudInitError("network-config version não suportada")
    return ipv4, gateway, dns, search_domains


def parse_seed(
    meta_text: str,
    user_text: str,
    network_text: str,
    *,
    source_vmid: int,
    vmid: int,
    expected_mac: str,
    expected_name: str,
    validation_host: Optional[str] = None,
    validation_port: int = 53,
) -> Dict[str, Any]:
    """Parse and validate a Proxmox NoCloud seed without executing YAML."""
    source = _vmid(source_vmid, "source_vmid")
    target = _vmid(vmid, "vmid")
    if source == target:
        raise CloudInitError("source_vmid e vmid devem ser distintos")
    mac = _mac(expected_mac)
    expected = _hostname(expected_name, "expected_name")
    _parse_meta(meta_text, expected)
    password_kind, password, user_domain = _parse_user(user_text, expected)
    ipv4, gateway, dns, search_domains = _parse_network(network_text, mac)
    if search_domains and search_domains[0] != user_domain:
        raise CloudInitError("domínio de network-config divergente")
    validation = _validation_host(dns[0] if validation_host is None else validation_host)
    port = _validation_port(validation_port)
    result: Dict[str, Any] = {
        "request": {
            "source_vmid": source,
            "vmid": target,
            "hostname": expected,
            "domain": user_domain,
            "ipv4": ipv4,
            "gateway": gateway,
            "dns": dns,
            "validation": {"tcp_host": validation, "tcp_port": port},
        },
        "username": ADMIN_USERNAME,
        "password_kind": password_kind,
        "password": password,
    }
    return result


# ---------------------------------------------------------------------------
# ISO reading through xorriso, without mounting or retaining seed files
# ---------------------------------------------------------------------------


Runner = Callable[..., Any]


def _runner_result(result: Any) -> Tuple[int, str]:
    if isinstance(result, subprocess.CompletedProcess):
        output = result.stdout if result.stdout is not None else ""
        if isinstance(output, bytes):
            output = output.decode("utf-8", "replace")
        if isinstance(result.stderr, bytes):
            output += result.stderr.decode("utf-8", "replace")
        elif isinstance(result.stderr, str):
            output += result.stderr
        return int(result.returncode), output
    if isinstance(result, tuple) and len(result) == 2:
        code, output = result
        return int(code), output.decode("utf-8", "replace") if isinstance(output, bytes) else str(output)
    if isinstance(result, str):
        return 0, result
    if isinstance(result, bytes):
        return 0, result.decode("utf-8", "replace")
    code = getattr(result, "returncode", 0)
    output = getattr(result, "stdout", "") or ""
    if isinstance(output, bytes):
        output = output.decode("utf-8", "replace")
    return int(code), str(output)


def _xorriso_call(path: Path, arguments: Sequence[str], runner: Optional[Runner]) -> str:
    command = ["xorriso", "-abort_on", "FAILURE", "-indev", str(path)] + list(arguments) + ["-end"]
    try:
        if runner is None:
            completed = subprocess.run(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                check=False,
                timeout=30,
            )
        else:
            completed = runner(command)
        code, output = _runner_result(completed)
    except Exception:
        raise CloudInitError("xorriso indisponível ou falhou") from None
    if code != 0:
        raise CloudInitError("xorriso recusou a mídia")
    return output


def _volume_label(output: str) -> str:
    match = re.search(r"(?im)^\s*Volume\s+id\s*:\s*(.*?)\s*$", output)
    label = match.group(1).strip().strip("'\"") if match else ""
    if label.casefold() != "cidata":
        raise CloudInitError("volume da mídia não é CIDATA")
    return label


def _listed_file_sizes(output: str) -> Dict[str, int]:
    sizes: Dict[str, int] = {}
    path_pattern = re.compile(r"(?:^|\s)['\"]?/(meta-data|user-data|network-config)['\"]?\s*$", re.IGNORECASE)
    for line in output.splitlines():
        match = path_pattern.search(line)
        if not match:
            continue
        name = match.group(1).lower()
        # xorriso lsdl is: mode links uid gid size date time path. The size
        # must be captured from that fixed field; taking the last integer from
        # the prefix would accidentally select the minute in the timestamp.
        size_match = re.match(
            r"^\s*\S+\s+\d+\s+\d+\s+\d+\s+(\d{1,20})\s+.*?(?:['\"])?/"
            r"(?:meta-data|user-data|network-config)(?:['\"])?\s*$",
            line,
            re.IGNORECASE,
        )
        if size_match is None:
            # Keep the seam usable with a minimal deterministic fake while
            # still requiring the size to be immediately before the path.
            simple_match = re.search(
                r"(?:^|\s)(\d{1,20})\s+(?:['\"])?/"
                r"(?:meta-data|user-data|network-config)(?:['\"])?\s*$",
                line,
                re.IGNORECASE,
            )
            if simple_match is not None:
                size_match = simple_match
        if size_match is None:
            raise CloudInitError("listagem xorriso sem tamanho")
        try:
            size = int(size_match.group(1))
        except ValueError:
            raise CloudInitError("tamanho de arquivo inválido") from None
        if name in sizes:
            raise CloudInitError("arquivo seed duplicado")
        sizes[name] = size
    if set(sizes) != set(SEED_FILES):
        raise CloudInitError("arquivos NoCloud obrigatórios ausentes")
    if any(size < 0 or size > MAX_SEED_FILE_BYTES for size in sizes.values()):
        raise CloudInitError("arquivo seed excede o limite")
    if sum(sizes.values()) > MAX_SEED_TOTAL_BYTES:
        raise CloudInitError("arquivos seed excedem o limite total")
    return sizes


def _safe_unlink(path: Path) -> None:
    try:
        if path.is_symlink() or not path.is_file():
            raise CloudInitError("extração xorriso produziu arquivo inválido")
        path.unlink()
    except CloudInitError:
        raise
    except Exception:
        raise CloudInitError("não foi possível remover arquivo temporário") from None


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            for block in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(block)
    except Exception:
        raise CloudInitError("não foi possível ler a mídia") from None
    return digest.hexdigest()


def read_seed_iso(path: os.PathLike[str] | str, *, runner: Optional[Runner] = None, xorriso_runner: Optional[Runner] = None, **parse_kwargs: Any) -> Dict[str, Any]:
    """Read exactly the three NoCloud files from a local CIDATA ISO.

    ``runner``/``xorriso_runner`` are test seams. A custom runner receives the
    complete argv list and may return CompletedProcess, ``(returncode, text)``
    or text. Production uses ``subprocess.run`` without a shell.
    """
    if runner is not None and xorriso_runner is not None:
        raise CloudInitError("runner ambíguo")
    runner = xorriso_runner or runner
    media = Path(path)
    try:
        info = media.lstat()
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            raise CloudInitError("mídia deve ser arquivo regular")
        if info.st_size > MAX_ISO_BYTES:
            raise CloudInitError("mídia excede 16 MiB")
    except CloudInitError:
        raise
    except Exception:
        raise CloudInitError("mídia não encontrada ou ilegível") from None
    media_sha256 = _sha256_file(media)
    _volume_label(_xorriso_call(media, ["-pvd_info"], runner))
    sizes = _listed_file_sizes(_xorriso_call(media, ["-find", "/", "-maxdepth", "1", "-type", "f", "-exec", "lsdl", "--"], runner))
    try:
        with tempfile.TemporaryDirectory(prefix="truenas-cloudinit-", dir="/tmp") as temp_name:
            temp_dir = Path(temp_name)
            texts: Dict[str, str] = {}
            for name in SEED_FILES:
                extracted = temp_dir / name
                _xorriso_call(media, ["-osirrox", "on", "-extract", f"/{name}", str(extracted)], runner)
                try:
                    extracted_info = extracted.lstat()
                    if stat.S_ISLNK(extracted_info.st_mode) or not stat.S_ISREG(extracted_info.st_mode):
                        raise CloudInitError("extração xorriso produziu arquivo inválido")
                    if extracted_info.st_size > sizes[name] or extracted_info.st_size > MAX_SEED_FILE_BYTES:
                        raise CloudInitError("arquivo extraído excede o limite")
                    raw = extracted.read_bytes()
                    if len(raw) != extracted_info.st_size:
                        raise CloudInitError("arquivo extraído mudou")
                    texts[name] = raw.decode("utf-8")
                except CloudInitError:
                    raise
                except UnicodeDecodeError:
                    raise CloudInitError("arquivo seed não é UTF-8") from None
                except Exception:
                    raise CloudInitError("não foi possível ler arquivo seed") from None
                finally:
                    if extracted.exists() or extracted.is_symlink():
                        _safe_unlink(extracted)
            parsed = parse_seed(texts["meta-data"], texts["user-data"], texts["network-config"], **parse_kwargs)
    except CloudInitError:
        raise
    except Exception:
        raise CloudInitError("falha ao ler mídia NoCloud") from None
    parsed["media_sha256"] = media_sha256
    return parsed


# ---------------------------------------------------------------------------
# Optional safe CLI (never prints the password value)
# ---------------------------------------------------------------------------


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Valida uma mídia NoCloud CIDATA do TrueNAS")
    parser.add_argument("iso")
    parser.add_argument("--source-vmid", type=int, required=True)
    parser.add_argument("--vmid", type=int, required=True)
    parser.add_argument("--expected-mac", required=True)
    parser.add_argument("--expected-name", required=True)
    parser.add_argument("--validation-host")
    parser.add_argument("--validation-port", type=int, default=53)
    try:
        arguments = parser.parse_args(argv)
        result = read_seed_iso(
            arguments.iso,
            source_vmid=arguments.source_vmid,
            vmid=arguments.vmid,
            expected_mac=arguments.expected_mac,
            expected_name=arguments.expected_name,
            validation_host=arguments.validation_host,
            validation_port=arguments.validation_port,
        )
        safe = dict(result)
        safe.pop("password", None)
        import json

        print(json.dumps(safe, ensure_ascii=False, sort_keys=True))
        return 0
    except CloudInitError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except (OSError, ValueError, TypeError):
        print("argumentos inválidos", file=sys.stderr)
        return 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
