from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlparse


def extract_page_name_from_url(url: str) -> str:
    parsed = urlparse((url or "").strip())
    segments = [part for part in parsed.path.split("/") if part]
    if not segments:
        return ""
    return segments[-1].strip().lower()


def _val(name: str, secrets: Mapping[str, Any] | None = None, default: str | None = None) -> str | None:
    if secrets is not None and name in secrets:
        value = secrets.get(name)
        if value is not None:
            s = str(value).strip()
            if s:
                return s
    env_value = os.environ.get(name)
    if env_value is not None and str(env_value).strip():
        return str(env_value).strip()
    return default


def _validate_identifier(name: str, value: str | None) -> str:
    if not value or not re.match(r"^[A-Za-z0-9_]+$", value):
        raise ValueError(f"Invalid {name}: {value!r}. Use letters, numbers, and underscores only.")
    return value


def _validate_object_path(name: str, value: str | None) -> str:
    if not value or not re.match(r"^[A-Za-z0-9_.]+$", value):
        raise ValueError(f"Invalid {name}: {value!r}. Use DB.SCHEMA.TABLE style path.")
    return value


def _load_private_key_der(
    key_pem: str | None,
    key_path: str | None,
    key_passphrase: str | None,
) -> bytes | None:
    if not key_pem and not key_path:
        return None
    from cryptography.hazmat.primitives import serialization

    if key_pem:
        pem_bytes = key_pem.encode("utf-8")
    else:
        pem_bytes = Path(str(key_path)).read_bytes()

    passphrase_bytes = key_passphrase.encode("utf-8") if key_passphrase else None
    private_key = serialization.load_pem_private_key(pem_bytes, password=passphrase_bytes)
    return private_key.private_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )


def _connect(secrets: Mapping[str, Any] | None = None):
    try:
        import snowflake.connector
    except ImportError as exc:
        raise RuntimeError(
            "Snowflake connector is not installed. Add `snowflake-connector-python` to requirements."
        ) from exc

    account = _val("SNOWFLAKE_ACCOUNT", secrets)
    user = _val("SNOWFLAKE_USER", secrets)
    role = _val("SNOWFLAKE_ROLE", secrets)
    warehouse = _val("SNOWFLAKE_WAREHOUSE", secrets)
    database = _val("SNOWFLAKE_DATABASE", secrets)
    schema = _val("SNOWFLAKE_SCHEMA", secrets)
    password = _val("SNOWFLAKE_PASSWORD", secrets)
    key_path = _val("SNOWFLAKE_PRIVATE_KEY_PATH", secrets)
    key_pem = _val("SNOWFLAKE_PRIVATE_KEY_PEM", secrets)
    key_passphrase = _val("SNOWFLAKE_PRIVATE_KEY_PASSPHRASE", secrets, "")

    missing = [k for k, v in {
        "SNOWFLAKE_ACCOUNT": account,
        "SNOWFLAKE_USER": user,
        "SNOWFLAKE_WAREHOUSE": warehouse,
        "SNOWFLAKE_DATABASE": database,
        "SNOWFLAKE_SCHEMA": schema,
    }.items() if not v]
    if missing:
        raise ValueError(f"Missing Snowflake config: {', '.join(missing)}")

    kwargs: dict[str, Any] = {
        "account": account,
        "user": user,
        "warehouse": warehouse,
        "database": database,
        "schema": schema,
    }
    if role:
        kwargs["role"] = role

    private_key_der = _load_private_key_der(key_pem, key_path, key_passphrase)
    if private_key_der is not None:
        kwargs["private_key"] = private_key_der
    elif password:
        kwargs["password"] = password
    else:
        raise ValueError(
            "Missing Snowflake auth. Provide SNOWFLAKE_PASSWORD or "
            "SNOWFLAKE_PRIVATE_KEY_PEM / SNOWFLAKE_PRIVATE_KEY_PATH."
        )

    return snowflake.connector.connect(**kwargs)


def check_not_regenerated_pages(
    page_names: list[str],
    customer: str,
    region: str = "",
    locale: str = "",
    lookback_hours: int = 24,
    logs_table: str | None = None,
    secrets: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """
    Returns one row per input page_name:
      - not_regenerated=True  if page is missing in successful staging logs
      - not_regenerated=False if page is present in successful staging logs
    """
    cleaned = [str(p or "").strip().lower() for p in page_names]
    if not cleaned:
        return []

    logs_table = _validate_object_path("SNOWFLAKE_LOGS_TABLE", logs_table or _val("SNOWFLAKE_LOGS_TABLE", secrets))
    role = _val("SNOWFLAKE_ROLE", secrets)
    warehouse = _validate_identifier("SNOWFLAKE_WAREHOUSE", _val("SNOWFLAKE_WAREHOUSE", secrets))
    database = _validate_identifier("SNOWFLAKE_DATABASE", _val("SNOWFLAKE_DATABASE", secrets))
    schema = _validate_identifier("SNOWFLAKE_SCHEMA", _val("SNOWFLAKE_SCHEMA", secrets))

    unique_pages = sorted({p for p in cleaned if p})
    if not unique_pages:
        return [
            {
                "page_name": p,
                "not_regenerated": True,
                "error_message": "missing-page-name",
                "mode": "snowflake",
            }
            for p in cleaned
        ]

    conn = _connect(secrets)
    try:
        with conn.cursor() as cur:
            try:
                if role:
                    cur.execute(f"USE ROLE {_validate_identifier('SNOWFLAKE_ROLE', role)}")
                cur.execute(f"USE WAREHOUSE {warehouse}")
                cur.execute(f"USE DATABASE {database}")
                cur.execute(f"USE SCHEMA {schema}")
            except Exception as exc:
                raise RuntimeError(
                    "Snowflake session setup failed for role/warehouse/database/schema. "
                    f"Original error: {exc}"
                ) from exc

            temp_table = "TMP_PAGE_NAMES"
            cur.execute(f"CREATE OR REPLACE TEMPORARY TABLE {temp_table} (page_name STRING)")
            cur.executemany(
                f"INSERT INTO {temp_table}(page_name) VALUES (%s)",
                [(p,) for p in unique_pages],
            )

            query = f"""
            SELECT DISTINCT properties:page_name::string AS page_name
            FROM {logs_table}
            WHERE properties:customer::string = %(customer)s
              AND COALESCE(properties:region::string, '') = %(region)s
              AND COALESCE(properties:locale::string, '') = %(locale)s
              AND event = 'DLP_PAGE_GENERATION_SUCCESSFUL'
              AND LOWER(properties:environment::string) = 'staging'
              AND TRY_TO_TIMESTAMP_TZ(properties:timestamp::string) >= DATEADD(HOUR, -%(lookback_hours)s, CURRENT_TIMESTAMP())
              AND properties:page_name::string IN (SELECT page_name FROM {temp_table})
            """
            cur.execute(
                query,
                {
                    "customer": str(customer or "").strip(),
                    "region": str(region or "").strip(),
                    "locale": str(locale or "").strip(),
                    "lookback_hours": int(lookback_hours),
                },
            )
            successful = {str(row[0] or "").strip().lower() for row in cur.fetchall() if row and row[0]}
    finally:
        conn.close()

    out: list[dict[str, Any]] = []
    for p in cleaned:
        if not p:
            out.append(
                {
                    "page_name": p,
                    "not_regenerated": True,
                    "error_message": "missing-page-name",
                    "mode": "snowflake",
                }
            )
            continue
        out.append(
            {
                "page_name": p,
                "not_regenerated": p not in successful,
                "error_message": "",
                "mode": "snowflake",
            }
        )
    return out
