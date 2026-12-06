#!/usr/bin/env python3
"""Bootstrap seguro do administrador local ``truenas_admin`` no TrueNAS 25.10.8.

As chamadas sensíveis de contas usam somente ``truenas_api_client.Client.call``
em memória; a importação de ``Client`` é tardia para que importação e testes
unitários não precisem do pacote nem de um guest TrueNAS real.
"""

from __future__ import annotations

import argparse
import contextlib
import copy
import importlib.util
import io
import json
import os
import re
import sys
import termios
import unicodedata
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

EXPECTED_VERSION = "25.10.8"
ADMIN_USERNAME = "truenas_admin"
ROOT_USERNAME = "root"
MAX_PASSWORD_LINE_BYTES = 4096
API_TIMEOUT = 45
LOOPBACK_URI = "wss://127.0.0.1/api/current"
AUTH_STAGES = frozenset({
    "client_connect", "login_call", "login_response", "auth_me_call",
    "auth_me_identity", "auth_me_privilege", "authenticated", "logout_call",
})
CHECK_NAMES = (
    "account_verified",
    "full_admin",
    "authenticated",
    "root_disabled",
    "ssh_disabled",
    "network_unchanged",
    "identity_verified",
)


class BootstrapError(Exception):
    """Falha interna convertida em uma mensagem segura para o operador."""


class ManifestError(BootstrapError):
    """Manifesto ausente ou inválido."""


class RefusalError(BootstrapError):
    """Pré-condição recusada antes de uma mutação de conta."""


class PostFailureError(BootstrapError):
    """A aplicação foi iniciada ou a verificação pós-operação falhou."""


class VerificationError(PostFailureError):
    """A verificação ou autenticação não foi aprovada."""


_NETWORK_MODULE: Any = None


def _network() -> Any:
    """Carrega o módulo irmão somente quando a validação de rede é necessária."""
    global _NETWORK_MODULE
    if _NETWORK_MODULE is None:
        path = Path(__file__).with_name("truenas-bootstrap-network.py")
        spec = importlib.util.spec_from_file_location("truenas_bootstrap_network_admin", path)
        if spec is None or spec.loader is None:
            raise BootstrapError("módulo de rede indisponível")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _NETWORK_MODULE = module
    return _NETWORK_MODULE


def validate_manifest(manifest: Mapping[str, Any]) -> Dict[str, Any]:
    """Reutiliza a validação exata do manifesto do bootstrap de rede."""
    try:
        return dict(_network().validate_manifest(manifest))
    except Exception as exc:
        if isinstance(exc, ManifestError):
            raise
        raise ManifestError("manifesto inválido") from None


def load_manifest(path: os.PathLike[str] | str) -> Dict[str, Any]:
    try:
        return dict(_network().load_manifest(path))
    except Exception:
        raise ManifestError("não foi possível ler o manifesto") from None


class _StrictJSON:
    @staticmethod
    def pairs(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
        result: Dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate key")
            result[key] = value
        return result

    @staticmethod
    def constant(value: str) -> None:
        raise ValueError(value)


def _json_bytes(value: Any) -> bytes:
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError):
        raise BootstrapError("resultado de auditoria inválido") from None


def _safe_int(value: Any) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return None
    return value


def _roles(value: Any) -> Optional[List[str]]:
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        return None
    return list(value)


def _authenticated_roles(value: Any) -> Optional[List[str]]:
    """Accept native decoded sets or their wire marker; never infer WebUI roles."""
    if isinstance(value, (set, frozenset)):
        if any(not isinstance(item, str) for item in value):
            return None
        return sorted(value)
    if isinstance(value, dict):
        if set(value) != {"$set"}:
            return None
        value = value["$set"]
    return _roles(value)


def _account_name(account: Mapping[str, Any]) -> Optional[str]:
    for key in ("username", "name", "pw_name"):
        value = account.get(key)
        if isinstance(value, str):
            return value
    return None


def _is_full_admin(account: Mapping[str, Any]) -> bool:
    values = _roles(account.get("roles"))
    return bool(values is not None and "FULL_ADMIN" in values)


def _default_client_factory(**kwargs: Any) -> Any:
    # Importação deliberadamente dentro da fábrica: testes e importação do
    # script não carregam a biblioteca nem abrem um socket.
    from truenas_api_client import Client

    uri = kwargs.pop("uri", None)
    if uri is None:
        return Client(uri=None, **kwargs)
    return Client(uri, **kwargs)


class Runtime:
    """Fronteira do guest: rede somente delegada ao módulo irmão; API em memória."""

    def __init__(
        self,
        network_runtime: Any = None,
        client_factory: Any = None,
        api_timeout: int = API_TIMEOUT,
        loopback_client_factory: Any = None,
    ) -> None:
        if isinstance(api_timeout, bool) or not isinstance(api_timeout, int) or not 1 <= api_timeout <= 300:
            raise BootstrapError("timeout de API inválido")
        self.network_runtime = network_runtime or _network().Runtime()
        self.client_factory = client_factory or _default_client_factory
        self.loopback_client_factory = loopback_client_factory or self.client_factory
        self.api_timeout = api_timeout

    def ensure_root(self) -> None:
        method = getattr(self.network_runtime, "ensure_root", None)
        if callable(method):
            try:
                method()
            except Exception:
                raise RefusalError("execução exige root") from None
        elif hasattr(os, "geteuid") and os.geteuid() != 0:
            raise RefusalError("execução exige root")

    def collect_identity(self, manifest: Mapping[str, Any]) -> Dict[str, Any]:
        return dict(self.network_runtime.collect_identity(manifest))

    def resolve_interface(self, manifest: Mapping[str, Any]) -> str:
        return str(self.network_runtime.resolve_interface(manifest))

    def read_network_state(self, interface_name: str) -> Dict[str, Any]:
        return dict(self.network_runtime.read_network_state(interface_name))

    def verify_state(self, manifest: Mapping[str, Any], interface_name: str) -> Dict[str, Any]:
        return dict(self.network_runtime.verify_state(manifest, interface_name))

    def service_state(self) -> Dict[str, Any]:
        """Read the global SSH service state without changing it."""
        value = self.call("service.query", [["service", "=", "ssh"]])
        if not isinstance(value, list):
            raise BootstrapError("service.query não retornou lista")
        matches = [item for item in value if isinstance(item, dict) and item.get("service") == "ssh"]
        if len(matches) != 1:
            raise BootstrapError("estado global de SSH ambíguo")
        item = matches[0]
        if not isinstance(item.get("enable"), bool) or not isinstance(item.get("state"), str):
            raise BootstrapError("estado global de SSH inválido")
        return {
            "service": "ssh",
            "enable": item["enable"],
            "state": item["state"],
        }

    @staticmethod
    def _close(client: Any) -> None:
        close = getattr(client, "close", None)
        if callable(close):
            with contextlib.suppress(Exception):
                close()

    def _new_unix_client(self) -> Any:
        try:
            return self.client_factory(uri=None, call_timeout=self.api_timeout, verify_ssl=True)
        except Exception:
            raise BootstrapError("cliente API indisponível") from None

    def call(self, method: str, *params: Any) -> Any:
        """Executa uma chamada API única, sem retry, comando externo ou log."""
        if not isinstance(method, str) or not re.fullmatch(r"[a-z][a-z0-9_.]+", method):
            raise BootstrapError("método API inválido")
        client = self._new_unix_client()
        try:
            try:
                return client.call(method, *params)
            except Exception:
                raise BootstrapError("chamada API recusada") from None
        finally:
            self._close(client)

    @staticmethod
    def _call_client(client: Any, method: str, *params: Any) -> Any:
        try:
            return client.call(method, *params)
        except Exception:
            raise VerificationError("autenticação API recusada") from None

    def authenticate(self, password: str) -> Dict[str, Any]:
        """Autentica em um cliente novo de loopback e sempre tenta logout."""
        self.auth_stage = "client_connect"
        if not isinstance(password, str) or not password:
            raise VerificationError("segredo ausente")
        try:
            client = self.loopback_client_factory(
                uri=LOOPBACK_URI,
                call_timeout=self.api_timeout,
                verify_ssl=False,
            )
        except Exception:
            raise VerificationError("cliente de autenticação indisponível") from None
        primary_error = False
        try:
            try:
                self.auth_stage = "login_call"
                login = client.call(
                    "auth.login_ex",
                    {
                        "mechanism": "PASSWORD_PLAIN",
                        "username": ADMIN_USERNAME,
                        "password": password,
                    },
                )
                self.auth_stage = "login_response"
                if not isinstance(login, dict) or login.get("response_type") != "SUCCESS":
                    raise VerificationError("autenticação API recusada")
                self.auth_stage = "auth_me_call"
                me = client.call("auth.me")
                self.auth_stage = "auth_me_identity"
                if not isinstance(me, dict) or me.get("pw_name") != ADMIN_USERNAME:
                    raise VerificationError("identidade autenticada inválida")
                self.auth_stage = "auth_me_privilege"
                privilege = me.get("privilege")
                if isinstance(privilege, dict):
                    authenticated_roles = privilege.get("roles")
                else:
                    authenticated_roles = me.get("roles")
                authenticated_roles = _authenticated_roles(authenticated_roles)
                if authenticated_roles is None or "FULL_ADMIN" not in authenticated_roles:
                    raise VerificationError("privilégio autenticado inválido")
                self.auth_stage = "authenticated"
                return {
                    "response_type": "SUCCESS",
                    "pw_name": ADMIN_USERNAME,
                    "roles": ["FULL_ADMIN"],
                }
            except VerificationError:
                primary_error = True
                raise
            except Exception:
                primary_error = True
                raise VerificationError("autenticação API recusada") from None
        finally:
            logout_error = False
            try:
                client.call("auth.logout")
            except Exception:
                logout_error = True
            finally:
                # Closing is independent of logout success, including when
                # logout itself raises while the primary operation succeeded.
                self._close(client)
            if logout_error and not primary_error:
                self.auth_stage = "logout_call"
                raise VerificationError("logout API recusado") from None


class _AccountState:
    def __init__(self, root: Dict[str, Any], admin: Optional[Dict[str, Any]], accounts: List[Dict[str, Any]], setup: bool):
        self.root = root
        self.admin = admin
        self.accounts = accounts
        self.setup = setup


class BootstrapAdmin:
    """Orquestra o preflight e a criação/verificação idempotente do administrador."""

    def __init__(
        self,
        manifest: Mapping[str, Any],
        runtime: Any,
        expected_user_id: Optional[int] = None,
        enforce_root: bool = True,
    ) -> None:
        self.manifest = validate_manifest(manifest)
        if expected_user_id is not None and _safe_int(expected_user_id) is None:
            raise RefusalError("expected-user-id inválido")
        self.runtime = runtime
        self.expected_user_id = expected_user_id
        self.enforce_root = enforce_root
        self.identity: Dict[str, Any] = {}
        self.network: Dict[str, Any] = {}
        self._interface_name: Optional[str] = None
        self._network_state: Optional[Dict[str, Any]] = None
        self._ssh_before: Optional[Dict[str, Any]] = None
        self.account_state: Optional[_AccountState] = None
        self.root_before: Optional[Dict[str, Any]] = None
        self.admin_changed = False
        self.user_id: Optional[int] = None
        self.checks: Dict[str, bool] = {key: False for key in CHECK_NAMES}

    def _call(self, method: str, *params: Any) -> Any:
        call = getattr(self.runtime, "call", None)
        if not callable(call):
            raise BootstrapError("runtime API incompatível")
        return call(method, *params)

    def _validate_identity(self, identity: Mapping[str, Any]) -> Dict[str, Any]:
        if not isinstance(identity, dict):
            raise RefusalError("identidade do guest inválida")
        try:
            guard = _network().BootstrapNetwork(self.manifest, runtime=self.runtime, enforce_root=False)
            guard.identity = dict(identity)
            guard._validate_identity()
        except RefusalError:
            raise
        except Exception:
            raise RefusalError("evidência de identidade inválida") from None
        normalized = dict(identity)
        normalized["version"] = EXPECTED_VERSION
        return normalized

    @staticmethod
    def _network_safe(value: Mapping[str, Any]) -> Dict[str, Any]:
        return {str(key): bool(item) for key, item in value.items() if isinstance(key, str) and isinstance(item, bool)}

    def _preflight_network(self) -> None:
        try:
            self.identity = self._validate_identity(self.runtime.collect_identity(self.manifest))
            self.checks["identity_verified"] = True
            interface_name = self.runtime.resolve_interface(self.manifest)
            if not isinstance(interface_name, str) or not interface_name:
                raise RefusalError("interface de rede inválida")
            self._interface_name = interface_name
            # Estas três operações são deliberadamente anteriores a qualquer
            # chamada de conta e delegam somente leituras ao módulo de rede.
            state = self.runtime.read_network_state(interface_name)
            if not isinstance(state, dict):
                raise RefusalError("estado de rede inválido")
            self._network_state = copy.deepcopy(state)
            verification = self.runtime.verify_state(self.manifest, interface_name)
            if not isinstance(verification, dict) or verification.get("ok") is not True:
                raise RefusalError("rede anterior não está verificada")
            self.network = self._network_safe(verification)
        except RefusalError:
            self.checks["identity_verified"] = False
            self.checks["network_unchanged"] = False
            raise
        except Exception:
            self.checks["identity_verified"] = False
            self.checks["network_unchanged"] = False
            raise RefusalError("preflight de rede recusado") from None

    @staticmethod
    def _ssh_disabled(state: Mapping[str, Any]) -> bool:
        return state.get("service") == "ssh" and state.get("enable") is False and state.get("state") == "STOPPED"

    def _preflight_ssh(self) -> None:
        service_state = getattr(self.runtime, "service_state", None)
        if not callable(service_state):
            raise RefusalError("runtime sem leitura do estado global de SSH")
        try:
            state = service_state()
        except RefusalError:
            raise
        except Exception:
            raise RefusalError("estado global de SSH recusado") from None
        if not isinstance(state, dict) or not self._ssh_disabled(state):
            raise RefusalError("SSH global não está desabilitado")
        self._ssh_before = dict(state)
        self.checks["ssh_disabled"] = True

    def _read_ssh_state(self) -> Dict[str, Any]:
        service_state = getattr(self.runtime, "service_state", None)
        if not callable(service_state):
            raise PostFailureError("runtime sem leitura do estado global de SSH")
        try:
            state = service_state()
        except PostFailureError:
            raise
        except Exception:
            raise PostFailureError("estado global de SSH não pôde ser revalidado") from None
        if not isinstance(state, dict) or not self._ssh_disabled(state):
            raise PostFailureError("SSH global foi habilitado")
        return dict(state)

    @staticmethod
    def _parse_accounts(value: Any) -> List[Dict[str, Any]]:
        if not isinstance(value, list):
            raise RefusalError("user.query não retornou lista")
        result: List[Dict[str, Any]] = []
        for account in value:
            if not isinstance(account, dict):
                raise RefusalError("user.query contém conta inválida")
            result.append(dict(account))
        return result

    @staticmethod
    def _root_policy(root: Mapping[str, Any]) -> Tuple[Any, ...]:
        return (
            root.get("id"),
            root.get("uid"),
            root.get("builtin"),
            root.get("password_disabled"),
            root.get("locked"),
            root.get("ssh_password_enabled"),
        )

    @classmethod
    def _inspect_accounts(cls, accounts: List[Dict[str, Any]], setup: bool) -> _AccountState:
        roots = [item for item in accounts if item.get("uid") == 0 or _account_name(item) == ROOT_USERNAME]
        if len(roots) != 1:
            raise RefusalError("conta root ambígua ou ausente")
        root = roots[0]
        if (
            root.get("id") != 1
            or root.get("uid") != 0
            or root.get("builtin") is not True
            or root.get("password_disabled") is not True
            or root.get("ssh_password_enabled") is not False
        ):
            raise RefusalError("root ou SSH não está desabilitado")
        admins = [item for item in accounts if _is_full_admin(item)]
        for item in admins:
            if item is not root and _account_name(item) != ADMIN_USERNAME:
                raise RefusalError("conta administrativa inesperada")
        matching = [item for item in accounts if _account_name(item) == ADMIN_USERNAME]
        if len(matching) > 1:
            raise RefusalError("truenas_admin ambíguo")
        admin = matching[0] if matching else None
        return _AccountState(root, admin, accounts, setup)

    def _preflight_accounts(self) -> _AccountState:
        try:
            setup = self._call("user.has_local_administrator_set_up")
            if not isinstance(setup, bool):
                raise RefusalError("has_local_administrator_set_up não retornou booleano")
            accounts = self._parse_accounts(self._call("user.query"))
            state = self._inspect_accounts(accounts, setup)
            if (state.admin is None) != (setup is False):
                raise RefusalError("estado do administrador é inconsistente")
            if state.admin is not None:
                self.user_id = _safe_int(state.admin.get("id"))
                if self.user_id is None:
                    raise RefusalError("id do administrador inválido")
                if self.expected_user_id is None:
                    raise RefusalError("expected-user-id é obrigatório para conta existente")
                if self.user_id != self.expected_user_id:
                    raise RefusalError("id do administrador não confere")
            self.root_before = dict(state.root)
            self.account_state = state
            self.checks["root_disabled"] = True
            return state
        except RefusalError:
            raise
        except Exception:
            raise RefusalError("preflight de contas recusado") from None

    @staticmethod
    def _validate_admin_policy(admin: Mapping[str, Any]) -> None:
        if (
            _account_name(admin) != ADMIN_USERNAME
            or _safe_int(admin.get("id")) is None
            or admin.get("uid") == 0
            or admin.get("builtin") is True
            or admin.get("locked") is not False
            or admin.get("password_disabled") is not False
            or not _is_full_admin(admin)
        ):
            raise RefusalError("política do administrador inválida")
        if "ssh_password_enabled" in admin and admin.get("ssh_password_enabled") is not False:
            raise RefusalError("SSH do administrador não está desabilitado")

    @staticmethod
    def _entry_for_method(methods: Any, target: str) -> Optional[Mapping[str, Any]]:
        if isinstance(methods, dict):
            direct = methods.get(target)
            if isinstance(direct, dict):
                return direct
            for key in ("methods", "items", "result"):
                nested = methods.get(key)
                found = BootstrapAdmin._entry_for_method(nested, target)
                if found is not None:
                    return found
        elif isinstance(methods, list):
            for item in methods:
                if not isinstance(item, dict):
                    continue
                name = item.get("_name_") or item.get("title") or item.get("method") or item.get("id")
                if name == target:
                    return item
        return None

    @staticmethod
    def _argument_name(argument: Mapping[str, Any]) -> Optional[str]:
        """Return only schema names used by the observed TrueNAS contract."""
        for key in ("_name_", "title"):
            value = argument.get(key)
            if isinstance(value, str) and value:
                return value
        return None

    @staticmethod
    def _kind(value: Any) -> Optional[str]:
        if isinstance(value, str):
            return value.strip().lower()
        if isinstance(value, dict):
            for key in ("type", "kind", "name"):
                if isinstance(value.get(key), str):
                    return value[key].strip().lower()
        return None

    @staticmethod
    def _enum_values(argument: Mapping[str, Any]) -> List[Any]:
        for key in ("enum", "values", "enum_values", "choices"):
            value = argument.get(key)
            if isinstance(value, list):
                return list(value)
        type_value = argument.get("type")
        if isinstance(type_value, dict):
            for key in ("enum", "values", "enum_values", "choices"):
                value = type_value.get(key)
                if isinstance(value, list):
                    return list(value)
        return []

    @classmethod
    def _validate_setup_contract(cls, methods: Any) -> None:
        entry = cls._entry_for_method(methods, "user.setup_local_administrator")
        if entry is None:
            raise RefusalError("contrato da API mudou")
        accepts = entry.get("accepts")
        if not isinstance(accepts, list):
            accepts = entry.get("args")
        if not isinstance(accepts, list):
            accepts = entry.get("parameters")
        if not isinstance(accepts, list) or len(accepts) != 3 or any(not isinstance(item, dict) for item in accepts):
            raise RefusalError("contrato da API mudou")
        names = [cls._argument_name(item) for item in accepts]
        if any(name is None for name in names) or len(set(names)) != len(names):
            raise RefusalError("contrato da API mudou")
        by_name = dict(zip(names, accepts))
        if set(by_name) != {"username", "password", "options"}:
            raise RefusalError("contrato da API mudou")
        username = by_name["username"]
        password = by_name["password"]
        options = by_name["options"]
        username_kind = cls._kind(username.get("type"))
        enum_values = cls._enum_values(username)
        if username_kind != "string" or enum_values != [ROOT_USERNAME, ADMIN_USERNAME]:
            raise RefusalError("contrato da API mudou")
        if cls._kind(password.get("type")) != "string" or cls._kind(options.get("type")) not in {"object", "dict"}:
            raise RefusalError("contrato da API mudou")
        properties = options.get("properties")
        if options.get("additionalProperties") is not False or not isinstance(properties, dict) or set(properties) != {"ec2"}:
            raise RefusalError("contrato da API mudou")
        ec2 = properties.get("ec2")
        if not isinstance(ec2, dict):
            raise RefusalError("contrato da API mudou")
        any_of = ec2.get("anyOf")
        if not isinstance(any_of, list) or not any(
            isinstance(item, dict) and cls._kind(item.get("type")) == "null" for item in any_of
        ):
            raise RefusalError("contrato da API mudou")
        returns = entry.get("returns", entry.get("return", entry.get("return_type")))
        if (
            not isinstance(returns, list)
            or len(returns) != 1
            or not isinstance(returns[0], dict)
            or cls._kind(returns[0].get("type")) != "null"
        ):
            raise RefusalError("contrato da API mudou")
        if any(entry.get(key) is not True for key in ("no_auth_required", "pass_application", "require_websocket")):
            raise RefusalError("contrato da API mudou")

    def _ensure_setup_contract(self) -> None:
        self._validate_setup_contract(self._call("core.get_methods"))

    @staticmethod
    def _password_options() -> Dict[str, bool]:
        return {}

    def _read_password(self, input_stream: Any, output_stream: Any, nonce: str) -> str:
        try:
            with _echo_disabled(input_stream):
                # The marker is emitted only after _echo_disabled has
                # successfully entered (and therefore after tcsetattr ECHO
                # off on a real TTY).
                output_stream.write(f"ADMIN_PASSWORD_READY_{nonce}\n")
                output_stream.flush()
                line = input_stream.readline(MAX_PASSWORD_LINE_BYTES + 2)
        except RefusalError:
            raise
        except Exception:
            raise RefusalError("não foi possível ler o segredo") from None
        if isinstance(line, bytes):
            raw = line
            try:
                text = line.decode("utf-8")
            except UnicodeDecodeError:
                raise RefusalError("segredo não é UTF-8") from None
        elif isinstance(line, str):
            text = line
            try:
                raw = text.encode("utf-8")
            except UnicodeEncodeError:
                raise RefusalError("segredo não é UTF-8") from None
        else:
            raise RefusalError("entrada de segredo inválida")
        if not text.endswith("\n") or text.count("\n") != 1 or "\r" in text:
            raise RefusalError("segredo deve terminar com newline LF")
        payload_text = text[:-1]
        payload_raw = raw[:-1]
        if len(payload_raw) > MAX_PASSWORD_LINE_BYTES:
            raise RefusalError("segredo excede limite")
        try:
            payload = json.loads(
                payload_text,
                object_pairs_hook=_StrictJSON.pairs,
                parse_constant=_StrictJSON.constant,
            )
        except (TypeError, ValueError, json.JSONDecodeError):
            raise RefusalError("segredo deve ser JSON de linha única") from None
        if not isinstance(payload, dict) or set(payload) != {"password"} or not isinstance(payload["password"], str) or not payload["password"]:
            raise RefusalError("segredo ausente ou inválido")
        password = payload["password"]
        if any(unicodedata.category(character).startswith("C") for character in password):
            raise RefusalError("segredo contém caractere de controle")
        return password

    def _authenticate(self, password: str) -> Dict[str, Any]:
        authenticate = getattr(self.runtime, "authenticate", None)
        if not callable(authenticate):
            raise VerificationError("runtime de autenticação incompatível")
        try:
            result = authenticate(password)
        except VerificationError:
            raise
        except Exception:
            raise VerificationError("autenticação API recusada") from None
        if (
            not isinstance(result, dict)
            or result.get("response_type") != "SUCCESS"
            or result.get("pw_name") != ADMIN_USERNAME
            or not isinstance(result.get("roles"), list)
            or "FULL_ADMIN" not in result["roles"]
        ):
            raise VerificationError("autenticação API recusada")
        self.checks["authenticated"] = True
        return {"response_type": "SUCCESS", "pw_name": ADMIN_USERNAME, "roles": ["FULL_ADMIN"]}

    def _revalidate_after_setup(self) -> None:
        before_identity = copy.deepcopy(self.identity)
        before_network = copy.deepcopy(self.network)
        before_interface = self._interface_name
        before_network_state = copy.deepcopy(self._network_state)
        before_ssh = copy.deepcopy(self._ssh_before)
        try:
            self._preflight_network()
        except Exception:
            self.checks["identity_verified"] = False
            self.checks["network_unchanged"] = False
            raise PostFailureError("identidade/rede não pôde ser revalidada") from None
        if self.identity != before_identity:
            self.checks["identity_verified"] = False
            self.checks["network_unchanged"] = False
            raise PostFailureError("identidade foi alterada")
        if (
            self._interface_name != before_interface
            or self.network != before_network
            or self._network_state != before_network_state
        ):
            self.checks["network_unchanged"] = False
            raise PostFailureError("rede foi alterada")
        try:
            after_ssh = self._read_ssh_state()
        except PostFailureError:
            self.checks["ssh_disabled"] = False
            raise
        if before_ssh is None or after_ssh != before_ssh:
            self.checks["ssh_disabled"] = False
            raise PostFailureError("estado global de SSH foi alterado")
        self.checks["network_unchanged"] = True

    def _post_setup(self) -> _AccountState:
        setup = self._call("user.has_local_administrator_set_up")
        if setup is not True:
            raise PostFailureError("administrador não foi confirmado")
        accounts = self._parse_accounts(self._call("user.query"))
        state = self._inspect_accounts(accounts, True)
        if state.admin is None:
            raise PostFailureError("conta administrativa não foi confirmada")
        created_id = _safe_int(state.admin.get("id"))
        if created_id is None or (self.expected_user_id is not None and created_id != self.expected_user_id):
            raise PostFailureError("id criado não confere")
        self._validate_admin_policy(state.admin)
        self.checks["account_verified"] = True
        self.checks["full_admin"] = True
        if self.root_before is None or self._root_policy(state.root) != self._root_policy(self.root_before):
            self.checks["root_disabled"] = False
            raise PostFailureError("política root foi alterada")
        self.user_id = created_id
        self._revalidate_after_setup()
        return state

    def _safe_outcome(self, result: str, status: str, changed: bool) -> Dict[str, Any]:
        stage = getattr(self.runtime, "auth_stage", None)
        diagnostic = stage if isinstance(stage, str) and stage in AUTH_STAGES and status != "ok" else None
        return {
            "operation": result,
            "result": result,
            "status": status,
            "changed": bool(changed),
            "admin_changed": bool(self.admin_changed),
            "username": ADMIN_USERNAME,
            "manifestsha": _network().manifest_digest(self.manifest),
            "user_id": self.user_id,
            "error": diagnostic,
            "checks": {key: bool(self.checks.get(key, False)) for key in CHECK_NAMES},
            "identity": {
                key: value
                for key, value in self.identity.items()
                if key in {
                    "version",
                    "machine_id_valid",
                    "firstboot_consumed",
                    "only_bootpool_online",
                    "dmi_uuid_matches",
                    "disk_serial_matches",
                    "mac_matches",
                    "base_source_id",
                    "interface",
                }
                and (isinstance(value, (str, bool, int)) or value is None)
            },
            "network": dict(self.network),
        }

    def _attach_outcome(self, error: BaseException, result: str, status: str, changed: bool) -> None:
        with contextlib.suppress(Exception):
            setattr(error, "outcome", self._safe_outcome(result, status, changed))

    def _common_preflight(self) -> _AccountState:
        if self.enforce_root:
            ensure = getattr(self.runtime, "ensure_root", None)
            if not callable(ensure):
                raise RefusalError("runtime sem guarda root")
            ensure()
        self._preflight_network()
        self._preflight_ssh()
        return self._preflight_accounts()

    def apply(self, input_stream: Any = None, output_stream: Any = None, password_stdin: bool = False, nonce: str = "") -> Dict[str, Any]:
        input_stream = input_stream or sys.stdin
        output_stream = output_stream or sys.stdout
        try:
            state = self._common_preflight()
            if state.admin is not None:
                self._validate_admin_policy(state.admin)
                self.checks["account_verified"] = True
                self.checks["full_admin"] = True
                self.checks["network_unchanged"] = True
                self.admin_changed = False
                return self._safe_outcome("no_op", "ok", False)
            self._ensure_setup_contract()
            if not password_stdin:
                raise RefusalError("--password-stdin é obrigatório")
            password = self._read_password(input_stream, output_stream, nonce)
            # A tentativa de setup é considerada mutação potencial. Não há
            # rollback/reset/update de usuário mesmo quando a confirmação falha.
            self.admin_changed = True
            self._call("user.setup_local_administrator", ADMIN_USERNAME, password, self._password_options())
            state = self._post_setup()
            self.account_state = state
            self._authenticate(password)
            return self._safe_outcome("success_apply", "ok", True)
        except (RefusalError, ManifestError) as error:
            self._attach_outcome(error, "refused", "refusal", self.admin_changed)
            raise
        except PostFailureError as error:
            self._attach_outcome(error, "postfailure", "postfailure", self.admin_changed)
            raise
        except Exception:
            error = PostFailureError("falha pós-operação")
            self._attach_outcome(error, "postfailure", "postfailure", self.admin_changed)
            raise error from None

    def verify(self, input_stream: Any = None, output_stream: Any = None, password_stdin: bool = False, nonce: str = "") -> Dict[str, Any]:
        input_stream = input_stream or sys.stdin
        output_stream = output_stream or sys.stdout
        try:
            state = self._common_preflight()
            if state.admin is None:
                raise VerificationError("administrador ausente")
            self._validate_admin_policy(state.admin)
            self.checks["account_verified"] = True
            self.checks["full_admin"] = True
            self.checks["network_unchanged"] = True
            if not password_stdin:
                raise RefusalError("--password-stdin é obrigatório para verify")
            password = self._read_password(input_stream, output_stream, nonce)
            self._authenticate(password)
            self.admin_changed = False
            return self._safe_outcome("verify_ok", "ok", False)
        except (RefusalError, ManifestError) as error:
            self._attach_outcome(error, "refused", "refusal", False)
            raise
        except PostFailureError as error:
            self._attach_outcome(error, "postfailure", "postfailure", False)
            raise
        except Exception:
            error = VerificationError("falha de verificação")
            self._attach_outcome(error, "postfailure", "postfailure", False)
            raise error from None


def _echo_disabled(stream: Any) -> Any:
    """Contexto que desliga ECHO somente para um stdin TTY real."""
    @contextlib.contextmanager
    def manager() -> Iterable[None]:
        isatty = getattr(stream, "isatty", None)
        if not callable(isatty) or not isatty():
            yield
            return
        try:
            fd = stream.fileno()
            old = termios.tcgetattr(fd)
            new = list(old)
            new[3] &= ~termios.ECHO
            termios.tcsetattr(fd, termios.TCSADRAIN, new)
        except (OSError, ValueError, AttributeError):
            raise RefusalError("não foi possível desabilitar echo") from None
        try:
            yield
        finally:
            with contextlib.suppress(OSError, ValueError, AttributeError):
                termios.tcsetattr(fd, termios.TCSADRAIN, old)

    return manager()


def _nonce(value: str) -> str:
    if not isinstance(value, str) or re.fullmatch(r"[0-9a-fA-F]{1,128}", value) is None:
        raise RefusalError("nonce deve ser hexadecimal")
    return value


def _audit_line(nonce: str, outcome: Mapping[str, Any]) -> str:
    safe = dict(outcome)
    # Nunca copie exceções, requests ou estruturas de cliente para a auditoria.
    return _json_bytes(safe).decode("utf-8")


def _emit_result(output_stream: Any, nonce: str, outcome: Mapping[str, Any]) -> None:
    output_stream.write(f"ADMIN_RESULT_BEGIN_{nonce}\n")
    output_stream.write(_audit_line(nonce, outcome) + "\n")
    output_stream.write(f"ADMIN_RESULT_END_{nonce}\n")
    output_stream.flush()


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="bootstrap administrativo TrueNAS")
    parser.add_argument("--manifest", required=True)
    parser.add_argument("--operation", choices=("apply", "verify"), required=True)
    parser.add_argument("--nonce", required=True)
    parser.add_argument("--expected-user-id", type=int)
    parser.add_argument("--password-stdin", action="store_true")
    return parser


def main(
    argv: Optional[Sequence[str]] = None,
    *,
    runtime: Any = None,
    input_stream: Any = None,
    output_stream: Any = None,
) -> int:
    output_stream = output_stream or sys.stdout
    nonce = ""
    operation = "unknown"
    admin: Optional[BootstrapAdmin] = None
    try:
        args = _parser().parse_args(argv)
        nonce = _nonce(args.nonce)
        operation = args.operation
        manifest = load_manifest(args.manifest)
        selected_runtime = runtime if runtime is not None else Runtime()
        admin = BootstrapAdmin(
            manifest,
            selected_runtime,
            expected_user_id=args.expected_user_id,
        )
        if operation == "apply":
            outcome = admin.apply(
                input_stream=input_stream or sys.stdin,
                output_stream=output_stream,
                password_stdin=args.password_stdin,
                nonce=nonce,
            )
        else:
            outcome = admin.verify(
                input_stream=input_stream or sys.stdin,
                output_stream=output_stream,
                password_stdin=args.password_stdin,
                nonce=nonce,
            )
        _emit_result(output_stream, nonce, outcome)
        return 0
    except (RefusalError, ManifestError) as error:
        result = getattr(error, "outcome", None)
        if not isinstance(result, dict):
            result = {
                "operation": "refused",
                "result": "refused",
                "status": "refusal",
                "changed": False,
                "admin_changed": bool(getattr(admin, "admin_changed", False)),
                "user_id": getattr(admin, "user_id", None),
            }
        if nonce:
            with contextlib.suppress(Exception):
                _emit_result(output_stream, nonce, result)
        return 40
    except PostFailureError as error:
        result = getattr(error, "outcome", None)
        if not isinstance(result, dict):
            result = {
                "operation": operation,
                "result": "postfailure",
                "status": "postfailure",
                "changed": bool(getattr(admin, "admin_changed", False)),
                "admin_changed": bool(getattr(admin, "admin_changed", False)),
                "user_id": getattr(admin, "user_id", None),
            }
        if nonce:
            with contextlib.suppress(Exception):
                _emit_result(output_stream, nonce, result)
        return 41
    except SystemExit:
        raise
    except Exception:
        result = {
            "operation": operation,
            "result": "postfailure",
            "status": "postfailure",
            "changed": bool(getattr(admin, "admin_changed", False)),
            "admin_changed": bool(getattr(admin, "admin_changed", False)),
            "user_id": getattr(admin, "user_id", None),
        }
        if nonce:
            with contextlib.suppress(Exception):
                _emit_result(output_stream, nonce, result)
        return 41


if __name__ == "__main__":
    raise SystemExit(main())
