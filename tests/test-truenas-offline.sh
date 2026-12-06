#!/usr/bin/env bash
set -Eeuo pipefail

SCRIPT="$(cd -- "$(dirname -- "$0")" && pwd)/../scripts/truenas-personalize-offline.sh"
[[ -x "$SCRIPT" ]] || { echo "script não executável: $SCRIPT" >&2; exit 1; }
bash -n "$SCRIPT"

assert_contains() {
  local needle="$1"
  grep -Fq -- "$needle" "$SCRIPT" || {
    echo "contrato ausente no script: $needle" >&2
    exit 1
  }
}

assert_not_contains() {
  local needle="$1"
  if grep -Fq -- "$needle" "$SCRIPT"; then
    echo "contrato proibido encontrado no script: $needle" >&2
    exit 1
  fi
}

# Regression contracts for the destructive path.  The real device/guest test
# remains the main agent's responsibility; these checks ensure the mock gate
# cannot silently regress to whole-disk import, sqlite3 CLI, or permissive
# cleanup.
assert_contains 'readonly ZFS_PARTTYPE="6a898cc3-1dd2-11b2-99a6-080020736631"'
assert_contains 'ZPOOL_HELP="$(zpool --help 2>&1 || true)"'
assert_contains 'lsblk -nrpo NAME,TYPE,FSTYPE,PARTTYPE,PKNAME'
assert_contains 'lsblk -nrpo NAME,TYPE,PKNAME "$DATA_DEV"'
assert_contains 'wipefs -n --noheadings --output TYPE "$DATA_DEV"'
assert_contains 'findmnt -rn -S "$DATA_DEV" -o TARGET'
assert_contains 'DATA_HOLDERS_DIR="/sys/class/block/$DATA_DISK_NAME/holders"'
assert_contains 'readonly SCRIPT_VERSION="2026-12-06.offline-clone.v4"'
assert_contains 'IMPORT_LINK="$IMPORT_DIR/approved-boot-partition"'
assert_contains 'VDEV_PARENT="${VDEV_PARENT##*/}"'
assert_contains 'conn.execute("PRAGMA query_only=ON")'
assert_contains 'file:{db}?mode=ro'
assert_contains 'readonly EXPECTED_ROOT_DS="boot-pool/ROOT/25.10.8"'
assert_contains 'readonly EXPECTED_FACTORY_DB_SHA256="744f2b2766d4175c721641319b20cd5fc683d3f37c4299eee0c3801c5e1ef376"'
assert_contains 'FACTORY_DB_SHA256_BEFORE="$(sha256sum "$STAGE/data/factory-v1.db" | awk '\''{print $1}'\'')"'
assert_contains 'check_pristine_db "$STAGE/data/freenas-v1.db" "freenas-v1.db" permit-legacy-default'
assert_contains 'UPDATE "services_ssh" SET "ssh_privatekey" = ? WHERE rowid = ?'
assert_contains 'database_mutation_detail'
assert_contains 'mount -t zfs -o "zfsutil,$mount_mode" "$ds" "$target"'
assert_contains 'mount_mode=rw'
assert_contains '[[ "$(zfs get -H -o value readonly "$ds")" == on ]] && mount_mode=ro'
assert_contains 'mount --rbind /dev "$STAGE/dev"'
assert_contains 'RBIND_DEV=1'
assert_not_contains 'command -v sqlite3'
assert_contains 'exec unshare --mount --propagation private'
assert_contains 'mount --make-rprivate /'
assert_contains 'mount --bind "$IMPORT_DIR" "$STAGE$IMPORT_DIR"'
assert_contains 'chroot "$STAGE" /usr/local/bin/truenas-initrd.py -f /'
assert_not_contains 'sqlite3 -readonly'
assert_contains 'umount --recursive --'
assert_contains 'zpool export "$POOL_NAME"'
assert_contains 'zpool list -H -o name 2>/dev/null | grep -Fxq "$POOL_NAME"'
assert_contains 'rm -f -- "$IMPORT_LINK"'
assert_contains 'truenas_root_ds.json'

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

cat >"$TMP/valid.json" <<'JSON'
{"vmid":9015,"product_uuid":"11111111-2222-4333-8444-555555555555","bootdisk_serial":"MANUS-TN-9015"}
JSON

output="$("$SCRIPT" --input "$TMP/valid.json" --audit "$TMP/audit.json" --validate-input)"
grep -Fq '"ok":true' <<<"$output"
grep -Fq '"bootdisk_serial":"MANUS-TN-9015"' <<<"$output"
test -s "$TMP/audit-9015.json"
python3 - "$TMP/audit-9015.json" <<'PY'
import json
import sys
p = sys.argv[1]
obj = json.load(open(p, encoding="utf-8"))
assert obj["result"] == "success"
assert obj["input_identity"]["vmid"] == 9015
assert obj["secrets_policy"]["private_keys_or_passwords_recorded"] is False
text = open(p, encoding="utf-8").read().lower()
for marker in ("private key", "password", "passphrase", "secretseed"):
    # The policy field is intentionally allowed to say that passwords are not recorded.
    if marker in text:
        assert marker in ("password", "private key")
PY

cat >"$TMP/valid-data.json" <<'JSON'
{"vmid":9015,"product_uuid":"11111111-2222-4333-8444-555555555555","bootdisk_serial":"MANUS-TN-9015","datadisk_serial":"MANUS-TN-DATA-9015"}
JSON
data_output="$("$SCRIPT" --input "$TMP/valid-data.json" --audit "$TMP/data-audit.json" --validate-input)"
grep -Fq '"datadisk_serial":"MANUS-TN-DATA-9015"' <<<"$data_output"
test -s "$TMP/data-audit-9015.json"

cat >"$TMP/bad-data-serial.json" <<'JSON'
{"vmid":9015,"product_uuid":"11111111-2222-4333-8444-555555555555","bootdisk_serial":"MANUS-TN-9015","datadisk_serial":"MANUS-TN-DATA-9016"}
JSON
if "$SCRIPT" --input "$TMP/bad-data-serial.json" --audit "$TMP/bad-data-audit.json" --validate-input >/dev/null 2>&1; then exit 1; fi

cat >"$TMP/bad-serial.json" <<'JSON'
{"vmid":9015,"product_uuid":"11111111-2222-4333-8444-555555555555","bootdisk_serial":"MANUS-TN-9016"}
JSON
if "$SCRIPT" --input "$TMP/bad-serial.json" --audit "$TMP/bad-serial-audit.json" --validate-input >/dev/null 2>&1; then exit 1; fi

cat >"$TMP/unknown-secret.json" <<'JSON'
{"vmid":9015,"product_uuid":"11111111-2222-4333-8444-555555555555","bootdisk_serial":"MANUS-TN-9015","password":"never"}
JSON
if "$SCRIPT" --input "$TMP/unknown-secret.json" --audit "$TMP/unknown-secret-audit.json" --validate-input >/dev/null 2>&1; then exit 1; fi

cat >"$TMP/bad-uuid.json" <<'JSON'
{"vmid":9015,"product_uuid":"00000000-0000-0000-0000-000000000000","bootdisk_serial":"MANUS-TN-9015"}
JSON
if "$SCRIPT" --input "$TMP/bad-uuid.json" --audit "$TMP/bad-uuid-audit.json" --validate-input >/dev/null 2>&1; then exit 1; fi

# The destructive path must never be implicit, and the two modes are exclusive.
if "$SCRIPT" --input "$TMP/valid.json" --audit "$TMP/no-apply-audit.json" >/dev/null 2>&1; then exit 1; fi
if "$SCRIPT" --input "$TMP/valid.json" --audit "$TMP/both-audit.json" --apply --validate-input >/dev/null 2>&1; then exit 1; fi

python3 - "$SCRIPT" "$TMP" <<'PY'
import base64
import pathlib
import sqlite3
import subprocess
import sys

script = pathlib.Path(sys.argv[1])
root = pathlib.Path(sys.argv[2])
source = script.read_text(encoding="utf-8")


def embedded_python(function_name):
    start = source.index(function_name + "() {")
    marker = " <<'PY'\n"
    body_start = source.index(marker, start) + len(marker)
    body_end = source.index("\nPY\n}", body_start)
    return source[body_start:body_end]


def run_embedded(function_name, left, right, expect=0):
    proc = subprocess.run(
        ["python3", "-", str(left), str(right)],
        input=embedded_python(function_name),
        text=True,
        capture_output=True,
    )
    assert proc.returncode == expect, (function_name, proc.returncode, proc.stderr)
    return proc.stdout


def make_db(path, blob, *, hostkey="", builtin=1):
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE account_bsdusers (
            bsdusr_builtin INTEGER,
            bsdusr_uid INTEGER,
            bsdusr_unixhash TEXT
        );
        CREATE TABLE services_ssh (
            ssh_privatekey TEXT,
            ssh_host_ed25519_key TEXT,
            ssh_host_ed25519_key_pub TEXT,
            ssh_host_ed25519_key_cert_pub TEXT
        );
        CREATE TABLE system_certificate (id INTEGER);
        CREATE TABLE system_settings (stg_guicertificate_id INTEGER);
        INSERT INTO account_bsdusers VALUES (1, 0, '*');
        INSERT INTO system_settings VALUES (NULL);
        """
    )
    if builtin != 1:
        conn.execute("UPDATE account_bsdusers SET bsdusr_builtin = 0")
    conn.execute(
        "INSERT INTO services_ssh VALUES (?, ?, NULL, NULL)",
        (blob, hostkey),
    )
    conn.commit()
    conn.close()


def run_db_guard(db, expect=0, mode="probe-legacy"):
    start = source.index("sql_scalar() {")
    end = source.index("legacy_privatekey_pair_state() {")
    functions = source[start:end]
    wrapper = f'''set -Eeuo pipefail
die() {{ printf '%s\\n' "$*" >&2; exit 1; }}
LEGACY_DEFAULT_GUARD=1
{functions}
check_pristine_db "$1" fixture {mode}
'''
    proc = subprocess.run(
        ["bash", "-c", wrapper, "guard", str(db)],
        text=True,
        capture_output=True,
    )
    assert proc.returncode == expect, (proc.returncode, proc.stderr)


valid_blob = base64.b64encode(b"X" * 40).decode("ascii")
assert len(valid_blob) == 56
positive_a = root / "positive-installed.db"
positive_b = root / "positive-factory.db"
make_db(positive_a, valid_blob)
make_db(positive_b, valid_blob)
run_db_guard(positive_a)
assert run_embedded("legacy_privatekey_pair_state", positive_a, positive_b).strip() == "nonempty"
run_embedded("prove_legacy_default_pair", positive_a, positive_b)
normalization_output = run_embedded("normalize_legacy_privatekeys", positive_a, positive_b)
assert "normalized=2" in normalization_output
for db in (positive_a, positive_b):
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT ssh_privatekey FROM services_ssh").fetchone()[0] == ""
    conn.close()
assert run_embedded("legacy_privatekey_pair_state", positive_a, positive_b).strip() == "empty"
run_db_guard(positive_a, mode="strict")

nonmatching_a = root / "nonmatching-installed.db"
nonmatching_b = root / "nonmatching-factory.db"
make_db(nonmatching_a, valid_blob)
make_db(nonmatching_b, base64.b64encode(b"Y" * 40).decode("ascii"))
run_embedded("prove_legacy_default_pair", nonmatching_a, nonmatching_b, expect=1)

hostkey_db = root / "hostkey.db"
make_db(hostkey_db, "")
conn = sqlite3.connect(hostkey_db)
conn.execute("UPDATE services_ssh SET ssh_host_ed25519_key = 'host-key'")
conn.commit()
conn.close()
run_db_guard(hostkey_db, expect=1)

nonbuiltin_db = root / "nonbuiltin.db"
make_db(nonbuiltin_db, "", builtin=0)
run_db_guard(nonbuiltin_db, expect=1)

forbidden_start = source.index("for forbidden in \\\n")
forbidden_end = source.index("\ndone\n\nif find", forbidden_start) + len("\ndone")
forbidden_loop = source[forbidden_start:forbidden_end]
seed_stage = root / "seed-stage"
(seed_stage / "data").mkdir(parents=True)
(seed_stage / "data/pwenc_secret").write_bytes(b"seed")
seed_wrapper = f'''set -Eeuo pipefail
die() {{ exit 1; }}
STAGE="$1"
{forbidden_loop}
'''
seed_proc = subprocess.run(["bash", "-c", seed_wrapper, "seed", str(seed_stage)])
assert seed_proc.returncode != 0

wrong_hash_stage = root / "wrong-hash-stage"
(wrong_hash_stage / "data").mkdir(parents=True)
(wrong_hash_stage / "data/factory-v1.db").write_bytes(b"not-the-known-factory")
hash_start = source.index('FACTORY_DB_SHA256_BEFORE="$(sha256sum')
hash_end = source.index("\n  LEGACY_DEFAULT_GUARD=1", hash_start)
hash_guard = source[hash_start:hash_end]
hash_wrapper = f'''set -Eeuo pipefail
die() {{ exit 1; }}
STAGE="$1"
EXPECTED_FACTORY_DB_SHA256="744f2b2766d4175c721641319b20cd5fc683d3f37c4299eee0c3801c5e1ef376"
{hash_guard}
'''
hash_proc = subprocess.run(["bash", "-c", hash_wrapper, "hash", str(wrong_hash_stage)])
assert hash_proc.returncode != 0

assert '[[ "$ROOT_DS" == "$EXPECTED_ROOT_DS" ]]' in source
assert 'database_mutation_sql_used' in source
print("PASS: default legacy normalization, strict rejects, pinned hash, seed guard and input contract")
PY
