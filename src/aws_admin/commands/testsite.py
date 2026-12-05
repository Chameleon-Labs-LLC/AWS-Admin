"""`aws-admin testsite`: an agent-managed test copy of an Amplify SSR app.

One separate Amplify app plus one separate database on the same RDS instance,
so a risky change can be proven on real Amplify before it reaches production.

Isolation is the point of every function here:

* The test app is a *different* Amplify app, so none of the source app's
  app-level env vars (production secrets) exist on it.
* Its ``DATABASE_URL`` names a separate database owned by a separate login
  role. Amplify builds run ``prisma migrate deploy``, so this is the only
  database a test build can ever migrate.
* It has no compute role, so its SSR runtime holds no AWS credentials.
* Every branch sits behind Amplify basic auth.

Secret values (role password, AUTH_SECRET, basic-auth and test-account
passwords) are generated here, kept only in the encrypted local vault, and
never returned in any output string. Outputs carry key names, statuses and
URLs only. Deployment-specific names come from ``[testsite]`` in config.toml.
"""
from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import http.cookiejar
import json
import os
import secrets as _secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

try:  # POSIX only; aws-admin runs in WSL
    import fcntl
except ImportError:  # pragma: no cover - native Windows
    fcntl = None  # type: ignore[assignment]

from .. import config, vault
from ..aws_client import amplify_client
from ..db import connection

# Cloudflare's published always-pass Turnstile test keys (public, documented at
# developers.cloudflare.com/turnstile/troubleshooting/testing/). Not secrets.
TURNSTILE_TEST_SITE_KEY = "1x00000000000000000000AA"
TURNSTILE_TEST_SECRET_KEY = "1x0000000000000000000000000000000AA"

ADMIN_EMAIL = "agent-admin@example.com"
USER_EMAIL = "agent-user@example.com"
BASIC_AUTH_USER = "agent"
SECRET_KEYS = ("db_password", "auth_secret", "basic_password",
               "admin_password", "user_password", "mfa_key", "admin_totp_secret")
APP_ENV_KEYS = ("AUTH_SECRET", "AUTH_TRUST_HOST", "DATABASE_URL",
                "MFA_ENCRYPTION_KEY", "NEXT_PUBLIC_TURNSTILE_SITE_KEY",
                "TURNSTILE_SECRET_KEY")

# Secrets with a required format; every other key is token_urlsafe(32).
# mfa_key: base64 of 32 bytes (the AES-256 key, MFA_ENCRYPTION_KEY).
# admin_totp_secret: unpadded base32 of 20 bytes (the test admin's TOTP secret).
_GENERATORS: dict[str, Callable[[], str]] = {
    "mfa_key": lambda: base64.b64encode(os.urandom(32)).decode(),
    "admin_totp_secret": lambda: base64.b32encode(os.urandom(20)).decode().rstrip("="),
}
BRANCH_ENV_KEYS = ("AUTH_URL", "NEXTAUTH_URL", "SITE_URL")


# --------------------------------------------------------------------------
# Settings, state and secrets
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class TestSiteSettings:
    """Names from the [testsite] table in config.toml."""
    app_name: str
    source_app: str
    db_name: str
    db_role: str


def settings() -> TestSiteSettings:
    """Read ``[testsite]`` from config.toml and refuse any overlap with production."""
    data = config.load_raw()
    try:
        ts = data["testsite"]
        out = TestSiteSettings(
            app_name=ts["app_name"],
            source_app=ts["source_app"],
            db_name=ts["db_name"],
            db_role=ts["db_role"],
        )
    except (KeyError, TypeError) as exc:
        raise config.ConfigError(f"config.toml needs a [testsite] table: missing {exc}") from exc
    _guard(out)
    return out


def _guard(ts: TestSiteSettings) -> None:
    """Refuse test-site names that overlap production or are not plain identifiers."""
    if ts.db_name.lower() == str(config.DB_NAME).lower():
        raise ValueError("testsite db_name equals the production database name; refusing.")
    if ts.db_role.lower() == config.DB_USER.lower():
        raise ValueError("testsite db_role equals the admin DB user; refusing.")
    configured = {name.lower() for name, _ in config.app_aliases()}
    if ts.app_name.lower() in configured:
        raise ValueError(
            f"testsite app_name '{ts.app_name}' is a configured production app; refusing.")
    for value in (ts.db_name, ts.db_role):
        if not value.replace("_", "").isalnum() or not value.islower():
            raise ValueError("testsite db_name/db_role must be lowercase [a-z0-9_].")


def _dir() -> Path:
    """Local state directory for the test site (inside AWS_ADMIN_HOME)."""
    return config.state_dir() / "testsite"


def _state_path() -> Path:
    """Path of the non-secret state file (app id, branch display names)."""
    return _dir() / "state.json"


def _secrets_path() -> Path:
    """Path of the encrypted secrets file."""
    return _dir() / "secrets.enc"


def _load_state() -> dict:
    """Read the non-secret state, or {} when none exists yet."""
    path = _state_path()
    if not path.exists():
        return {}
    return json.loads(path.read_text())


def _save_state(state: dict) -> None:
    """Write the non-secret state with owner-only permissions."""
    _dir().mkdir(parents=True, exist_ok=True)
    os.chmod(_dir(), 0o700)
    vault._write_private(_state_path(), json.dumps(state, indent=2, sort_keys=True).encode())


@contextlib.contextmanager
def _secrets_lock():
    """Exclusive lock around a secrets read-generate-write, so two commands
    upgrading the same vault cannot each invent different values. Waits for the
    holder (the critical section is a few milliseconds)."""
    _dir().mkdir(parents=True, exist_ok=True)
    fd = os.open(_secrets_path().with_name("secrets.enc.lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)  # closing the descriptor releases the flock


def _load_secrets(create: bool = False) -> dict:
    """Decrypt the test-site secrets, generating any that are missing.

    Anything missing is generated under a lock after re-reading the file, so a
    concurrent writer's values are kept, never overwritten.
    """
    path = _secrets_path()
    if path.exists():
        data = vault.decrypt(path.read_bytes())
        if all(data.get(k) for k in SECRET_KEYS):
            return data
    elif not create:
        raise FileNotFoundError("No testsite secrets yet. Run `aws-admin testsite up` first.")
    with _secrets_lock():
        data = vault.decrypt(path.read_bytes()) if path.exists() else {}
        changed = False
        for key in SECRET_KEYS:
            if not data.get(key):
                data[key] = _GENERATORS.get(key, lambda: _secrets.token_urlsafe(32))()
                changed = True
        if changed:
            vault._write_private(path, vault.encrypt(data))
    return data


# --------------------------------------------------------------------------
# MFA
# --------------------------------------------------------------------------

def mfa_box(key: bytes, user_id: str, secret: bytes, iv: bytes | None = None) -> bytes:
    """Encrypt a TOTP secret the way ChameleonLabs stores it in users."mfaSecretEnc".

    Layout: 0x01 || iv(12) || ciphertext || tag(16), AES-256-GCM, associated data
    ``chameleonlabs:mfa:<userId>``. ``iv`` is for tests; leave it None otherwise.
    """
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    if len(key) != 32:
        raise ValueError("MFA key must be 32 bytes")
    if iv is not None and len(iv) != 12:
        raise ValueError("MFA iv must be 12 bytes")
    iv = iv if iv is not None else os.urandom(12)
    aad = f"chameleonlabs:mfa:{user_id}".encode()
    return b"\x01" + iv + AESGCM(key).encrypt(iv, secret, aad)


# --------------------------------------------------------------------------
# Database
# --------------------------------------------------------------------------

def scram_sha256_verifier(password: str, salt: bytes | None = None,
                          iterations: int = 4096) -> str:
    """Client-side SCRAM-SHA-256 verifier, so the plaintext password never
    reaches the server (or any server-side statement log)."""
    salt = salt or os.urandom(16)
    salted = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations)
    client_key = hmac.new(salted, b"Client Key", hashlib.sha256).digest()
    stored_key = hashlib.sha256(client_key).digest()
    server_key = hmac.new(salted, b"Server Key", hashlib.sha256).digest()
    b64 = lambda b: base64.b64encode(b).decode()  # noqa: E731
    return f"SCRAM-SHA-256${iterations}:{b64(salt)}${b64(stored_key)}:{b64(server_key)}"


ROLE_MARKER = "managed by aws-admin testsite"
DB_MARKER = ROLE_MARKER


class CheckFailed(RuntimeError):
    """A build or smoke check failed; the message is the full (value-free) report."""


def _rows(cur, query, params=None):
    """Execute a query and return every row."""
    cur.execute(query, params)
    return cur.fetchall()


def _db_preflight(ts: TestSiteSettings, cur, _connect=None,
                  check_isolation: bool = True) -> tuple[bool, bool]:
    """Decide, before any mutation, whether the role and database are ours.

    Returns (role_exists, db_exists). Refuses when:
    * the role exists but lacks ROLE_MARKER, or is superuser/createrole/createdb;
    * the database exists but is not owned by the managed role, that role is
      not marked, or the database itself lacks DB_MARKER (a database is never
      adopted, altered or dropped on name or ownership alone);
    * check_isolation and an existing role fails the isolation check. Teardown
      skips this so a failed check never blocks removing verified resources.
    """
    role_rows = _rows(cur, """
        SELECT shobj_description(r.oid, 'pg_authid'),
               r.rolsuper OR r.rolcreaterole OR r.rolcreatedb
        FROM pg_roles r WHERE r.rolname = %s
    """, (ts.db_role,))
    db_rows = _rows(cur, """
        SELECT pg_get_userbyid(d.datdba), shobj_description(d.oid, 'pg_database')
        FROM pg_database d WHERE d.datname = %s
    """, (ts.db_name,))
    role_exists, db_exists = bool(role_rows), bool(db_rows)
    if role_exists:
        comment, powerful = role_rows[0]
        if powerful or comment != ROLE_MARKER:
            raise ValueError(
                f"role {ts.db_role} exists but was not created by aws-admin testsite "
                f"(no marker, or it is privileged); refusing to modify it. Pick another db_role.")
    if db_exists:
        owner, db_comment = db_rows[0]
        if owner != ts.db_role or not role_exists:
            raise ValueError(
                f"database {ts.db_name} exists but is not owned by the managed role "
                f"{ts.db_role}; it was not created by aws-admin testsite. Refusing to adopt, "
                f"alter or drop it.")
        if db_comment != DB_MARKER:
            raise ValueError(
                f"database {ts.db_name} has no aws-admin testsite marker; refusing to adopt, "
                f"alter or drop it. It was not created by this tool.")
    if role_exists and check_isolation:
        isolation_check(ts, cur, _connect=_connect)
    return role_exists, db_exists


def ensure_database(ts: TestSiteSettings, secrets: dict, _connect=None) -> list[str]:
    """Create/refresh the test role and database. Idempotent."""
    from psycopg import sql

    conn = (_connect or connection.connect)(read_only=False)
    conn.autocommit = True  # CREATE DATABASE cannot run inside a transaction
    lines = []
    try:
        cur = conn.cursor()
        role, db = sql.Identifier(ts.db_role), sql.Identifier(ts.db_name)
        verifier = sql.Literal(scram_sha256_verifier(secrets["db_password"]))
        role_exists, db_exists = _db_preflight(ts, cur, _connect=_connect)  # before any mutation
        if role_exists:
            # No NOSUPERUSER here: RDS's admin cannot alter that attribute, and
            # _db_preflight has already refused any superuser role.
            cur.execute(sql.SQL("ALTER ROLE {} WITH LOGIN NOCREATEDB NOCREATEROLE "
                                "PASSWORD {}").format(role, verifier))
            lines.append(f"role {ts.db_role}: password refreshed")
        else:
            cur.execute(sql.SQL("CREATE ROLE {} WITH LOGIN NOSUPERUSER NOCREATEDB "
                                "NOCREATEROLE NOINHERIT PASSWORD {}").format(role, verifier))
            lines.append(f"role {ts.db_role}: created")
        cur.execute(sql.SQL("COMMENT ON ROLE {} IS {}").format(role, sql.Literal(ROLE_MARKER)))
        # The admin user must be able to SET ROLE to make it the database owner.
        cur.execute(sql.SQL("GRANT {} TO CURRENT_USER").format(role))
        if db_exists:
            lines.append(f"database {ts.db_name}: exists")
        else:
            cur.execute(sql.SQL("CREATE DATABASE {} OWNER {}").format(db, role))
            lines.append(f"database {ts.db_name}: created")
        cur.execute(sql.SQL("COMMENT ON DATABASE {} IS {}").format(db, sql.Literal(DB_MARKER)))
        cur.execute(sql.SQL("REVOKE CONNECT, TEMPORARY ON DATABASE {} FROM PUBLIC").format(db))
        cur.execute(sql.SQL("GRANT CONNECT, TEMPORARY ON DATABASE {} TO {}").format(db, role))
        lines.append(isolation_check(ts, cur, _connect=_connect))
    finally:
        conn.close()
    return lines


_OBJECT_PRIVILEGES_SQL = """
    SELECT
      (SELECT count(*) FROM pg_class c
         JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f', 'S')
          AND n.nspname NOT IN ('pg_catalog', 'information_schema')
          AND n.nspname NOT LIKE 'pg_toast%%'
          AND CASE WHEN c.relkind = 'S'
                THEN has_sequence_privilege(%s, c.oid, 'USAGE, SELECT, UPDATE')
                ELSE has_table_privilege(%s, c.oid,
                       'SELECT, INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER')
                     OR has_any_column_privilege(%s, c.oid, 'SELECT, INSERT, UPDATE, REFERENCES')
              END),
      (SELECT count(*) FROM pg_namespace n
        WHERE n.nspname NOT LIKE 'pg_%%' AND n.nspname <> 'information_schema'
          AND has_schema_privilege(%s, n.oid, 'CREATE'))
"""


def isolation_check(ts: TestSiteSettings, cur, _connect=None) -> str:
    """Fail unless the test role can reach no object outside its own database.

    Checks, effective through PUBLIC grants and role membership:
    * role memberships (pg_has_role MEMBER, transitive; also covers roles it
      could only SET ROLE into, which NOINHERIT would hide);
    * in every other database on the instance that accepts connections and
      the role can CONNECT to (templates such as template1 included): any
      privilege on a table, view, materialized view, foreign table or sequence
      (including column-level grants), and CREATE on any schema.
    Not covered: function EXECUTE (Postgres grants it to PUBLIC by default),
    large objects, and foreign servers.
    Bare CONNECT/TEMP (Postgres grants those to PUBLIC by default) is reported
    by name, not failed: with no object privileges and no CREATE it exposes
    only catalog metadata. Removing it means revoking PUBLIC's CONNECT on the
    production databases, which is a production change for a human to make.
    """
    rows = _rows(cur, """
        SELECT
          (SELECT count(*) FROM pg_roles r
            WHERE r.rolname NOT IN (%s, 'pg_database_owner')
              AND pg_has_role(%s, r.oid, 'MEMBER')),
          ARRAY(SELECT d.datname FROM pg_database d
                 WHERE d.datallowconn AND d.datname <> %s
                   AND has_database_privilege(%s, d.datname, 'CONNECT')
                 ORDER BY 1)
    """, (ts.db_role, ts.db_role, ts.db_name, ts.db_role))
    memberships, reachable = rows[0] if rows else (0, [])
    reachable = list(reachable or [])
    problems = [f"member of {memberships} other role(s)"] if memberships else []
    for dbname in reachable:
        conn = (_connect or connection.connect)(read_only=True, dbname=dbname)
        try:
            counts = _rows(conn.cursor(), _OBJECT_PRIVILEGES_SQL, (ts.db_role,) * 4)
        finally:
            conn.close()
        tables, schemas = counts[0] if counts else (0, 0)
        if tables or schemas:
            problems.append(f"{dbname}: privileges on {tables} relation(s), "
                            f"CREATE on {schemas} schema(s)")
    if problems:
        raise ValueError(f"isolation check FAILED: role {ts.db_role}: " + "; ".join(problems)
                         + ". Fix before using the test site.")
    return (f"isolation: role {ts.db_role} has no role memberships, and no object privilege "
            f"or schema CREATE in the {len(reachable)} other database(s) it can CONNECT to "
            f"through PUBLIC ({', '.join(reachable) or 'none'})")


def database_url(ts: TestSiteSettings, secrets: dict) -> str:
    """The test DATABASE_URL (contains the role password; never print it)."""
    pw = urllib.parse.quote(secrets["db_password"], safe="")
    return (f"postgresql://{ts.db_role}:{pw}@{config.DB_HOST}:{config.DB_PORT}/"
            f"{ts.db_name}?sslmode=require&connection_limit=2")


def drop_database(ts: TestSiteSettings, _connect=None) -> list[str]:
    """Drop the test database and role, after verifying this tool owns both."""
    import psycopg
    from psycopg import sql

    conn = (_connect or connection.connect)(read_only=False)
    conn.autocommit = True
    try:
        cur = conn.cursor()
        # Never drop a database or role this tool did not make. Isolation is not
        # required here: a failed isolation check must not block removing our own role.
        _db_preflight(ts, cur, check_isolation=False)
        cur.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)")
                    .format(sql.Identifier(ts.db_name)))
        try:
            cur.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(ts.db_role)))
        except psycopg.Error as exc:
            raise ValueError(
                f"database {ts.db_name} was dropped, but DROP ROLE {ts.db_role} failed "
                f"({type(exc).__name__}). The role still owns or holds privileges on "
                f"something in another database, possibly one it can no longer CONNECT "
                f"to. As the admin user, run `DROP OWNED BY {ts.db_role};` in every "
                f"database on the instance (`SELECT datname FROM pg_database WHERE "
                f"datallowconn`), then run `aws-admin testsite down --yes` again.") from exc
    finally:
        conn.close()
    return [f"database {ts.db_name}: dropped", f"role {ts.db_role}: dropped"]


def seed(ts: TestSiteSettings | None = None, _connect=None) -> str:
    """Upsert one admin and one non-admin email/password account in the test DB.

    When the ``users`` table has the MFA columns, also enrol the admin with the
    vault's test-only TOTP secret (encrypted under ``mfa_key``) and clear MFA
    for the non-admin so an e2e run that enrols it can repeat. Without the
    columns (a database not yet migrated) MFA is skipped. The app only decrypts
    the secret if it has ``MFA_ENCRYPTION_KEY``: run ``testsite up`` once after
    this change lands to push it, then redeploy any already-deployed branch
    (``testsite deploy <branch>``) before the app sees it.
    """
    import bcrypt
    import psycopg

    ts = ts or settings()
    s = _load_secrets()
    connect = _connect or psycopg.connect
    conn = connect(host=config.DB_HOST, port=config.DB_PORT, dbname=ts.db_name,
                   user=ts.db_role, password=s["db_password"], sslmode=config.DB_SSLMODE)
    try:
        cur = conn.cursor()
        for uid, email, pw_key, is_admin in (
            ("agent-test-admin", ADMIN_EMAIL, "admin_password", True),
            ("agent-test-user", USER_EMAIL, "user_password", False),
        ):
            pw_hash = bcrypt.hashpw(s[pw_key].encode(), bcrypt.gensalt(rounds=10)).decode()
            cur.execute(
                'INSERT INTO users (id, email, name, "passwordHash", "emailVerified", '
                '"isAdmin", "ageAttestedAt", "updatedAt") '
                "VALUES (%s, %s, %s, %s, now(), %s, now(), now()) "
                'ON CONFLICT (email) DO UPDATE SET "passwordHash" = EXCLUDED."passwordHash", '
                '"emailVerified" = now(), "isAdmin" = EXCLUDED."isAdmin", '
                '"passwordChangedAt" = NULL, "updatedAt" = now()',
                (uid, email, "Agent test " + ("admin" if is_admin else "user"),
                 pw_hash, is_admin),
            )
        cur.execute("SELECT 1 FROM information_schema.columns "
                    "WHERE table_name = 'users' AND column_name = 'mfaSecretEnc' "
                    "AND table_schema = current_schema()")
        has_column = cur.fetchone() is not None
        cur.execute("SELECT 1 FROM information_schema.tables "
                    "WHERE table_name = 'mfa_recovery_codes' "
                    "AND table_schema = current_schema()")
        has_mfa = has_column and cur.fetchone() is not None
        if has_mfa:
            ids = {}
            for email in (ADMIN_EMAIL, USER_EMAIL):
                cur.execute("SELECT id FROM users WHERE email = %s", (email,))
                ids[email] = cur.fetchone()[0]
            box = mfa_box(base64.b64decode(s["mfa_key"]), ids[ADMIN_EMAIL],
                          base64.b32decode(_pad_b32(s["admin_totp_secret"])))
            cur.execute(
                'UPDATE users SET "mfaSecretEnc" = %s, "mfaEnabledAt" = now(), '
                '"mfaLastStep" = NULL, "mfaFailedCount" = 0, "mfaWindowStart" = NULL, '
                '"mfaWindowCount" = 0 WHERE id = %s', (box, ids[ADMIN_EMAIL]))
            cur.execute(
                'UPDATE users SET "mfaSecretEnc" = NULL, "mfaEnabledAt" = NULL, '
                '"mfaLastStep" = NULL, "mfaFailedCount" = 0, "mfaWindowStart" = NULL, '
                '"mfaWindowCount" = 0 WHERE id = %s', (ids[USER_EMAIL],))
            for email in (ADMIN_EMAIL, USER_EMAIL):
                cur.execute('DELETE FROM mfa_recovery_codes WHERE "userId" = %s',
                            (ids[email],))
        conn.commit()
    finally:
        conn.close()
    mfa = ("; admin enrolled in MFA" if has_mfa
           else "; MFA columns not present; admin not enrolled")
    return f"seeded test accounts: {ADMIN_EMAIL} (admin), {USER_EMAIL} (non-admin){mfa}"


def _pad_b32(value: str) -> str:
    return value + "=" * (-len(value) % 8)


# --------------------------------------------------------------------------
# Amplify
# --------------------------------------------------------------------------

def _find_app(client, name: str) -> dict | None:
    """Return the Amplify app with this exact name, or None (follows pagination)."""
    token = None
    while True:
        kwargs = {"maxResults": 100}
        if token:
            kwargs["nextToken"] = token
        resp = client.list_apps(**kwargs)
        for app in resp.get("apps", []):
            if app.get("name") == name:
                return app
        token = resp.get("nextToken")
        if not token:
            return None


MANAGED_TAG_KEY, MANAGED_TAG_VALUE = "managed-by", "aws-admin-testsite"


def _assert_app_is_ours(app: dict, allow_recorded: bool = True) -> None:
    """Refuse to update or delete an app this tool did not create.

    Ours = tagged managed-by=aws-admin-testsite, or (only when allow_recorded,
    i.e. in `up`, which then tags it) the app id recorded in the local state
    when this tool created it. A configured production app id is refused
    either way, even if it was renamed to the test name in AWS.
    """
    app_id = app["appId"]
    if app_id in {ref.app_id for ref in config.known_apps()}:
        raise ValueError(f"app {app_id} is a configured production app; refusing.")
    tagged = (app.get("tags") or {}).get(MANAGED_TAG_KEY) == MANAGED_TAG_VALUE
    if not tagged and not (allow_recorded and app_id == _load_state().get("app_id")):
        raise ValueError(
            f"app '{app.get('name')}' ({app_id}) was not created by aws-admin testsite "
            f"(no {MANAGED_TAG_KEY} tag); refusing to modify or delete it.")


def _list_branches(client, app_id: str) -> list[dict]:
    """Every branch of an Amplify app (follows pagination)."""
    out, token = [], None
    while True:
        kwargs = {"appId": app_id, "maxResults": 50}
        if token:
            kwargs["nextToken"] = token
        resp = client.list_branches(**kwargs)
        out.extend(resp.get("branches", []))
        token = resp.get("nextToken")
        if not token:
            return out


def _assert_no_compute_roles(client, app_id: str) -> None:
    """The test site must hold no AWS credentials at runtime: no app-level and
    no branch-level compute role."""
    if client.get_app(appId=app_id)["app"].get("computeRoleArn"):
        raise ValueError("test app has a compute role attached; refusing (it must have none).")
    with_role = [b["branchName"] for b in _list_branches(client, app_id)
                 if b.get("computeRoleArn")]
    if with_role:
        raise ValueError(f"test branch(es) {', '.join(with_role)} have a compute role "
                         f"attached; refusing (the test site must have none).")


def _app_env(ts: TestSiteSettings, s: dict) -> dict:
    """App-level env vars for the test app: generated or public test values only."""
    return {
        "AUTH_SECRET": s["auth_secret"],
        "AUTH_TRUST_HOST": "true",
        "DATABASE_URL": database_url(ts, s),
        "MFA_ENCRYPTION_KEY": s["mfa_key"],
        "NEXT_PUBLIC_TURNSTILE_SITE_KEY": TURNSTILE_TEST_SITE_KEY,
        "TURNSTILE_SECRET_KEY": TURNSTILE_TEST_SECRET_KEY,
    }


def _origin(app_id: str, display_name: str) -> str:
    """The https origin Amplify serves a branch on."""
    return f"https://{display_name}.{app_id}.amplifyapp.com"


def ensure_app(ts: TestSiteSettings, s: dict, github_token: str | None = None,
               client=None) -> tuple[str, list[str]]:
    """Create the test app, or update it after verifying this tool owns it."""
    client = client or amplify_client()
    source = client.get_app(appId=config.resolve_app(ts.source_app).app_id)["app"]
    fields = dict(
        name=ts.app_name,
        platform="WEB_COMPUTE",
        iamServiceRoleArn=source["iamServiceRoleArn"],
        environmentVariables=_app_env(ts, s),
        enableBranchAutoBuild=False,
        enableAutoBranchCreation=False,
        enableBranchAutoDeletion=False,
        enableBasicAuth=False,  # set per branch instead
    )
    existing = _find_app(client, ts.app_name)
    if existing:
        _assert_app_is_ours(existing)  # before any mutation
        app_id = existing["appId"]
        # update_app is a PUT: send every field we own; computeRoleArn stays unset on purpose.
        client.update_app(appId=app_id, **fields)
        if (existing.get("tags") or {}).get(MANAGED_TAG_KEY) != MANAGED_TAG_VALUE:
            client.tag_resource(resourceArn=existing["appArn"],
                                tags={MANAGED_TAG_KEY: MANAGED_TAG_VALUE})
        action = "updated"
    else:
        if not github_token:
            raise ValueError("Creating the test app needs a GitHub token on stdin "
                             "(--github-token-stdin).")
        app_id = client.create_app(repository=source["repository"], accessToken=github_token,
                                   tags={MANAGED_TAG_KEY: MANAGED_TAG_VALUE},
                                   **fields)["app"]["appId"]
        action = "created"
    _assert_no_compute_roles(client, app_id)
    state = _load_state()
    state["app_id"] = app_id
    _save_state(state)
    keys = ", ".join(sorted(fields["environmentVariables"]))
    return app_id, [f"app {ts.app_name} ({app_id}): {action}; no compute role",
                    f"app env keys: {keys}"]


def up(github_token: str | None = None, client=None, _connect=None) -> str:
    """Create or refresh the test role, database and Amplify app. Idempotent.

    Run once after the MFA seeding change lands: it pushes MFA_ENCRYPTION_KEY
    to the app env (the vault gains the key on first load). An already-deployed
    branch must then be redeployed (``testsite deploy <branch>``) before the app
    sees it.
    """
    ts = settings()
    s = _load_secrets(create=True)
    lines = ensure_database(ts, s, _connect=_connect)
    _, app_lines = ensure_app(ts, s, github_token=github_token, client=client)
    return "\n".join(lines + app_lines)


def _app_id() -> str:
    """The test app id recorded by `up`."""
    app_id = _load_state().get("app_id")
    if not app_id:
        raise FileNotFoundError("No test app recorded. Run `aws-admin testsite up` first.")
    return app_id


def branch(name: str, client=None) -> str:
    """Connect (or refresh) a branch: no auto-build, basic auth, per-branch URLs."""
    client = client or amplify_client()
    s = _load_secrets()
    app_id = _app_id()
    _assert_app_is_ours(client.get_app(appId=app_id)["app"], allow_recorded=False)
    _assert_no_compute_roles(client, app_id)
    creds = base64.b64encode(f"{BASIC_AUTH_USER}:{s['basic_password']}".encode()).decode()
    display = name.replace("/", "-")
    common = dict(framework="Next.js - SSR", stage="DEVELOPMENT", enableAutoBuild=False,
                  enableBasicAuth=True, basicAuthCredentials=creds,
                  enablePullRequestPreview=False)

    def env_for(display_name):
        """Branch-level env vars for a branch served at `display_name`."""
        origin = _origin(app_id, display_name)
        return {"AUTH_URL": origin, "NEXTAUTH_URL": origin, "SITE_URL": origin}

    try:
        current = client.get_branch(appId=app_id, branchName=name)["branch"]
        display = current.get("displayName") or display
        client.update_branch(appId=app_id, branchName=name,
                             environmentVariables=env_for(display), **common)
        action = "updated"
    except client.exceptions.NotFoundException:
        created = client.create_branch(appId=app_id, branchName=name,
                                       environmentVariables=env_for(display), **common)["branch"]
        if created.get("displayName") and created["displayName"] != display:
            display = created["displayName"]
            client.update_branch(appId=app_id, branchName=name,
                                 environmentVariables=env_for(display), **common)
        action = "created"
    state = _load_state()
    state.setdefault("branches", {})[name] = display
    _save_state(state)
    return (f"branch {name}: {action}; basic auth on; auto-build off\n"
            f"url: {_origin(app_id, display)}")


def deploy(name: str, wait: bool = True, client=None, timeout_s: int = 1800,
           poll_s: int = 20, _sleep=time.sleep) -> str:
    """Start a RELEASE build of a branch and, by default, wait for its result."""
    client = client or amplify_client()
    app_id = _app_id()
    _assert_app_is_ours(client.get_app(appId=app_id)["app"], allow_recorded=False)
    _assert_no_compute_roles(client, app_id)
    job = client.start_job(appId=app_id, branchName=name, jobType="RELEASE")["jobSummary"]
    job_id = job["jobId"]
    if not wait:
        return f"job {job_id} started on {name}"
    deadline = time.monotonic() + timeout_s
    status = job.get("status", "PENDING")
    while status in ("CREATED", "PENDING", "PROVISIONING", "RUNNING", "CANCELLING"):
        if time.monotonic() > deadline:
            raise CheckFailed(f"job {job_id} on {name}: still {status} after {timeout_s}s")
        _sleep(poll_s)
        status = client.get_job(appId=app_id, branchName=name,
                                jobId=job_id)["job"]["summary"]["status"]
    display = _load_state().get("branches", {}).get(name, name.replace("/", "-"))
    report = f"job {job_id} on {name}: {status}\nurl: {_origin(app_id, display)}"
    if status != "SUCCEED":
        raise CheckFailed(report)
    return report


def status(client=None, _connect=None) -> str:
    """Summarize the app, branches, last jobs, database and isolation check."""
    ts = settings()
    state = _load_state()
    if not state.get("app_id"):
        return "test site: not provisioned (run `aws-admin testsite up`)"
    client = client or amplify_client()
    app_id = state["app_id"]
    app = client.get_app(appId=app_id)["app"]
    lines = [f"app {app.get('name')} ({app_id}); compute role: "
             f"{'SET (unexpected)' if app.get('computeRoleArn') else 'none'}",
             "app env keys: " + ", ".join(sorted(app.get("environmentVariables", {})))]
    branch_roles = {b["branchName"]: b.get("computeRoleArn")
                    for b in _list_branches(client, app_id)}
    for name, display in sorted(state.get("branches", {}).items()):
        if branch_roles.get(name):
            lines.append(f"branch {name}: COMPUTE ROLE SET (unexpected)")
        jobs = client.list_jobs(appId=app_id, branchName=name, maxResults=1).get("jobSummaries", [])
        last = jobs[0]["status"] if jobs else "never built"
        lines.append(f"branch {name}: last job {last}; {_origin(app_id, display)}")
    conn = (_connect or connection.connect)(read_only=True)
    try:
        cur = conn.cursor()
        exists = bool(_rows(cur, "SELECT 1 FROM pg_database WHERE datname = %s", (ts.db_name,)))
        lines.append(f"database {ts.db_name}: {'exists' if exists else 'MISSING'}")
        if _rows(cur, "SELECT 1 FROM pg_roles WHERE rolname = %s", (ts.db_role,)):
            lines.append(isolation_check(ts, cur, _connect=_connect))
        else:
            advice = (f"The database still exists, so `up` will refuse it: check who owns "
                      f"{ts.db_name} first." if exists
                      else "Run `aws-admin testsite up` to recreate the role and database.")
            lines.append(f"role {ts.db_role}: MISSING. {advice}")
    finally:
        conn.close()
    return "\n".join(lines)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Opener handler that surfaces redirects instead of following them."""
    def redirect_request(self, *args, **kwargs):
        """Do not follow redirects; the caller inspects the 3xx itself."""
        return None


def _http(opener, url, auth=None, data=None):
    """One request; returns (status, headers, body) and never raises on HTTP errors."""
    req = urllib.request.Request(url, data=data)
    if auth:
        req.add_header("Authorization", f"Basic {auth}")
    try:
        with opener.open(req, timeout=60) as resp:
            return resp.status, resp.headers, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers, b""


def _foreign_cookie_domain(headers, host: str | None) -> str | None:
    """The Domain= of a session-token Set-Cookie that `host` cannot accept, if any."""
    if not headers or not host:
        return None
    get_all = getattr(headers, "get_all", None)
    cookies = get_all("Set-Cookie") or [] if get_all else []
    for c in cookies:
        if "session-token" not in c:
            continue
        for part in c.split(";"):
            k, _, v = part.strip().partition("=")
            if k.lower() == "domain":
                d = v.strip().lstrip(".").lower()
                if d and not (host == d or host.endswith("." + d)):
                    return "." + d
    return None


def smoke(name: str, _opener_factory=None) -> str:
    """Read-only checks on a deployed branch. Prints statuses only, never credentials."""
    s = _load_secrets()
    app_id = _app_id()
    display = _load_state().get("branches", {}).get(name, name.replace("/", "-"))
    base = _origin(app_id, display)
    auth = base64.b64encode(f"{BASIC_AUTH_USER}:{s['basic_password']}".encode()).decode()
    jar = http.cookiejar.CookieJar()
    factory = _opener_factory or (lambda: urllib.request.build_opener(
        _NoRedirect, urllib.request.HTTPCookieProcessor(jar)))
    opener = factory()
    results = []

    def check(label, ok, detail):
        """Record one PASS/FAIL result."""
        results.append((ok, f"{'PASS' if ok else 'FAIL'}  {label}: {detail}"))

    def skip(label, reason):
        """Record a check that cannot run on this host, with the reason."""
        results.append((True, f"SKIP  {label}: {reason}"))

    code, _, _ = _http(opener, base + "/")
    check("anonymous GET / blocked by basic auth", code == 401, code)
    for path in ("/", "/products", "/auth/signin"):
        code, _, _ = _http(opener, base + path, auth)
        check(f"GET {path}", code == 200, code)
    code, headers, _ = _http(opener, base + "/admin", auth)
    loc = (headers or {}).get("Location", "") if headers else ""
    check("signed-out GET /admin redirects to sign-in",
          300 <= code < 400 and ("signin" in loc or "/dashboard" in loc),
          f"{code} -> {urllib.parse.urlparse(loc).path}")

    # Signed in as the non-admin test account: /admin must still be refused.
    code, _, body = _http(opener, base + "/api/auth/csrf", auth)
    csrf = json.loads(body or b"{}").get("csrfToken") if code == 200 else None
    if csrf:
        form = urllib.parse.urlencode({"csrfToken": csrf, "email": USER_EMAIL,
                                       "password": s["user_password"],
                                       "callbackUrl": base + "/"}).encode()
        code, headers, _ = _http(opener, base + "/api/auth/callback/credentials", auth, form)
        signed_in = any("session-token" in c.name for c in jar)
        foreign = _foreign_cookie_domain(headers, urllib.parse.urlparse(base).hostname)
        if not signed_in and foreign:
            skip("signed-in checks",
                 f"the app pins its session cookie to Domain={foreign}, which this host "
                 f"cannot hold (configurable cookie domain needed; see agent-test-site.md)")
        else:
            check("non-admin sign-in", signed_in,
                  f"{code}, session cookie {'set' if signed_in else 'missing'}")
        if signed_in:
            code, headers, _ = _http(opener, base + "/admin", auth)
            loc = headers.get("Location", "") if headers else ""
            check("signed-in non-admin GET /admin refused",
                  code in (401, 403, 404) or (300 <= code < 400 and "/admin" not in
                                              urllib.parse.urlparse(loc).path),
                  f"{code} -> {urllib.parse.urlparse(loc).path}")
    else:
        check("csrf token", False, code)

    passed = sum(1 for ok, _ in results if ok)
    report = "\n".join([line for _, line in results] + [f"{passed}/{len(results)} passed"])
    if passed != len(results):
        raise CheckFailed(report)
    return report


def exec_with_db(argv: list[str], _run=None) -> int:
    """Run a command with the test DATABASE_URL in its environment only.

    For schema work such as `npx prisma db push`. The URL is never printed or
    placed on the command line; the child's own output is passed through, so
    only run commands that do not echo their environment.
    """
    import subprocess

    if not argv:
        raise ValueError("usage: aws-admin testsite exec -- <command> [args...]")
    ts = settings()
    s = _load_secrets()
    env = dict(os.environ, DATABASE_URL=database_url(ts, s))
    run = _run or subprocess.run
    return run(argv, env=env).returncode


def creds_to_file(path: str) -> str:
    """Write the basic-auth, test-account and admin TOTP-secret credentials to a
    0600 file for a human.

    Prints only the path, never the values.
    """
    s = _load_secrets()
    app_id = _app_id()
    branches = _load_state().get("branches", {})
    lines = ["# ChameleonLabs test site credentials (test-only; never production)",
             f"basic_auth_user={BASIC_AUTH_USER}",
             f"basic_auth_password={s['basic_password']}",
             f"admin_email={ADMIN_EMAIL}", f"admin_password={s['admin_password']}",
             f"user_email={USER_EMAIL}", f"user_password={s['user_password']}",
             f"admin_totp_secret={s['admin_totp_secret']}"]
    lines += [f"url_{n}={_origin(app_id, d)}" for n, d in sorted(branches.items())]
    target = Path(path).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    vault._write_private(target, ("\n".join(lines) + "\n").encode())
    return f"wrote test-site credentials to {target} (mode 0600)"


def down(yes: bool = False, client=None, _connect=None) -> str:
    """Delete the test app, database and role (ownership verified first) and local state."""
    if not yes:
        raise ValueError("`testsite down` deletes the test app and test database; pass --yes.")
    ts = settings()
    client = client or amplify_client()
    lines = []
    app = _find_app(client, ts.app_name)
    if app:
        _assert_app_is_ours(app)
        client.delete_app(appId=app["appId"])
        lines.append(f"app {ts.app_name} ({app['appId']}): deleted")
    else:
        lines.append(f"app {ts.app_name}: not found")
    lines += drop_database(ts, _connect=_connect)
    for p in (_state_path(), _secrets_path()):
        if p.exists():
            p.unlink()
    lines.append("local test-site state and secrets: removed")
    return "\n".join(lines)
