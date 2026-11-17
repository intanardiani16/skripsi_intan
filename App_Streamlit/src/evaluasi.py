"""Evaluasi Sistem: dipakai oleh views/report.py (evaluate, STATUS_ICON) dan
views/dashboard.py (render_panel).

evaluate() mengevaluasi SELURUH Data Mart (tidak mengikuti filter periode) dan mengembalikan:
    {
      "ringkas": {"skor", "lulus", "perhatian", "gagal", "waktu"},
      "checks" : DataFrame[Kategori, Uji, Harapan, Hasil, Status]   (Status: Lulus/Perhatian/Gagal)
      "tahun"  : DataFrame[tahun, transaksi, sales, approval, bulan_terisi, hari, kalender, cakupan_hari]
    }

Cakupan pengujian:
  1. Template upload      : uji otomatis kpi.validate_template dengan data sintetis.
  2. Integritas Data Mart : orphan key, sales kosong/negatif, status kosong, MID ganda.
  3. Kelengkapan data     : tahun berurutan, bulan terisi, approval per tahun, waktu query agregasi.
  4. Konsistensi rumus KPI: Rumus 1 (growth), 2 (kontribusi), 3 (approval), total bulanan, RFM.

Hasil di-cache (TTL) karena halaman Laporan memanggilnya di setiap rerun; cache ikut
dikosongkan oleh db.sync_cache() / tombol 'Muat ulang' bila isi database berubah.
Query memakai NOLOCK: jangan hitung ulang saat Proses ETL sedang berlangsung.
"""
import calendar
import time
from datetime import date

import pandas as pd
import streamlit as st

from src import kpi

FACT, NL, HINT, TTL = kpi.FACT, kpi.NL, kpi._HINT, kpi.TTL
TARGET_DETIK = 10.0         # batas waktu query agregasi dianggap baik
TOL = 1.0                   # toleransi selisih rupiah (pembulatan float)

LULUS, PERHATIAN, GAGAL = "Lulus", "Perhatian", "Gagal"
STATUS_ICON = {LULUS: "✅ Lulus", PERHATIAN: "⚠️ Perhatian", GAGAL: "❌ Gagal"}
KOLOM_TAHUN = ["tahun", "transaksi", "sales", "approval",
               "bulan_terisi", "hari", "kalender", "cakupan_hari"]


def _c(kategori: str, uji: str, harapan: str, hasil, ok: bool, warn: bool = False) -> dict:
    """Satu baris hasil pengujian. warn=True: kegagalan dianggap 'Perhatian', bukan 'Gagal'."""
    return {"Kategori": kategori, "Uji": str(uji), "Harapan": str(harapan), "Hasil": str(hasil),
            "Status": LULUS if ok else (PERHATIAN if warn else GAGAL)}


# ------------------------------------------------------- 1. validasi template
def _base_frame() -> pd.DataFrame:
    r = {c: "x" for c in kpi.TEMPLATE_COLUMNS}
    r.update({"MID": "M001", "merchant_name_alz": "Toko A", "trx_date": "2024-01-02",
              "trx_time": "10:00:00", "regional_performance": "Jawa Barat",
              "card_type": "Debit", "status_trx": "Approved", "sales_volume": "150000"})
    return pd.DataFrame([r])


def _test_template() -> list[dict]:
    k = "Template upload"
    out = []

    res = kpi.validate_template(_base_frame())
    out.append(_c(k, "File sesuai template", "Diterima", "Diterima" if res.ok else "Ditolak", res.ok))

    res = kpi.validate_template(_base_frame().drop(columns=["TID"]))
    out.append(_c(k, "Kolom TID hilang", "Ditolak", "Ditolak" if not res.ok else "Diterima",
                  (not res.ok) and res.missing == ["TID"]))

    res = kpi.validate_template(_base_frame().rename(columns={"MID": "mid"}))
    out.append(_c(k, "Nama kolom 'mid' (huruf kecil)", "Ditolak", "Ditolak" if not res.ok else "Diterima",
                  (not res.ok) and res.wrong_name == {"mid": "MID"}))

    res = kpi.validate_template(_base_frame().rename(columns={"MID": "MID "}))
    out.append(_c(k, "Nama kolom 'MID ' (ada spasi)", "Ditolak", "Ditolak" if not res.ok else "Diterima",
                  not res.ok))

    df = _base_frame(); df["kolom_baru"] = "1"
    res = kpi.validate_template(df)
    out.append(_c(k, "Kolom tambahan di luar template", "Diterima + peringatan",
                  ("Diterima" if res.ok else "Ditolak") + f", {len(res.warnings)} peringatan",
                  res.ok and res.extra == ["kolom_baru"] and len(res.warnings) >= 1))

    df = _base_frame(); df["sales_volume"] = "abc"
    res = kpi.validate_template(df)
    out.append(_c(k, "sales_volume bukan angka", "Ditolak", "Ditolak" if not res.ok else "Diterima",
                  not res.ok))

    df = _base_frame(); df["MID"] = ""
    res = kpi.validate_template(df)
    out.append(_c(k, "MID kosong", "Ditolak", "Ditolak" if not res.ok else "Diterima", not res.ok))

    df = _base_frame()[list(reversed(kpi.TEMPLATE_COLUMNS))]
    res = kpi.validate_template(df)
    out.append(_c(k, "Urutan kolom berbeda", "Diterima + peringatan",
                  ("Diterima" if res.ok else "Ditolak") + f", {len(res.warnings)} peringatan",
                  res.ok and len(res.warnings) >= 1))

    out.append(_c(k, "Jumlah kolom template", "22 kolom", f"{len(kpi.TEMPLATE_COLUMNS)} kolom",
                  len(kpi.TEMPLATE_COLUMNS) == 22))
    return out


# --------------------------------------------------------- 2. integritas data
def _scalar(sql: str) -> int:
    return int(kpi._q(sql)["n"][0])


def _test_integritas() -> list[dict]:
    k = "Integritas Data Mart"
    out = []
    checks = [
        ("Jumlah baris FACT_TRANSAKSI_EDC", "> 0",
         f"SELECT COUNT_BIG(*) n FROM {FACT} f {NL}", lambda n: n > 0, False),
        ("FACT tanpa pasangan di DIM_MERCHANT", "0",
         f"SELECT COUNT_BIG(*) n FROM {FACT} f {NL} LEFT JOIN dbo.DIM_MERCHANT m {NL} "
         f"ON m.merchant_key = f.merchant_key WHERE m.merchant_key IS NULL{HINT}", lambda n: n == 0, False),
        ("FACT tanpa pasangan di DIM_WAKTU", "0",
         f"SELECT COUNT_BIG(*) n FROM {FACT} f {NL} LEFT JOIN dbo.DIM_WAKTU w {NL} "
         f"ON w.date_key = f.date_key WHERE w.date_key IS NULL{HINT}", lambda n: n == 0, False),
        ("FACT tanpa pasangan di DIM_KARTU", "0",
         f"SELECT COUNT_BIG(*) n FROM {FACT} f {NL} LEFT JOIN dbo.DIM_KARTU c {NL} "
         f"ON c.card_key = f.card_key WHERE c.card_key IS NULL{HINT}", lambda n: n == 0, False),
        ("sales_volume NULL atau negatif", "0",
         f"SELECT COUNT_BIG(*) n FROM {FACT} f {NL} "
         f"WHERE f.sales_volume IS NULL OR f.sales_volume < 0{HINT}", lambda n: n == 0, True),
        ("status_trx NULL atau kosong", "0",
         f"SELECT COUNT_BIG(*) n FROM {FACT} f {NL} "
         f"WHERE f.status_trx IS NULL OR LTRIM(RTRIM(f.status_trx)) = ''{HINT}", lambda n: n == 0, True),
        ("MID ganda di DIM_MERCHANT", "0",
         f"SELECT COUNT_BIG(*) n FROM (SELECT MID FROM dbo.DIM_MERCHANT {NL} "
         f"GROUP BY MID HAVING COUNT(*) > 1) d{HINT}", lambda n: n == 0, True),
    ]
    for uji, harapan, sql, rule, warn_only in checks:
        try:
            n = _scalar(sql)
            out.append(_c(k, uji, harapan, f"{n:,}", rule(n), warn=warn_only))
        except Exception as e:
            out.append(_c(k, uji, harapan, f"Error: {e}", False))
    return out


# ------------------------------------------------- 3. kelengkapan data / tahun
def _tahun_df() -> pd.DataFrame:
    """Ringkasan per tahun dalam satu query (satu kali scan FACT)."""
    df = kpi._q(f"""
        SELECT w.tahun AS tahun,
               COUNT_BIG(*) AS transaksi,
               CAST(COALESCE(SUM(CASE WHEN f.status_trx = 'Approved' THEN f.sales_volume ELSE 0 END), 0)
                    AS FLOAT) AS sales,
               CAST(SUM(CASE WHEN f.status_trx = 'Approved' THEN 1 ELSE 0 END) AS FLOAT) * 100.0
                    / NULLIF(COUNT_BIG(*), 0) AS approval,
               COUNT(DISTINCT MONTH(w.tanggal)) AS bulan_terisi,
               COUNT(DISTINCT w.tanggal) AS hari
        FROM {FACT} f {NL}
        JOIN dbo.DIM_WAKTU w {NL} ON w.date_key = f.date_key
        GROUP BY w.tahun
        ORDER BY w.tahun{HINT}""")
    if df.empty:
        return pd.DataFrame(columns=KOLOM_TAHUN)
    df["tahun"] = df["tahun"].astype(int)
    for c in ("transaksi", "bulan_terisi", "hari"):
        df[c] = df[c].fillna(0).astype(int)
    for c in ("sales", "approval"):
        df[c] = df[c].astype(float).fillna(0.0)
    df["kalender"] = df["tahun"].map(lambda y: 366 if calendar.isleap(int(y)) else 365)
    df["cakupan_hari"] = df["hari"] / df["kalender"] * 100
    return df[KOLOM_TAHUN]


def _test_tahun(tahun: pd.DataFrame, yrs: list[int]) -> list[dict]:
    k = "Kelengkapan data"
    out = []
    if yrs:
        semua = set(range(int(min(yrs)), int(max(yrs)) + 1))
        hilang = sorted(semua - set(map(int, yrs)))
        out.append(_c(k, "Tahun berurutan tanpa celah", "Tidak ada tahun hilang",
                      "Lengkap" if not hilang else "Hilang: " + ", ".join(map(str, hilang)),
                      not hilang, warn=True))
    for t in tahun.itertuples(index=False):
        out.append(_c(k, f"Bulan terisi tahun {int(t.tahun)}", "12/12 bulan",
                      f"{int(t.bulan_terisi)}/12 bulan", int(t.bulan_terisi) == 12, warn=True))
        out.append(_c(k, f"Approval rate tahun {int(t.tahun)}", "0 - 100%",
                      f"{t.approval:.2f}%", 0 <= t.approval <= 100))
    return out


# ------------------------------------------------------------ 4. rumus KPI
def _test_kpi(y: int) -> list[dict]:
    k = f"Konsistensi KPI ({y})"
    out = []
    f = kpi.F(date(y, 1, 1), date(y, 12, 31))

    # Rumus 1 (fungsi murni, tanpa DB)
    g = kpi.sales_growth(110.0, 100.0)
    out.append(_c(k, "Rumus 1: growth(110, 100)", "10%", f"{g}%", g is not None and abs(g - 10) < 1e-9))
    gneg = kpi.sales_growth(80.0, 100.0)
    out.append(_c(k, "Rumus 1: growth(80, 100)", "-20%", f"{gneg}%", gneg is not None and abs(gneg + 20) < 1e-9))
    g0 = kpi.sales_growth(5.0, 0.0)
    out.append(_c(k, "Rumus 1: pembanding bernilai 0", "None (tanpa error)", g0, g0 is None))

    try:
        total = kpi.total_sales(f)
        out.append(_c(k, "Total sales approved", ">= 0", f"Rp {total:,.0f}", total >= 0))

        reg = kpi.regional_contribution(f)
        s_pct = float(reg["pct"].sum()) if not reg.empty else 0.0
        out.append(_c(k, "Rumus 2: jumlah kontribusi wilayah", "100%", f"{s_pct:.4f}%",
                      total == 0 or abs(s_pct - 100) < 0.01))
        s_reg = float(reg["sales"].sum()) if not reg.empty else 0.0
        out.append(_c(k, "Sales per wilayah vs total sales", "Selisih <= Rp 1",
                      f"Selisih Rp {abs(s_reg - total):,.2f}", abs(s_reg - total) <= TOL))

        appr = kpi.approval_rate(f)
        out.append(_c(k, "Rumus 3: approval rate", "0 - 100%",
                      "n/a" if appr is None else f"{appr:.2f}%", appr is None or 0 <= appr <= 100))

        mon = kpi.monthly_sales(f)
        s_mon = float(mon["sales"].sum()) if not mon.empty else 0.0
        out.append(_c(k, "Jumlah sales bulanan vs total tahunan", "Selisih <= Rp 1",
                      f"Selisih Rp {abs(s_mon - total):,.2f}", abs(s_mon - total) <= TOL))

        cards = kpi.card_distribution(f)
        jenis = sorted(map(str, cards["card_type"].tolist()))
        out.append(_c(k, "Jenis kartu pada distribusi", "Debit / Credit",
                      ", ".join(jenis) or "-", set(jenis) <= {"Debit", "Credit"}, warn=True))

        act, inact = kpi.merchant_activity(f)
        n_dim = _scalar(f"SELECT COUNT(*) n FROM dbo.DIM_MERCHANT {NL}")
        out.append(_c(k, "Merchant aktif + tidak aktif", f"= {n_dim:,} (DIM_MERCHANT)",
                      f"{act:,} + {inact:,} = {act + inact:,}", act + inact == n_dim, warn=True))

        df = kpi.rfm(f)
        if df.empty:
            out.append(_c(k, "RFM: data tersedia", "Ada merchant", "Kosong", False, warn=True))
        else:
            skor_ok = all(df[c].between(1, 3).all() for c in ("R", "F", "M"))
            out.append(_c(k, "RFM: skor R, F, M", "Bernilai 1 - 3", f"{len(df):,} merchant", skor_ok))
            seg = sorted(set(df["segmen"]))
            out.append(_c(k, "RFM: segmen", "Champion/Loyal/Potensial/Dormant", ", ".join(seg),
                          set(seg) <= {"Champion", "Loyal", "Potensial", "Dormant"}))
            out.append(_c(k, "RFM: recency minimum", ">= 0", f"{int(df['recency'].min())}",
                          bool((df["recency"] >= 0).all())))
    except Exception as e:
        out.append(_c(k, "Eksekusi query KPI", "Berhasil", f"Error: {e}", False))
    return out


# ------------------------------------------------------------------ evaluate
@st.cache_data(ttl=TTL, show_spinner="Menghitung evaluasi sistem...")
def evaluate() -> dict:
    """Jalankan seluruh pengujian. Tidak pernah raise: kegagalan dicatat sebagai baris 'Gagal'."""
    rows = _test_template()
    tahun = pd.DataFrame(columns=KOLOM_TAHUN)

    yrs: list[int] = []
    try:
        yrs = [int(y) for y in kpi.years()]
    except Exception as e:
        rows.append(_c("Data Mart", "Koneksi & pembacaan DIM_WAKTU", "Berhasil", f"Error: {e}", False))
    else:
        if not yrs:
            rows.append(_c("Data Mart", "Data Mart berisi data", ">= 1 tahun", "Kosong", False, warn=True))

    if yrs:
        rows += _test_integritas()

        t0 = time.perf_counter()
        try:
            tahun = _tahun_df()
            dt = time.perf_counter() - t0
            rows.append(_c("Kelengkapan data", "Waktu query agregasi per tahun",
                           f"<= {TARGET_DETIK:.0f} detik", f"{dt:.2f} detik", dt <= TARGET_DETIK, warn=True))
        except Exception as e:
            rows.append(_c("Kelengkapan data", "Query agregasi per tahun", "Berhasil", f"Error: {e}", False))

        rows += _test_tahun(tahun, yrs)
        rows += _test_kpi(yrs[-1])

    checks = pd.DataFrame(rows, columns=["Kategori", "Uji", "Harapan", "Hasil", "Status"])
    total = len(checks)
    lulus = int((checks["Status"] == LULUS).sum())
    ringkas = {
        "skor": (lulus / total * 100) if total else 0.0,
        "lulus": lulus,
        "perhatian": int((checks["Status"] == PERHATIAN).sum()),
        "gagal": int((checks["Status"] == GAGAL).sum()),
        "waktu": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    return {"ringkas": ringkas, "checks": checks, "tahun": tahun}


# ------------------------------------------------------------------------ UI
def render_panel():
    """Tab 'Evaluasi Sistem' di Dashboard."""
    st.markdown("### Evaluasi Sistem")
    st.caption("Evaluasi mencakup seluruh Data Mart (tidak mengikuti filter Tahun/Wilayah/Kartu). "
               "Jangan hitung ulang saat Proses ETL sedang berlangsung (query memakai NOLOCK).")

    if st.button("↻ Hitung ulang evaluasi", key="eval_recalc"):
        evaluate.clear()
        st.rerun()

    try:
        ev = evaluate()
    except Exception as e:
        st.error(f"Evaluasi sistem tidak dapat dihitung: {e}")
        return

    r, ck, tahun = ev["ringkas"], ev["checks"], ev["tahun"]
    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Skor evaluasi", f"{r['skor']:.0f}%")
    m2.metric("Lulus", r["lulus"])
    m3.metric("Perhatian", r["perhatian"])
    m4.metric("Gagal", r["gagal"])
    st.caption(f"Dihitung: {r['waktu']} | Skor = pengujian Lulus / total pengujian "
               f"({len(ck)} pengujian).")
    st.divider()

    show = ck.copy()
    show["Status"] = show["Status"].map(STATUS_ICON)
    for kategori in show["Kategori"].drop_duplicates():
        st.markdown(f"#### {kategori}")
        st.dataframe(show[show["Kategori"] == kategori][["Uji", "Harapan", "Hasil", "Status"]],
                     hide_index=True, width="stretch")

    if not tahun.empty:
        st.markdown("#### Kelengkapan data per tahun")
        st.dataframe(
            tahun.rename(columns={
                "tahun": "Tahun", "transaksi": "Transaksi", "sales": "Sales (approved)",
                "approval": "Approval %", "bulan_terisi": "Bulan terisi",
                "hari": "Hari ada trx", "kalender": "Hari kalender", "cakupan_hari": "Cakupan hari %"}),
            hide_index=True, width="stretch")

    st.download_button("⬇ Unduh hasil evaluasi (CSV)",
                       data=ck.to_csv(index=False).encode("utf-8-sig"),
                       file_name="hasil_evaluasi_sistem.csv", mime="text/csv",
                       key="eval_download")