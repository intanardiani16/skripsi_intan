"""Proses ETL: RAW_HISTORY_MERCHANT -> pandas -> Star Schema (versi dioptimasi).

Perubahan utama:
- Extract hanya kolom yang dipakai (termasuk kolom pembeda untuk deduplikasi).
- Parser tanggal / jam / nominal lebih tahan terhadap format Excel & format Indonesia.
- Baris yang ditolak dicatat (baris_ditolak.csv), tidak hilang diam-diam.
- Load: TRUNCATE fakta, insert per chunk (commit tiap chunk), lookup key lewat Series map.
- Strategi insert otomatis: pyodbc (fast_executemany) atau pymssql (multi-row VALUES).
"""

import gc

import numpy as np
import pandas as pd
from sqlalchemy import text

from src import config
from src.db import ensure_schema, get_engine


BULAN = [
    "Januari", "Februari", "Maret", "April",
    "Mei", "Juni", "Juli", "Agustus",
    "September", "Oktober", "November", "Desember",
]
HARI = ["Senin", "Selasa", "Rabu", "Kamis", "Jumat", "Sabtu", "Minggu"]

# Kolom yang dibaca dari RAW.
# Baris terakhir HANYA untuk deduplikasi (tidak masuk dimensi/fakta).
USED_COLUMNS = [
    "MID", "merchant_name_alz", "merchant_type", "regional_performance",
    "trx_date", "trx_time", "card_type", "trx_type",
    "sales_volume", "status_trx",
    "TID", "CARD_NO", "ACQ_MB_NO", "respone_code",
]

FACT_CHUNK_PYODBC = 50_000
FACT_CHUNK_PYMSSQL = 100_000   # to_sql memecah lagi jadi 1000 baris/statement

# Set True bila ingin identity dimensi mulai dari 1 lagi (butuh izin DBCC).
RESEED_IDENTITY = False

REJECT_FILE = config.BASE_DIR / "baris_ditolak.csv"


# ============================================================
# UTIL
# ============================================================

def _is_pymssql(engine) -> bool:
    return engine.dialect.driver == "pymssql"


def _insert_kwargs(engine) -> dict:
    if _is_pymssql(engine):
        # 1000 = batas maksimum baris per INSERT ... VALUES di SQL Server
        return {"method": "multi", "chunksize": 1000}
    return {"chunksize": 50_000}   # pyodbc + fast_executemany


def _fact_chunk(engine) -> int:
    return FACT_CHUNK_PYMSSQL if _is_pymssql(engine) else FACT_CHUNK_PYODBC


# ============================================================
# EXTRACT
# ============================================================

def extract() -> pd.DataFrame:
    """Ambil hanya kolom yang dibutuhkan, langsung sebagai string."""
    cols = ", ".join(f"[{c}]" for c in USED_COLUMNS)
    with get_engine().connect() as conn:
        return pd.read_sql(
            text(f"SELECT {cols} FROM {config.RAW_TABLE}"),
            conn,
            dtype="string",
        )


# ============================================================
# PARSER
# ============================================================

def _title_wilayah(s: pd.Series) -> pd.Series:
    out = s.str.strip().str.title()
    out = out.str.replace(r"^Dki\b", "DKI", regex=True)
    out = out.str.replace(r"^Di\b", "DI", regex=True)
    return out


def parse_trx_date(s: pd.Series) -> pd.Series:
    """Format: YYYY-MM-DD | DD/MM/YYYY | Excel serial number.
    Hasil dinormalisasi ke tengah malam (komponen jam dibuang)."""
    s = s.astype("string").str.strip()
    out = pd.Series(pd.NaT, index=s.index, dtype="datetime64[ns]")

    iso = s.str.match(r"^\d{4}-\d{1,2}-\d{1,2}", na=False)
    dmy = s.str.match(r"^\d{1,2}/\d{1,2}/\d{4}", na=False)
    serial = s.str.match(r"^\d{5}(\.\d+)?$", na=False)

    if iso.any():
        out.loc[iso] = pd.to_datetime(
            s.loc[iso].str.extract(r"^(\d{4}-\d{1,2}-\d{1,2})")[0],
            format="%Y-%m-%d", errors="coerce",
        )
    if dmy.any():
        out.loc[dmy] = pd.to_datetime(
            s.loc[dmy].str.extract(r"^(\d{1,2}/\d{1,2}/\d{4})")[0],
            format="%d/%m/%Y", errors="coerce",
        )
    if serial.any():
        out.loc[serial] = pd.to_datetime(
            pd.to_numeric(s.loc[serial]),
            unit="D", origin="1899-12-30", errors="coerce",
        )
    return out.dt.normalize()


def parse_amount(s: pd.Series) -> pd.Series:
    """Nominal: mendukung 1,234.56 | 1.234,56 | 1234,5 | 'Rp 1.000'.

    Catatan ambiguitas: '1.234' dibaca sebagai 1234 (format Indonesia).
    Jika data Anda memakai titik sebagai desimal dengan 3 digit, sesuaikan.
    """
    s = s.astype("string").str.replace(r"[^\d,.\-]", "", regex=True)

    indo = (
        s.str.match(r"^-?\d{1,3}(\.\d{3})+(,\d+)?$", na=False)
        | s.str.match(r"^-?\d+,\d{1,2}$", na=False)
    ).to_numpy(dtype=bool)

    s_indo = s.str.replace(".", "", regex=False).str.replace(",", ".", regex=False)
    s_us = s.str.replace(",", "", regex=False)

    cleaned = pd.Series(
        np.where(indo, s_indo.to_numpy(dtype=object), s_us.to_numpy(dtype=object)),
        index=s.index,
    )
    return pd.to_numeric(cleaned, errors="coerce")


def parse_time(s: pd.Series) -> pd.Series:
    """Jam: HHMMSS | HH:MM:SS | angka Excel (93015.0) | pecahan hari Excel (0.3965)."""
    s = s.astype("string").fillna("000000").str.strip()

    num = pd.to_numeric(s.astype(object), errors="coerce")
    is_frac = (
        (num.notna() & (num < 1)).to_numpy(dtype=bool)
        & s.str.contains(".", regex=False, na=False).to_numpy(dtype=bool)
    )

    # pecahan hari Excel -> HH:MM:SS
    secs = (num.where(is_frac) * 86400).round() % 86400
    frac_txt = pd.to_datetime(secs, unit="s").dt.strftime("%H:%M:%S")

    # selain itu: buang ".0" di akhir, ambil digit saja
    digits = (
        s.str.replace(r"\.0+$", "", regex=True)
        .str.replace(r"\D", "", regex=True)
        .str.zfill(6)
        .str[:6]
    )
    txt = digits.str[:2] + ":" + digits.str[2:4] + ":" + digits.str[4:6]

    out = np.where(is_frac, frac_txt.to_numpy(dtype=object), txt.to_numpy(dtype=object))
    return pd.Series(out, index=s.index)


# ============================================================
# TRANSFORM
# ============================================================

def transform(raw: pd.DataFrame) -> dict:
    df = raw
    total_raw = len(df)
    rejected = []

    # 1. Bersihkan spasi & string kosong
    for col in df.columns:
        df[col] = df[col].astype("string").str.strip()
    df = df.replace("", pd.NA)

    # 2. Kolom wajib kosong -> ditolak (dicatat)
    bad = df[config.REQUIRED_COLUMNS].isna().any(axis=1)
    if bad.any():
        rejected.append(df[bad].assign(alasan="kolom wajib kosong"))
    df = df[~bad]

    # 3. Duplikat (seluruh kolom termasuk TID/CARD_NO/ACQ_MB_NO/respone_code)
    dup = df.duplicated()
    n_dup = int(dup.sum())
    df = df[~dup]

    # 4. Tanggal & nominal
    df["trx_date"] = parse_trx_date(df["trx_date"])
    df["sales_volume"] = parse_amount(df["sales_volume"])
    bad = df["trx_date"].isna() | df["sales_volume"].isna()
    if bad.any():
        rejected.append(df[bad].assign(alasan="tanggal/nominal tidak terbaca"))
    df = df[~bad].copy()

    # 5. Standarisasi atribut
    df["regional_performance"] = _title_wilayah(
        df["regional_performance"].fillna("Tidak Diketahui")
    )
    df["merchant_type"] = df["merchant_type"].fillna("OTHERS").str.upper()
    df["merchant_name_alz"] = df["merchant_name_alz"].fillna(df["MID"])
    df["card_type"] = df["card_type"].str.title()
    df["trx_type"] = df["trx_type"].str.title()

    # status: APPROVED / DECLINED dipertahankan, status lain tidak dipaksa jadi Declined
    st = df["status_trx"].str.upper()
    df["status_trx"] = np.select(
        [(st == "APPROVED").to_numpy(dtype=bool), (st == "DECLINED").to_numpy(dtype=bool)],
        ["Approved", "Declined"],
        default=st.str.title().to_numpy(dtype=object),
    )

    # 6. Jam transaksi
    df["trx_time"] = parse_time(df["trx_time"])

    # ---------------- DIMENSI ----------------
    dim_merchant = (
        df[["MID", "merchant_name_alz", "merchant_type", "regional_performance"]]
        .drop_duplicates(subset=["MID"])
        .reset_index(drop=True)
    )

    dim_waktu = (
        df[["trx_date"]].drop_duplicates()
        .sort_values("trx_date").reset_index(drop=True)
    )
    dim_waktu["tanggal"] = dim_waktu["trx_date"].dt.date
    dim_waktu["tahun"] = dim_waktu["trx_date"].dt.year
    dim_waktu["bulan"] = dim_waktu["trx_date"].dt.month.map(lambda m: BULAN[m - 1])
    dim_waktu["bulan_no"] = dim_waktu["trx_date"].dt.month
    dim_waktu["nama_hari"] = dim_waktu["trx_date"].dt.dayofweek.map(lambda i: HARI[i])
    dim_waktu = dim_waktu[["tanggal", "tahun", "bulan", "bulan_no", "nama_hari"]]

    dim_kartu = df[["card_type"]].drop_duplicates().reset_index(drop=True)
    dim_jenis = df[["trx_type"]].drop_duplicates().reset_index(drop=True)

    fact_temp = df[
        ["MID", "trx_date", "card_type", "trx_type",
         "sales_volume", "status_trx", "trx_time"]
    ].copy()

    rej = (
        pd.concat(rejected, ignore_index=True)
        if rejected else pd.DataFrame(columns=list(df.columns) + ["alasan"])
    )

    stats = {
        "raw": total_raw,
        "clean": len(df),
        "ditolak": len(rej),
        "duplikat": n_dup,
    }

    del df
    gc.collect()

    return {
        "DIM_MERCHANT": dim_merchant,
        "DIM_WAKTU": dim_waktu,
        "DIM_KARTU": dim_kartu,
        "DIM_JENIS_TRANSAKSI": dim_jenis,
        "FACT_TEMP": fact_temp,
        "_rejected": rej,
        "_stats": stats,
    }


# ============================================================
# LOAD
# ============================================================

def _insert_df(engine, name: str, df: pd.DataFrame) -> None:
    with engine.begin() as conn:
        df.to_sql(
            name, conn, schema="dbo",
            if_exists="append", index=False, **_insert_kwargs(engine),
        )


def _read_map(conn, sql: str) -> pd.DataFrame:
    return pd.read_sql(text(sql), conn)


def load(tables: dict, log=print) -> int:
    """Muat dimensi + fakta. Mengembalikan jumlah baris fakta yang masuk."""
    engine = get_engine()

    # ---- 1. Kosongkan tabel (transaksi pendek) ----
    with engine.begin() as conn:
        conn.execute(text("TRUNCATE TABLE dbo.FACT_TRANSAKSI_EDC"))
        for t in ["DIM_MERCHANT", "DIM_WAKTU", "DIM_KARTU", "DIM_JENIS_TRANSAKSI"]:
            conn.execute(text(f"DELETE FROM dbo.{t}"))
            if RESEED_IDENTITY:
                conn.execute(text(f"DBCC CHECKIDENT ('dbo.{t}', RESEED, 0)"))

    # ---- 2. Insert dimensi ----
    log("Load: dimensi ...")
    for name in ["DIM_WAKTU", "DIM_MERCHANT", "DIM_KARTU", "DIM_JENIS_TRANSAKSI"]:
        _insert_df(engine, name, tables[name])

    # ---- 3. Ambil key hasil IDENTITY ----
    with engine.connect() as conn:
        merchant_map = _read_map(conn, "SELECT merchant_key, MID FROM dbo.DIM_MERCHANT")
        waktu_map = _read_map(conn, "SELECT date_key, tanggal FROM dbo.DIM_WAKTU")
        kartu_map = _read_map(conn, "SELECT card_key, card_type FROM dbo.DIM_KARTU")
        jenis_map = _read_map(conn, "SELECT trx_type_key, trx_type FROM dbo.DIM_JENIS_TRANSAKSI")

    # Series lookup (index = nilai bisnis, value = key): cepat & hemat RAM
    s_merchant = pd.Series(merchant_map["merchant_key"].to_numpy(), index=merchant_map["MID"])
    s_waktu = pd.Series(
        waktu_map["date_key"].to_numpy(),
        index=pd.to_datetime(waktu_map["tanggal"]),
    )
    s_kartu = pd.Series(kartu_map["card_key"].to_numpy(), index=kartu_map["card_type"])
    s_jenis = pd.Series(jenis_map["trx_type_key"].to_numpy(), index=jenis_map["trx_type"])

    # ---- 4. Bentuk tabel fakta ----
    f = tables.pop("FACT_TEMP")
    fact = pd.DataFrame({
        "merchant_key": f["MID"].map(s_merchant),
        "date_key": f["trx_date"].map(s_waktu),
        "card_key": f["card_type"].map(s_kartu),
        "trx_type_key": f["trx_type"].map(s_jenis),
        "sales_volume": f["sales_volume"].to_numpy(),
        "status_trx": f["status_trx"].to_numpy(),
        "trx_time": f["trx_time"].to_numpy(),
    })
    del f
    gc.collect()

    key_cols = ["merchant_key", "date_key", "card_key", "trx_type_key"]
    if fact[key_cols].isna().any().any():
        raise ValueError(
            "Mapping foreign key gagal. Periksa data dimensi dan data transaksi."
        )
    fact[key_cols] = fact[key_cols].astype("int32")

    # ---- 5. Insert fakta per chunk, commit tiap chunk ----
    total = len(fact)
    chunk_size = _fact_chunk(engine)
    kw = _insert_kwargs(engine)
    log(f"Load: fakta {total:,} baris (chunk {chunk_size:,}) ...")

    try:
        for start in range(0, total, chunk_size):
            chunk = fact.iloc[start:start + chunk_size]
            with engine.begin() as conn:      # commit => log bisa dipakai ulang
                chunk.to_sql(
                    "FACT_TRANSAKSI_EDC", conn, schema="dbo",
                    if_exists="append", index=False, **kw,
                )
            log(f"  {min(start + chunk_size, total):,} / {total:,}")
    except Exception:
        # Jangan tinggalkan data setengah jadi
        with engine.begin() as conn:
            conn.execute(text("TRUNCATE TABLE dbo.FACT_TRANSAKSI_EDC"))
        raise

    return total


# ============================================================
# RUN ETL
# ============================================================

def run(log=print) -> dict:
    ensure_schema()

    log("Extract: membaca RAW_HISTORY_MERCHANT ...")
    raw = extract()
    if raw.empty:
        raise ValueError("Raw data kosong. Silakan upload file terlebih dahulu.")
    log(f"Extract selesai: {len(raw):,} baris.")

    log("Transform: membersihkan dan mengolah data ...")
    tables = transform(raw)
    del raw
    gc.collect()

    stats = tables["_stats"]
    rej = tables.pop("_rejected")

    log(
        f"Transform selesai: {stats['clean']:,} dari {stats['raw']:,} baris lolos "
        f"({stats['ditolak']:,} ditolak, {stats['duplikat']:,} duplikat)."
    )

    # Rekonsiliasi: raw = clean + ditolak + duplikat
    if stats["raw"] != stats["clean"] + stats["ditolak"] + stats["duplikat"]:
        log("PERINGATAN: rekonsiliasi jumlah baris tidak cocok!")

    if len(rej):
        # CARD_NO tidak ikut disimpan ke file (data sensitif)
        rej.drop(columns=["CARD_NO"], errors="ignore").to_csv(
            REJECT_FILE, index=False, encoding="utf-8-sig"
        )
        log(f"Peringatan: {len(rej):,} baris ditolak, lihat {REJECT_FILE.name}")
        log("  Alasan: " + "; ".join(
            f"{k}={v:,}" for k, v in rej["alasan"].value_counts().items()
        ))
    del rej

    sizes = {k: len(v) for k, v in tables.items() if not k.startswith("_")}

    log("Load: memasukkan data ke tabel dimensi dan fakta ...")
    loaded = load(tables, log=log)

    # Verifikasi akhir
    with get_engine().connect() as conn:
        n_db = conn.execute(text("SELECT COUNT(*) FROM dbo.FACT_TRANSAKSI_EDC")).scalar()
    if n_db != stats["clean"]:
        raise ValueError(
            f"Jumlah fakta di database ({n_db:,}) tidak sama dengan hasil transform "
            f"({stats['clean']:,})."
        )

    log(f"Load selesai: {loaded:,} baris fakta berhasil dimuat dan terverifikasi.")
    return sizes | stats