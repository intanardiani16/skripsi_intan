import pandas as pd
import streamlit as st
from sqlalchemy import bindparam, text

from src import config, etl, kpi, ui
from src.db import ensure_schema_once, get_engine


LANGKAH = [
    ("Raw File", "Upload file .xlsx / .csv"),
    ("Validasi", "Cek kolom dan format data"),
    ("Staging Area", "Simpan ke tabel RAW"),
    ("Proses ETL", "Bersihkan dan bentuk Star Schema"),
]


def _alur_sistem(langkah=LANGKAH):
    """Alur sistem versi ringkas: satu baris, lingkaran bernomor dengan garis penghubung."""
    css = """<style>
.alur-wrap{background:#fff;border:1px solid #e2e8f0;border-radius:12px;padding:12px 16px 14px;margin-top:8px}
.alur-title{font-size:12px;font-weight:700;color:#2563eb;letter-spacing:.04em;text-transform:uppercase;margin-bottom:10px}
.alur-row{display:flex;align-items:flex-start;gap:0}
.alur-step{flex:1;display:flex;flex-direction:column;align-items:center;text-align:center;position:relative;padding:0 6px}
.alur-step:not(:last-child)::after{content:"";position:absolute;top:13px;left:calc(50% + 18px);right:calc(-50% + 18px);height:2px;background:#cbd5e1}
.alur-num{width:26px;height:26px;border-radius:50%;background:#2563eb;color:#fff;font-size:12px;font-weight:700;display:flex;align-items:center;justify-content:center;position:relative;z-index:1}
.alur-name{font-size:13px;font-weight:700;color:#0f172a;margin-top:6px;line-height:1.2}
.alur-desc{font-size:11px;color:#64748b;margin-top:2px;line-height:1.25}
@media (max-width:640px){.alur-row{flex-direction:column;gap:10px}.alur-step{flex-direction:row;text-align:left;gap:10px}.alur-step::after{display:none}}
</style>"""
    items = "".join(
        f"<div class='alur-step'><div class='alur-num'>{i}</div>"
        f"<div><div class='alur-name'>{nama}</div><div class='alur-desc'>{ket}</div></div></div>"
        for i, (nama, ket) in enumerate(langkah, 1)
    )
    html = (f"{css}<div class='alur-wrap'><div class='alur-title'>Alur Sistem</div>"
            f"<div class='alur-row'>{items}</div></div>")
    st.markdown(html, unsafe_allow_html=True)




# ------------------------------------------------------- cek template upload
CHECK_ROWS = 1000


def _template_checker():
    """Memeriksa kecocokan kolom file dengan template raw data."""
    with st.expander("📋 Cek Template Data Upload", expanded=True):
        st.caption(
            f"File raw data harus memiliki {len(kpi.TEMPLATE_COLUMNS)} kolom "
            "dengan nama persis seperti template (huruf besar/kecil berpengaruh). "
            "Kolom yang hilang atau salah nama akan ditolak dan harus diperbaiki "
            "sebelum upload."
        )

        st.download_button(
            "⬇ Unduh template (CSV)",
            data=kpi.template_csv(),
            file_name="template_raw_data.csv",
            mime="text/csv",
            key="upload_template_download",
        )

        st.code("\t".join(kpi.TEMPLATE_COLUMNS), language=None)

        template_file = st.file_uploader(
            "Cek file sebelum di-upload",
            type=["csv", "txt", "xlsx", "xls"],
            key="upload_template_checker",
        )

        if template_file is None:
            return

        try:
            df_check = kpi.read_upload(template_file, nrows=CHECK_ROWS)
        except Exception as e:
            st.error(f"File tidak dapat dibaca: {e}")
            return

        result = kpi.validate_template(df_check)
        st.caption(
            f"Dicek: {len(df_check.columns)} kolom, "
            f"{len(df_check):,} baris pertama (maksimal {CHECK_ROWS:,})."
        )

        if result.ok:
            st.success("Template sesuai. File siap di-upload.")
        else:
            st.error(
                "Template TIDAK sesuai. Perbaiki hal berikut lalu upload ulang:"
            )
            for message in result.errors:
                st.markdown(f"- ❌ {message}")

        for message in result.warnings:
            st.warning(message)

        actual_columns = set(map(str, df_check.columns))
        status_rows = []

        for column in kpi.TEMPLATE_COLUMNS:
            if column in actual_columns:
                status_rows.append((column, "✅ Sesuai"))
            else:
                alias = next(
                    (
                        old_name
                        for old_name, expected_name in result.wrong_name.items()
                        if expected_name == column
                    ),
                    None,
                )
                status_rows.append(
                    (
                        column,
                        f"⚠️ Nama di file: '{alias}'"
                        if alias
                        else "❌ Tidak ditemukan",
                    )
                )

        st.dataframe(
            pd.DataFrame(
                status_rows,
                columns=["Kolom Template", "Status"],
            ),
            hide_index=True,
            width="stretch",
            height=300,
        )

# ------------------------------------------------- update data yang aman (tanpa duplikat)
MODE_TAHUN = "Perbarui per tahun (disarankan)"
MODE_SEMUA = "Ganti seluruh raw data"


def _read_file(f) -> pd.DataFrame:
    """Baca file sekali saja (hasilnya disimpan di session) agar pratinjau & upload konsisten."""
    key = (f.name, f.size)
    cached = st.session_state.get("_upload_cache")
    if cached and cached[0] == key:
        return cached[1]
    f.seek(0)
    if f.name.lower().endswith(".csv"):
        df = pd.read_csv(f, dtype=str, sep=None, engine="python")
    else:
        df = pd.read_excel(f, dtype=str)
    df.columns = [str(c).strip() for c in df.columns]
    st.session_state["_upload_cache"] = (key, df)
    return df


def _db_dates(conn) -> pd.DataFrame:
    """Jumlah baris RAW per nilai trx_date (apa adanya) + tahun hasil parsing."""
    d = pd.read_sql(text(f"SELECT trx_date, COUNT_BIG(*) AS n FROM {config.RAW_TABLE} "
                         f"GROUP BY trx_date"), conn)
    d["tahun"] = etl.parse_trx_date(d["trx_date"]).dt.year if len(d) else pd.Series(dtype="float")
    return d


def _delete_years(conn, d: pd.DataFrame, years) -> int:
    """Hapus baris RAW yang tanggalnya jatuh pada `years` (dalam transaksi yang sama dengan insert)."""
    vals = d.loc[d["tahun"].isin(list(years)), "trx_date"].tolist()
    if not vals:
        return 0
    stmt = text(f"DELETE FROM {config.RAW_TABLE} WHERE trx_date IN :v").bindparams(
        bindparam("v", expanding=True))
    n = 0
    for i in range(0, len(vals), 1000):
        n += conn.execute(stmt, {"v": vals[i:i + 1000]}).rowcount or 0
    return n


def _preview(df: pd.DataFrame, d_db: pd.DataFrame, mode: str):
    """Tabel pratinjau: apa yang akan terjadi pada tiap tahun sebelum data disimpan."""
    yr_file = etl.parse_trx_date(df["trx_date"]).dt.year
    f_cnt = yr_file.value_counts().sort_index()
    db_cnt = d_db.dropna(subset=["tahun"]).groupby("tahun")["n"].sum() if len(d_db) else pd.Series(dtype="int64")
    rows = []
    for y in sorted(set(f_cnt.index) | set(db_cnt.index)):
        in_f, in_db = y in f_cnt.index, y in db_cnt.index
        if mode == MODE_SEMUA:
            aksi = "Data lama dihapus, diganti file" if in_db and in_f else \
                   "Dihapus (tidak ada di file)" if in_db else "Baru"
        else:
            aksi = "Data lama diganti file" if in_db and in_f else \
                   "Tidak diubah" if in_db else "Baru ditambahkan"
        rows.append({"Tahun": int(y), "Baris di database": int(db_cnt.get(y, 0)),
                     "Baris di file": int(f_cnt.get(y, 0)), "Tindakan": aksi})
    st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
    return int(yr_file.isna().sum()), yr_file


def render():
    ui.header("Data Management", "Upload Raw Log EDC MTI")

    _template_checker()

    with st.container(border=True):
        st.subheader("Upload File")
        st.caption("Pilih file transaksi mentah (.xlsx / .csv). Mitra mengirim data setiap akhir tahun, "
                   "jadi sistem mengganti data **per tahun** agar upload ulang tidak menimbulkan data ganda.")

        f = st.file_uploader("Drag & drop file di sini", type=["xlsx", "csv"])
        mode = st.radio(
            "Mode update data", [MODE_TAHUN, MODE_SEMUA],
            captions=["Data lama pada tahun yang sama dengan isi file diganti; tahun lain tidak disentuh. "
                      "Upload file yang sama berulang kali tetap menghasilkan data yang sama (tidak ganda).",
                      "Semua raw data lama dihapus, lalu diisi dari file ini."])
        ok_hapus = True
        if mode == MODE_SEMUA:
            ok_hapus = st.checkbox("Saya mengerti SEMUA raw data lama akan dihapus.")

        df = None
        if f is not None:
            try:
                df = _read_file(f)
            except Exception as e:
                st.error(f"File tidak dapat dibaca: {e}")

        if df is not None:
            miss = [c for c in config.REQUIRED_COLUMNS if c not in df.columns]
            if miss:
                st.error("Kolom wajib tidak ditemukan: " + ", ".join(miss))
                df = None

        n_bad_date = 0
        if df is not None:
            try:
                ensure_schema_once()
                with get_engine().connect() as conn:
                    d_db = _db_dates(conn)
                st.markdown("**Pratinjau (belum ada yang disimpan)**")
                n_bad_date, _ = _preview(df, d_db, mode)
                st.caption(f"File: {f.name} · {len(df):,} baris")
                if n_bad_date:
                    st.warning(f"{n_bad_date:,} baris tanggalnya tidak terbaca dan TIDAK akan diunggah "
                               "(baris seperti ini pasti ditolak ETL).")
            except Exception as e:
                st.error(f"Gagal membuat pratinjau: {e}")
                df = None

        if st.button("Upload File", type="primary", disabled=(df is None or not ok_hapus)):
            try:
                with st.status("Memproses file ...", expanded=True) as s:
                    data = df.copy()
                    tahun = etl.parse_trx_date(data["trx_date"]).dt.year
                    data = data[tahun.notna()]
                    years = sorted(int(y) for y in tahun.dropna().unique())
                    if data.empty:
                        s.update(label="Validasi gagal", state="error")
                        st.error("Tidak ada baris dengan tanggal yang terbaca.")
                        return

                    for c in config.RAW_COLUMNS:
                        if c not in data.columns:
                            data[c] = None
                    data = data[config.RAW_COLUMNS]
                    data = data.astype(object).where(pd.notna(data), None)

                    engine = get_engine()
                    st.write(f"Menyimpan {len(data):,} baris (tahun {', '.join(map(str, years))}) ...")
                    # Hapus + insert dalam SATU transaksi: gagal di tengah jalan = data lama utuh.
                    with engine.begin() as conn:
                        if mode == MODE_SEMUA:
                            deleted = conn.execute(text(f"DELETE FROM {config.RAW_TABLE}")).rowcount or 0
                        else:
                            deleted = _delete_years(conn, _db_dates(conn), years)
                        data.to_sql("RAW_HISTORY_MERCHANT", conn, schema="dbo",
                                    if_exists="append", index=False, **etl._insert_kwargs(engine))

                    with engine.connect() as conn:
                        after = _db_dates(conn)
                    s.update(label="Upload berhasil!", state="complete")

                st.cache_data.clear()
                st.session_state.pop("_upload_cache", None)
                st.success(f"{len(data):,} baris disimpan. {deleted:,} baris lama pada periode yang sama "
                           f"dihapus/diganti, sehingga tidak ada data ganda.")
                ring = after.dropna(subset=["tahun"]).groupby("tahun")["n"].sum()
                st.write("### Ringkasan RAW Database")
                cols = st.columns(len(ring) + 1)
                cols[0].metric("Total Data", f"{int(after['n'].sum()):,}")
                for col, (y, n) in zip(cols[1:], ring.items()):
                    col.metric(f"Data {int(y)}", f"{int(n):,}")
                st.info("Langkah berikutnya: buka menu **Proses ETL** agar dashboard memakai data terbaru.")

            except Exception as e:
                st.error(f"Terjadi kesalahan saat upload: {e}")

    _alur_sistem()