from datetime import date

import streamlit as st
from fpdf import FPDF

from src import kpi, ui


def _pdf(title, rows) -> bytes:
    p = FPDF(); p.add_page()
    p.set_font("Helvetica", "B", 16); p.cell(0, 10, title, new_x="LMARGIN", new_y="NEXT")
    p.set_font("Helvetica", size=11)
    for k, v in rows:
        p.cell(80, 8, k); p.cell(0, 8, v, new_x="LMARGIN", new_y="NEXT")
    return bytes(p.output())


def _tahun_lalu(d: date) -> date:
    """Tanggal yang sama di tahun sebelumnya (29 Februari -> 28 Februari).
    Sebelumnya hari dipotong ke 28 sehingga 31 Des menjadi 28 Des dan growth tidak sama dengan dashboard."""
    try:
        return d.replace(year=d.year - 1)
    except ValueError:
        return d.replace(year=d.year - 1, day=28)


def _tgl(d: date) -> str:
    return d.strftime("%d/%m/%Y")


def render():
    ui.header("Reporting", "Laporan KPI")
    with st.container(border=True):
        st.subheader("Export Laporan")
        c1, c2, c3 = st.columns(3)
        d1 = c1.date_input("Periode awal", date(2025, 1, 1))
        d2 = c2.date_input("Periode akhir", date(2025, 12, 31))
        try:
            regs = kpi.regions()
        except Exception:
            regs = []
        wil = c3.selectbox("Wilayah", ["Semua Wilayah"] + regs)
        w = None if wil == "Semua Wilayah" else wil

    if d1 > d2:
        st.warning("Periode awal harus sebelum atau sama dengan periode akhir.")
        return

    try:
        f = kpi.F(d1, d2, w)
        prev = kpi.F(_tahun_lalu(d1), _tahun_lalu(d2), w)
        sales, appr = kpi.total_sales(f), kpi.approval_rate(f)
        g = kpi.sales_growth(sales, kpi.total_sales(prev))
        trx = int(kpi.card_distribution(f)["n"].sum())
    except Exception:
        st.info("Data Mart belum tersedia."); return

    # Semua angka lewat ui.num / ui.pct / ui.rupiah_short supaya sama dengan dashboard
    rows = [("Total Transaksi", ui.num(trx)),
            ("Total Sales Volume", ui.rupiah_short(sales)),
            ("Approval Rate", "n/a" if appr is None else ui.pct(appr)),
            ("Sales Growth (YoY)", "n/a" if g is None else ui.pct(g, 2, True))]
    with st.container(border=True):
        st.markdown(f"**Business Intelligence Report** — {_tgl(d1)} s/d {_tgl(d2)}")
        for col, (k, v) in zip(st.columns(4), rows):
            col.metric(k, v)
    st.download_button("⭳ Download PDF",
                       _pdf(f"Business Intelligence Report {_tgl(d1)} - {_tgl(d2)}", rows),
                       "laporan_bi.pdf", "application/pdf", type="primary")