#!/usr/bin/env python3
"""Admin TrueNAS com identidade NoCloud e senha solicitada somente pelo guest.

A mídia do PVE nunca é usada como código. Seu hash de senha serve apenas
para conferir a senha original digitada, não para cadastro como senha literal.
Uma senha inicial compartilhada pode ser configurada em arquivo privado no
host; nenhuma credencial é incluída em argv, ISO auxiliar, recibos ou logs.
"""
from __future__ import annotations

import argparse
import getpass
import hmac
import importlib.util
import json
import os
from pathlib import Path
import stat
import sys
from typing import Any, Callable, Optional
import unicodedata
import warnings

HERE = Path(__file__).resolve().parent
MAX_PASSWORD_BYTES = 2048


class CredentialError(RuntimeError):
    """Erro sem conteúdo secreto, inclusive quando dependências falham."""


def _load(name: str, filename: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, HERE / filename)
    if spec is None or spec.loader is None:
        raise CredentialError("módulo de provisionamento indisponível")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


_HOST: Any = None
_ADMIN: Any = None
_CLOUD: Any = None


def modules() -> tuple[Any, Any, Any]:
    global _HOST, _ADMIN, _CLOUD
    if _HOST is None:
        _HOST = _load("truenas_cloudinit_admin_host", "truenas-provision-clone.py")
        _ADMIN = _load("truenas_cloudinit_admin_native", "truenas-provision-admin.py")
        _CLOUD = _load("truenas_cloudinit_admin_reader", "truenas-cloudinit.py")
    return _HOST, _ADMIN, _CLOUD


def _validate_password(value: Any) -> str:
    if not isinstance(value, str) or not value or len(value.encode("utf-8")) > MAX_PASSWORD_BYTES:
        raise CredentialError("senha inicial inválida")
    if any(unicodedata.category(c).startswith("C") for c in value):
        raise CredentialError("senha inicial contém caractere de controle")
    return value


def hidden_prompt(message: str) -> str:
    # getpass normally falls back to echoing stdin without a terminal. Refuse
    # that fallback instead of displaying a credential in an unattended log.
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            return getpass.getpass(message, stream=sys.stderr)
        except (getpass.GetPassWarning, EOFError, OSError) as exc:
            raise CredentialError("entrada oculta requer terminal; use arquivo privado") from exc


def _checked_path(value: os.PathLike[str] | str) -> Path:
    path = Path(value)
    if not path.is_absolute() or path.is_symlink():
        raise CredentialError("arquivo de senha deve usar caminho absoluto sem symlink")
    if path.parent.resolve() != path.parent:
        raise CredentialError("diretório de senha não pode conter symlink")
    return path


def read_private_password(value: os.PathLike[str] | str) -> str:
    path = _checked_path(value)
    fd: Optional[int] = None
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600:
            raise CredentialError("arquivo de senha exige proprietário atual e permissão 0600")
        if info.st_size > MAX_PASSWORD_BYTES + 1:
            raise CredentialError("arquivo de senha excede o limite")
        data = os.read(fd, MAX_PASSWORD_BYTES + 2)
    except OSError as exc:
        raise CredentialError("não foi possível ler o arquivo privado") from exc
    finally:
        if fd is not None:
            os.close(fd)
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise CredentialError("arquivo privado não é UTF-8") from exc
    if text.endswith("\n"):
        text = text[:-1]
    return _validate_password(text)


def save_initial_password(value: os.PathLike[str] | str, *, prompt: Callable[[str], str] = hidden_prompt) -> dict[str, Any]:
    """Configura um arquivo novo, sem substituir credenciais existentes."""
    path = _checked_path(value)
    first = _validate_password(prompt("Senha inicial compartilhada: "))
    second = _validate_password(prompt("Repita a senha inicial: "))
    if not hmac.compare_digest(first.encode("utf-8"), second.encode("utf-8")):
        raise CredentialError("as senhas não coincidem")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    parent = path.parent.stat()
    if parent.st_uid != os.geteuid() or stat.S_IMODE(parent.st_mode) & 0o077:
        raise CredentialError("diretório da senha exige proprietário atual e permissão 0700")
    fd: Optional[int] = None
    created = False
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        created = True
        payload = (first + "\n").encode("utf-8")
        written = 0
        while written < len(payload):
            written += os.write(fd, payload[written:])
        os.fsync(fd)
    except OSError as exc:
        if created:
            try:
                path.unlink()
            except OSError:
                pass
        raise CredentialError("não foi possível criar arquivo privado novo; não sobrescreva o existente") from exc
    finally:
        if fd is not None:
            os.close(fd)
    return {"result": "initial_password_file_created", "changed": True, "file": str(path)}


class PasswordSource:
    """Stream JSON criado em memória apenas após ADMIN_PASSWORD_READY.

    O protocolo original chama read() uma vez. Em no-op não há prompt nem
    leitura do arquivo. Verify pode solicitar a senha para autenticar sem
    modificar a conta. Não conservar o segredo neste objeto.
    """

    def __init__(self, seed: dict[str, Any], *, cloud: Any, native: Any,
                 initial_password_file: Optional[str] = None, password_stdin: bool = False,
                 stdin: Any = None, prompt: Callable[[str], str] = hidden_prompt):
        self._seed = seed
        self._cloud = cloud
        self._native = native
        self._file = initial_password_file
        self._stdin = sys.stdin if stdin is None else stdin
        self._password_stdin = password_stdin
        self._prompt = prompt
        self._used = False

    def __repr__(self) -> str:
        return "<PasswordSource protected>"

    def read(self, size: int = -1) -> str:
        if self._used:
            raise CredentialError("senha já foi solicitada nesta operação")
        self._used = True
        if self._file is not None:
            password = read_private_password(self._file)
        elif self._password_stdin:
            password = self._native.read_password_stdin(self._stdin)
        else:
            password = _validate_password(self._prompt("Senha inicial de truenas_admin: "))
            if self._seed["password_kind"] == "unset":
                confirmation = _validate_password(self._prompt("Repita a senha inicial: "))
                if not hmac.compare_digest(password.encode("utf-8"), confirmation.encode("utf-8")):
                    raise CredentialError("as senhas não coincidem")
        password = _validate_password(password)
        kind = self._seed.get("password_kind")
        stored = self._seed.get("password")
        if kind == "hash":
            if not self._cloud.verify_password(password, stored):
                raise CredentialError("a senha não corresponde ao hash do drive Cloud-Init")
        elif kind == "plaintext":
            if not isinstance(stored, str) or not hmac.compare_digest(password.encode("utf-8"), stored.encode("utf-8")):
                raise CredentialError("a senha não corresponde ao drive Cloud-Init")
        elif kind != "unset":
            raise CredentialError("formato de credencial Cloud-Init não suportado")
        payload = json.dumps({"password": password}, ensure_ascii=False, separators=(",", ":")) + "\n"
        if size >= 0 and len(payload) > size:
            raise CredentialError("entrada de senha excede o limite do protocolo")
        return payload


def run_cloudinit_admin(state_file: str, *, operation: str, apply: bool = False,
                       console_ready: bool = False, serial_shell: bool = False,
                       initial_password_file: Optional[str] = None, password_stdin: bool = False,
                       password_stream: Any = None, prompt: Callable[[str], str] = hidden_prompt,
                       report_path: Optional[str] = None, timeout: int = 120,
                       runner: Any = None, serial_factory: Any = None) -> dict[str, Any]:
    host, native, cloud = modules()
    if operation not in {"apply", "verify"}:
        raise CredentialError("operação inválida")
    if initial_password_file is not None and password_stdin:
        raise CredentialError("escolha uma única origem para a senha")
    state = host.read_state(state_file)
    if not isinstance(state.get("cloudinit"), dict):
        raise CredentialError("o estado não pertence ao fluxo Cloud-Init")
    if operation == "apply" and not apply:
        plan = native.build_plan(state_file, operation, timeout)
        plan["input_source"] = "cloudinit_drive"
        plan["credential_transport"] = "guest_requested_stdin"
        return plan
    if not console_ready or not serial_shell:
        raise CredentialError("abra e observe a shell root serial antes da operação")
    # Verify state, exact current configuration and frozen NoCloud media before
    # opening the native protocol. No update/regeneration occurs here.
    seed = host.read_cloudinit_seed(state_file, runner=runner)
    if seed.get("username") != "truenas_admin":
        raise CredentialError("este bootstrap aceita somente truenas_admin")
    stream = PasswordSource(seed, cloud=cloud, native=native,
                            initial_password_file=initial_password_file,
                            password_stdin=password_stdin, stdin=password_stream, prompt=prompt)
    try:
        return native.run_admin(state_file, operation=operation, apply=apply,
                                console_ready=console_ready, serial_shell=serial_shell,
                                password_stdin=True, password_stream=stream,
                                report_path=report_path, timeout=timeout,
                                runner=runner, serial_factory=serial_factory)
    finally:
        # Best effort: Python immutable strings cannot promise memory erasure.
        seed.clear()


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Administrador TrueNAS com entrada NoCloud e senha em canal privado")
    sub = parser.add_subparsers(dest="action", required=True)
    setup = sub.add_parser("set-initial-password", help="gravar uma vez a senha provisória comum em arquivo 0600")
    setup.add_argument("--file", required=True)
    for action in ("apply", "verify"):
        item = sub.add_parser(action)
        item.add_argument("--state", required=True)
        item.add_argument("--console-ready", action="store_true")
        item.add_argument("--serial-shell", action="store_true")
        item.add_argument("--timeout", type=int, default=120)
        item.add_argument("--report")
        if action == "apply":
            item.add_argument("--apply", action="store_true")
        group = item.add_mutually_exclusive_group()
        group.add_argument("--initial-password-file")
        group.add_argument("--password-stdin", action="store_true")
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.action == "set-initial-password":
            result = save_initial_password(args.file)
        else:
            result = run_cloudinit_admin(args.state, operation=args.action,
                                        apply=getattr(args, "apply", False),
                                        console_ready=args.console_ready, serial_shell=args.serial_shell,
                                        initial_password_file=getattr(args, "initial_password_file", None),
                                        password_stdin=getattr(args, "password_stdin", False),
                                        report_path=args.report, timeout=args.timeout)
        print("MANUS_CLOUDINIT_ADMIN_BEGIN")
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        print("MANUS_CLOUDINIT_ADMIN_END")
        return 0
    except (Exception, KeyboardInterrupt):
        # Never serialize an exception from a media, parser, prompt or guest.
        print("MANUS_CLOUDINIT_ADMIN_BEGIN")
        print('{"result":"failure","error":"cloudinit_admin_operation_failed"}')
        print("MANUS_CLOUDINIT_ADMIN_END")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
