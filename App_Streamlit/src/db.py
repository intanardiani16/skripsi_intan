"""Koneksi SQL Server, helper query ber-cache, inisialisasi skema."""
import re

import pandas as pd
import streamlit as st
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL

from src import config

try:
    import pyodbc
except ImportError:          # pyodbc tidak terpasang
    pyodbc = None

# --- SESUAIKAN dengan sql/schema.sql  ---
FACT_TABLE = "dbo.FACT_TRANSAKSI_EDC"
FACT_ID_COL = "transaction_key"
FACT_AMOUNT_COL = "sales_volume"


def _odbc_driver() -> str | None:
    """Nama ODBC driver yang terpasang, atau None (mis. di Streamlit Cloud)."""
    if pyodbc is None:
        return None
    installed = pyodbc.drivers()
    for d in ("ODBC Driver 18 for SQL Server", "ODBC Driver 17 for SQL Server"):
        if d in installed:
            return d
    return None


@st.cache_resource
def get_engine():
    driver = _odbc_driver()
    if driver:
        # Lokal (Windows): pyodbc + ODBC Driver
        url = URL.create(
            "mssql+pyodbc",
            username=config.DB_USER,
            password=config.DB_PASS,
            host=config.SERVER,
            database=config.DATABASE,
            query={
                "driver": driver,
                "Encrypt": "yes",
                "TrustServerCertificate": "yes",
                "Connection Timeout": "30",
            },
        )
        return create_engine(
            url,
            fast_executemany=True,
            pool_size=5,
            max_overflow=5,
            pool_pre_ping=True,
            pool_recycle=1800,
        )

    # Streamlit Cloud (Linux): pymssql, tanpa driver tambahan.
    # fast_executemany tidak ada di sini; etl.py memakai multi-row INSERT.
    url = URL.create(
        "mssql+pymssql",
        username=config.DB_USER,
        password=config.DB_PASS,
        host=config.SERVER,
        database=config.DATABASE,
    )
    return create_engine(
        url,
        pool_size=5,
        max_overflow=5,
        pool_pre_ping=True,
        pool_recycle=1800,
    )


def ensure_schema() -> None:
    """Jalankan sql/schema.sql (idempotent)."""
    sql = config.SCHEMA_FILE.read_text(encoding="utf-8")
    batches = [b.strip() for b in re.split(r"^\s*GO\s*$", sql, flags=re.M | re.I) if b.strip()]
    with get_engine().begin() as conn:
        for b in batches:
            conn.execute(text(b))


@st.cache_resource(show_spinner=False)
def ensure_schema_once() -> bool:
    """Skema cukup dicek SEKALI per proses server, bukan di setiap rerun Streamlit."""
    ensure_schema()
    return True


# ---------------------------------------------------------------------------
# Query ber-cache + jaminan data selalu sama dengan isi database
# ---------------------------------------------------------------------------
@st.cache_data(ttl=3600, show_spinner=False)
def read_sql(sql: str, params: dict | None = None) -> pd.DataFrame:
    """Pakai ini di kpi.py untuk query langsung (hasil di-cache per sql+params)."""
    with get_engine().connect() as conn:
        return pd.read_sql(text(sql), conn, params=params or {})


@st.cache_data(ttl=15, show_spinner=False)
def data_version() -> str:
    """'Sidik jari' fact table: jumlah baris + ID terbesar + total nominal.
    Total nominal ditambahkan agar perubahan tetap terdeteksi walau jumlah
    baris & ID sama (mis. setelah TRUNCATE lalu load ulang)."""
    sql = f"""
        SELECT CONCAT(
            COUNT_BIG(*), '-',
            ISNULL(MAX({FACT_ID_COL}), 0), '-',
            ISNULL(SUM(CAST({FACT_AMOUNT_COL} AS DECIMAL(38, 2))), 0))
        FROM {FACT_TABLE} WITH (NOLOCK)
    """
    try:
        with get_engine().connect() as conn:
            return str(conn.execute(text(sql)).scalar())
    except Exception:
        return ""   # gagal baca versi -> cache hanya kedaluwarsa lewat TTL


@st.cache_resource
def _version_holder() -> dict:
    return {"v": None}


def sync_cache() -> str:
    """Panggil di awal render dashboard. Bila isi DB berubah (mis. setelah ETL),
    seluruh cache data dikosongkan sehingga angka di layar = angka di database."""
    v = data_version()
    holder = _version_holder()
    if v and holder["v"] != v:
        if holder["v"] is not None:
            st.cache_data.clear()
        holder["v"] = v
    return v