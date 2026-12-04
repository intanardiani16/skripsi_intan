"""Semua rumus KPI dihitung di sini (query ke Star Schema).

Query berat (total, approval, wilayah, kategori, kartu, bulanan, RFM, aktivitas
merchant) langsung ke FACT + dimensi yang dibutuhkan saja, dengan agregasi per
merchant_key (INT) sebelum mengambil nama merchant. Ini menekan memory grant di
SQL Server Express. Query yang butuh kolom view (trx_time, nama_hari,
transaction_key) tetap lewat dbo.VW_TRANSAKSI.

Semua tabel dibaca dengan WITH (NOLOCK) supaya dashboard tidak tertahan oleh
transaksi lain (mis. ETL yang sedang berjalan). Catatan: NOLOCK = dirty read,
jadi jangan membaca angka dashboard saat Proses ETL sedang berlangsung.

Modul ini juga memuat validasi TEMPLATE upload raw data (TEMPLATE_COLUMNS,
validate_template, read_upload, template_csv, reorder_to_template).
"""
from datetime import date
from typing import NamedTuple, Optional

import numpy as np
import pandas as pd
import streamlit as st
from sqlalchemy import text

from src import config
from src.db import get_engine

V = "dbo.VW_TRANSAKSI"
FACT = "dbo.FACT_TRANSAKSI_EDC"
NL = "WITH (NOLOCK)"
TTL = 1800                       # cache juga dikosongkan otomatis oleh db.sync_cache()
_HINT = " OPTION (MAXDOP 2, MAX_GRANT_PERCENT = 10)"   # batasi paralelisme DAN ukuran memory grant per query


# ====================================================================
# TEMPLATE UPLOAD RAW DATA
# ====================================================================
# Nama & urutan kolom harus persis seperti ini (case-sensitive, termasuk ejaan 'respone_code').
TEMPLATE_COLUMNS = [
    "RSON_CTNTS_INTN", "RSON_CTNTS_RSPN", "RSON_CTNTS_ISSUR", "ACQ_MB_MID",
    "merchant_name_alz", "MID", "TID", "trx_date", "trx_time", "merchant_type",
    "regional_performance", "card_type", "status_trx", "ACQ_MB_NO", "CARD_NO",
    "sales_volume", "respone_code", "trx_type", "ONOFF", "USER_DECLINE",
    "OFFCL_MER_NM", "ISSUER_NAME",
]

# Kolom yang isinya tidak boleh kosong (dipakai langsung oleh KPI dashboard).
REQUIRED_VALUE_COLUMNS = [
    "MID", "merchant_name_alz", "trx_date", "trx_time",
    "regional_performance", "card_type", "status_trx", "sales_volume",
]


class TemplateResult(NamedTuple):
    ok: bool                     # True bila tidak ada error (warning boleh ada)
    errors: list                 # masalah yang HARUS diperbaiki sebelum upload
    warnings: list               # catatan, upload tetap boleh dilanjutkan
    missing: list                # kolom template yang tidak ditemukan sama sekali
    extra: list                  # kolom di file yang tidak ada di template
    wrong_name: dict             # {nama_di_file: nama_seharusnya} (beda huruf besar/kecil/spasi)


def template_csv() -> bytes:
    """File template kosong (hanya header) untuk diunduh; UTF-8 BOM agar aman dibuka di Excel."""
    return (",".join(TEMPLATE_COLUMNS) + "\n").encode("utf-8-sig")


def read_upload(file, nrows: Optional[int] = None) -> pd.DataFrame:
    """Baca file upload (CSV/TXT/XLSX/XLS) sebagai teks apa adanya (dtype=str).
    Delimiter CSV dideteksi otomatis (koma, titik koma, atau tab)."""
    name = getattr(file, "name", "").lower()
    if hasattr(file, "seek"):
        file.seek(0)
    if name.endswith((".xlsx", ".xlsm", ".xls")):
        df = pd.read_excel(file, dtype=str, nrows=nrows)
    else:
        df = pd.read_csv(file, sep=None, engine="python", dtype=str,
                         nrows=nrows, encoding="utf-8-sig")
    if hasattr(file, "seek"):
        file.seek(0)
    return df


def validate_template(df: pd.DataFrame) -> TemplateResult:
    """Cek apakah kolom (dan isi dasar) df sesuai template.

    ERROR   : kolom hilang, nama kolom beda huruf/spasi, kolom duplikat,
              kolom wajib kosong, sales_volume bukan angka.
    WARNING : kolom tambahan, urutan kolom beda, tanggal tidak terbaca, tanpa baris data.
    """
    errors, warnings = [], []
    actual = [str(c) for c in df.columns]
    expected_set = set(TEMPLATE_COLUMNS)
    actual_set = set(actual)

    # kolom duplikat
    dup = sorted({c for c in actual if actual.count(c) > 1})
    if dup:
        errors.append("Kolom duplikat: " + ", ".join(dup))

    # kolom yang namanya hampir sama (beda huruf besar/kecil atau spasi)
    wrong_name: dict = {}
    missing = []
    for exp in TEMPLATE_COLUMNS:
        if exp in actual_set:
            continue
        cand = next((a for a in actual
                     if a not in expected_set and a not in wrong_name
                     and a.strip().lower() == exp.lower()), None)
        if cand is not None:
            wrong_name[cand] = exp
        else:
            missing.append(exp)

    if missing:
        errors.append("Kolom wajib tidak ditemukan: " + ", ".join(missing))
    if wrong_name:
        errors.append("Nama kolom tidak sesuai template (huruf besar/kecil atau spasi): "
                      + ", ".join(f"'{a}' → '{b}'" for a, b in wrong_name.items()))

    extra = [a for a in actual if a not in expected_set and a not in wrong_name]
    if extra:
        warnings.append("Kolom tambahan di luar template (akan diabaikan): " + ", ".join(extra))

    # urutan kolom (hanya relevan bila semua kolom sudah ada dengan nama benar)
    if not missing and not wrong_name and not dup:
        in_file = [c for c in actual if c in expected_set]
        if in_file != TEMPLATE_COLUMNS:
            warnings.append("Urutan kolom berbeda dari template (tidak masalah, "
                            "akan disusun ulang otomatis).")

    # isi data: hanya untuk kolom yang namanya sudah benar
    if df.empty:
        warnings.append("File tidak memiliki baris data (hanya header).")
    else:
        n = len(df)
        for col in REQUIRED_VALUE_COLUMNS:
            if col in actual_set and col not in dup:
                s = df[col]
                blank = int((s.isna() | (s.astype(str).str.strip() == "")).sum())
                if blank:
                    errors.append(f"Kolom '{col}' kosong pada {blank:,} dari {n:,} baris.")

        if "sales_volume" in actual_set and "sales_volume" not in dup:
            s = df["sales_volume"].dropna().astype(str).str.strip()
            s = s[s != ""]
            if len(s):
                num = pd.to_numeric(s.str.replace(",", "", regex=False), errors="coerce")
                bad = int(num.isna().sum())
                if bad:
                    errors.append(f"Kolom 'sales_volume' bukan angka pada {bad:,} baris.")

        if "trx_date" in actual_set and "trx_date" not in dup:
            s = df["trx_date"].dropna().astype(str).str.strip()
            s = s[s != ""]
            if len(s):
                bad = int(pd.to_datetime(s, errors="coerce").isna().sum())
                if bad:
                    warnings.append(f"Kolom 'trx_date' tidak terbaca sebagai tanggal pada {bad:,} baris.")

    return TemplateResult(ok=not errors, errors=errors, warnings=warnings,
                          missing=missing, extra=extra, wrong_name=wrong_name)


def reorder_to_template(df: pd.DataFrame) -> pd.DataFrame:
    """Ambil hanya kolom template dengan urutan standar. Panggil SETELAH validate_template ok."""
    return df[TEMPLATE_COLUMNS].copy()


class F(NamedTuple):
    d1: date
    d2: date
    wilayah: Optional[str] = None
    kartu: Optional[str] = None


def _where(f: F):
    """Filter untuk query yang masih memakai view."""
    sql, p = "tanggal BETWEEN :d1 AND :d2", {"d1": f.d1, "d2": f.d2}
    if f.wilayah:
        sql += " AND regional_performance = :w"; p["w"] = f.wilayah
    if f.kartu:
        sql += " AND card_type = :k"; p["k"] = f.kartu
    return sql, p


def _fact(f: F, approved_only: bool = True, need_card: bool = False, need_merchant: bool = False):
    """JOIN + WHERE langsung ke fact. Alias: f=fact, w=waktu, c=kartu, m=merchant.
    Dimensi hanya di-JOIN bila benar-benar dipakai (filter atau GROUP BY)."""
    joins = f" JOIN dbo.DIM_WAKTU w {NL} ON w.date_key = f.date_key"
    where = ["w.tanggal BETWEEN :d1 AND :d2"]
    p = {"d1": f.d1, "d2": f.d2}
    if approved_only:
        where.append("f.status_trx = 'Approved'")
    if need_card or f.kartu:
        joins += f" JOIN dbo.DIM_KARTU c {NL} ON c.card_key = f.card_key"
    if f.kartu:
        where.append("c.card_type = :k"); p["k"] = f.kartu
    if need_merchant or f.wilayah:
        joins += f" JOIN dbo.DIM_MERCHANT m {NL} ON m.merchant_key = f.merchant_key"
    if f.wilayah:
        where.append("m.regional_performance = :w"); p["w"] = f.wilayah
    return joins, " AND ".join(where), p


def _q(sql: str, p: dict | None = None) -> pd.DataFrame:
    with get_engine().connect() as c:
        return pd.read_sql(text(sql), c, params=p or {})


# ---------------- referensi filter ----------------
@st.cache_data(ttl=TTL, show_spinner=False)
def years() -> list[int]:
    return _q(f"SELECT DISTINCT tahun FROM dbo.DIM_WAKTU {NL} ORDER BY tahun")["tahun"].tolist()


@st.cache_data(ttl=TTL, show_spinner=False)
def regions() -> list[str]:
    return _q(f"SELECT DISTINCT regional_performance r FROM dbo.DIM_MERCHANT {NL} ORDER BY r{_HINT}")["r"].tolist()


@st.cache_data(ttl=TTL, show_spinner=False)
def merchants() -> pd.DataFrame:
    df = _q(f"SELECT MID, merchant_name_alz FROM dbo.DIM_MERCHANT {NL} ORDER BY merchant_name_alz")
    df["label"] = df["merchant_name_alz"] + " (" + df["MID"] + ")"
    return df


@st.cache_data(ttl=TTL, show_spinner="Memuat daftar merchant...")
def merchants_aktif(d1: date, d2: date, limit: int = 1000) -> pd.DataFrame:
    """Hanya merchant yang punya transaksi Approved pada rentang tanggal d1-d2."""
    df = _q(f"""
        WITH agg AS (
            SELECT f.merchant_key,
                   COUNT(DISTINCT f.date_key)          AS hari_aktif,
                   COUNT_BIG(*)                        AS n,
                   CAST(SUM(f.sales_volume) AS FLOAT)  AS total_sales
            FROM {FACT} f {NL}
            JOIN dbo.DIM_WAKTU w {NL} ON w.date_key = f.date_key
            WHERE w.tanggal BETWEEN :d1 AND :d2 AND f.status_trx = 'Approved'
            GROUP BY f.merchant_key)
        SELECT TOP {int(limit)} dm.MID, dm.merchant_name_alz, a.hari_aktif, a.n, a.total_sales
        FROM agg a
        JOIN dbo.DIM_MERCHANT dm {NL} ON dm.merchant_key = a.merchant_key
        ORDER BY a.hari_aktif DESC, a.n DESC{_HINT}""",
        {"d1": d1, "d2": d2})
    df["label"] = (df["merchant_name_alz"] + " (" + df["MID"] + ") - "
                   + df["hari_aktif"].astype(str) + " hari, " + df["n"].astype(str) + " trx")
    return df


# ---------------- Rumus 1: Sales Growth ----------------
@st.cache_data(ttl=TTL, show_spinner=False)
def total_sales(f: F) -> float:
    j, w, p = _fact(f)
    return float(_q(f"SELECT CAST(COALESCE(SUM(f.sales_volume),0) AS FLOAT) s "
                    f"FROM {FACT} f {NL}{j} WHERE {w}{_HINT}", p)["s"][0])


def sales_growth(sales_t: float, sales_prev: float) -> Optional[float]:
    """Sales Growth Rate = (Sales_t - Sales_(t-1)) / Sales_(t-1) x 100%   [Rumus 1]"""
    return None if not sales_prev else (sales_t - sales_prev) / sales_prev * 100


# ---------------- Rumus 2: Kontribusi Wilayah ----------------
@st.cache_data(ttl=TTL, show_spinner=False)
def regional_contribution(f: F) -> pd.DataFrame:
    j, w, p = _fact(F(f.d1, f.d2, None, f.kartu), need_merchant=True)
    df = _q(f"SELECT m.regional_performance region, CAST(SUM(f.sales_volume) AS FLOAT) sales "
            f"FROM {FACT} f {NL}{j} WHERE {w} GROUP BY m.regional_performance{_HINT}", p)
    total = df["sales"].sum()
    # Regional Sales Contribution (%) = Regional Sales Volume / Total Sales Volume x 100%   [Rumus 2]
    df["pct"] = df["sales"] / total * 100 if total else 0.0
    df["lat"] = df["region"].map(lambda r: config.PROVINCE_COORDS.get(r, (None, None))[0])
    df["lon"] = df["region"].map(lambda r: config.PROVINCE_COORDS.get(r, (None, None))[1])
    return df.sort_values("sales", ascending=False)


# ---------------- Rumus 3: Approval Rate ----------------
@st.cache_data(ttl=TTL, show_spinner=False)
def approval_rate(f: F) -> Optional[float]:
    j, w, p = _fact(f, approved_only=False)
    r = _q(f"SELECT COUNT_BIG(*) total, "
           f"COALESCE(SUM(CASE WHEN f.status_trx='Approved' THEN 1 ELSE 0 END),0) ok "
           f"FROM {FACT} f {NL}{j} WHERE {w}{_HINT}", p).iloc[0]
    # Approval Rate (%) = Approved Transaction / Total Transaction x 100%   [Rumus 3]
    return float(r["ok"]) / float(r["total"]) * 100 if r["total"] else None


# ---------------- Grafik pendukung ----------------
@st.cache_data(ttl=TTL, show_spinner=False)
def category_sales(f: F) -> pd.DataFrame:
    j, w, p = _fact(f, need_merchant=True)
    return _q(f"SELECT TOP 10 m.merchant_type, CAST(SUM(f.sales_volume) AS FLOAT) sales "
              f"FROM {FACT} f {NL}{j} WHERE {w} GROUP BY m.merchant_type ORDER BY sales DESC{_HINT}", p
              ).sort_values("sales")


@st.cache_data(ttl=TTL, show_spinner=False)
def card_distribution(f: F) -> pd.DataFrame:
    j, w, p = _fact(f, approved_only=False, need_card=True)
    return _q(f"SELECT c.card_type, COUNT_BIG(*) n FROM {FACT} f {NL}{j} WHERE {w} "
              f"GROUP BY c.card_type{_HINT}", p)


@st.cache_data(ttl=TTL, show_spinner=False)
def latest_transactions(f: F) -> pd.DataFrame:
    w, p = _where(f)
    return _q(f"SELECT TOP 5 transaction_key, CONVERT(VARCHAR(10),tanggal,120)+' '+trx_time AS waktu, "
              f"merchant_name_alz, regional_performance, card_type, sales_volume, status_trx FROM {V} {NL} "
              f"WHERE {w} ORDER BY tanggal DESC, trx_time DESC{_HINT}", p)


# ---------------- RFM ----------------
def _score_r(v): return 3 if v <= config.R_BINS[0] else 2 if v <= config.R_BINS[1] else 1
def _score_hi(v, b): return 3 if v >= b[1] else 2 if v >= b[0] else 1


def _segment(total: int) -> str:
    return "Champion" if total >= 8 else "Loyal" if total >= 6 else "Potensial" if total >= 4 else "Dormant"


@st.cache_data(ttl=TTL, show_spinner=False)
def rfm(f: F) -> pd.DataFrame:
    """R = hari sejak transaksi terakhir, F = jumlah transaksi, M = total sales volume."""
    j, w, p = _fact(f)
    df = _q(f"""
        WITH agg AS (
            SELECT f.merchant_key,
                   MAX(w.tanggal)                     AS last_trx,
                   COUNT_BIG(*)                       AS frequency,
                   SUM(CAST(f.sales_volume AS FLOAT)) AS monetary
            FROM {FACT} f {NL}{j}
            WHERE {w}
            GROUP BY f.merchant_key)
        SELECT dm.MID, dm.merchant_name_alz,
               MAX(a.last_trx)  AS last_trx,
               SUM(a.frequency) AS frequency,
               SUM(a.monetary)  AS monetary
        FROM agg a
        JOIN dbo.DIM_MERCHANT dm {NL} ON dm.merchant_key = a.merchant_key
        GROUP BY dm.MID, dm.merchant_name_alz{_HINT}""", p)
    if df.empty:
        return df
    df["last_trx"] = pd.to_datetime(df["last_trx"])
    df["recency"] = (df["last_trx"].max() - df["last_trx"]).dt.days
    rb, fb, mb = config.R_BINS, config.F_BINS, config.M_BINS
    df["R"] = np.select([df["recency"] <= rb[0], df["recency"] <= rb[1]], [3, 2], default=1)
    df["F"] = np.select([df["frequency"] >= fb[1], df["frequency"] >= fb[0]], [3, 2], default=1)
    df["M"] = np.select([df["monetary"] >= mb[1], df["monetary"] >= mb[0]], [3, 2], default=1)
    tot = df["R"] + df["F"] + df["M"]
    df["segmen"] = np.select([tot >= 8, tot >= 6, tot >= 4],
                             ["Champion", "Loyal", "Potensial"], default="Dormant")
    return df.sort_values("monetary", ascending=False)


@st.cache_data(ttl=TTL, show_spinner=False)
def merchant_activity(f: F) -> tuple[int, int]:
    """(aktif, tidak aktif): aktif bila Recency <= ACTIVE_DAYS.
    Dihitung langsung di SQL (tanpa menarik seluruh tabel RFM ke Python)."""
    sql, p = f"SELECT COUNT(*) n FROM dbo.DIM_MERCHANT {NL}", {}
    if f.wilayah:
        sql += " WHERE regional_performance=:w"; p["w"] = f.wilayah
    total = int(_q(sql, p)["n"][0])

    j, w, pf = _fact(f)
    pf["ad"] = int(config.ACTIVE_DAYS)
    active = int(_q(f"""
        WITH agg AS (
            SELECT f.merchant_key, MAX(w.tanggal) AS last_trx
            FROM {FACT} f {NL}{j}
            WHERE {w}
            GROUP BY f.merchant_key)
        SELECT COALESCE(SUM(CASE WHEN DATEDIFF(day, x.last_trx, x.mx) <= :ad THEN 1 ELSE 0 END), 0) AS active
        FROM (SELECT last_trx, MAX(last_trx) OVER () AS mx FROM agg) x{_HINT}""", pf)["active"][0])
    return active, max(total - active, 0)


# ---------------- Same-Day Merchant Comparison ----------------
@st.cache_data(ttl=TTL, show_spinner=False)
def daily_sales(mids: tuple, d1: date, d2: date) -> pd.DataFrame:
    """Sales volume harian beberapa merchant, disejajarkan pada tanggal (T) dan hari (H) yang sama."""
    ph = ",".join(f":m{i}" for i in range(len(mids)))
    p = {f"m{i}": m for i, m in enumerate(mids)}
    p.update({"d1": d1, "d2": d2})
    return _q(f"SELECT tanggal, nama_hari, MID, merchant_name_alz, CAST(SUM(sales_volume) AS FLOAT) sales "
              f"FROM {V} {NL} WHERE MID IN ({ph}) AND tanggal BETWEEN :d1 AND :d2 AND status_trx='Approved' "
              f"GROUP BY tanggal, nama_hari, MID, merchant_name_alz ORDER BY tanggal{_HINT}", p)


@st.cache_data(ttl=60, show_spinner=False)
def table_counts() -> dict:
    out = {}
    for t in ("RAW_HISTORY_MERCHANT", "DIM_MERCHANT", "DIM_WAKTU", "DIM_KARTU", "DIM_JENIS_TRANSAKSI", "FACT_TRANSAKSI_EDC"):
        try:
            out[t] = int(_q(f"SELECT COUNT_BIG(*) n FROM dbo.{t} {NL}")["n"][0])
        except Exception:
            out[t] = 0
    return out


BULAN_SHORT = ["Jan", "Feb", "Mar", "Apr", "Mei", "Jun", "Jul", "Agu", "Sep", "Okt", "Nov", "Des"]


# ----------------- Total Sales Volume ---------------- #
@st.cache_data(ttl=TTL, show_spinner=False)
def monthly_sales(f: F) -> pd.DataFrame:
    """Total sales volume approved per bulan (bulan_no 1-12) untuk drill down growth."""
    j, w, p = _fact(f)
    return _q(f"SELECT MONTH(w.tanggal) bulan_no, CAST(SUM(f.sales_volume) AS FLOAT) sales "
              f"FROM {FACT} f {NL}{j} WHERE {w} GROUP BY MONTH(w.tanggal) ORDER BY bulan_no{_HINT}", p)