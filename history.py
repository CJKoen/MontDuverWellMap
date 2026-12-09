"""Per-well history used by the map's cross-company Pairs view.

Adds, for every mapped well:
  * landing depth below sea level (AER ST37 kelly-bushing elevation minus max TVD)
  * lateral heading (surface hole to bottom hole)
  * first production month, and oil/BOE/producing days over its first 6 and 12 months
  * oil/BOE/producing days over the map window (calendar basis, for older wells)
  * its first 24 months of BOE and oil, for side-by-side curves

Petrinex's public API only serves volumetrics from 2022-01, so "first 6/12 months" is known
only for wells that started producing in 2022-02 or later. Raw monthly files are filtered to
Montney/Duvernay wells and kept as small parquet files; the large CSVs are deleted.
"""
from __future__ import annotations

import glob
import os
import shutil

import numpy as np
import pandas as pd

import pipeline as P

HIST_START = "2022-01"


def _month_volumes(m: str, keep: set, cache: str) -> pd.DataFrame | None:
    fdir = os.path.join(cache, "vol_filtered")
    os.makedirs(fdir, exist_ok=True)
    fp = os.path.join(fdir, f"{m}.pkl")
    if os.path.exists(fp):
        return pd.read_pickle(fp)
    raw_dir = os.path.join(cache, "volumetrics", m)
    had_raw = os.path.isdir(raw_dir)
    try:
        path = P.petrinex_csv(f"{P.PETRINEX}/Vol/{m}/CSV", raw_dir)
    except FileNotFoundError:
        return None
    v = pd.read_csv(path, dtype=str, usecols=["ActivityID", "ProductID", "FromToID",
                                              "FromToIDType", "Volume", "Hours"])
    v = v[(v.ActivityID == "PROD") & (v.FromToIDType == "WI") & v.FromToID.isin(keep)]
    v = v[["FromToID", "ProductID", "Volume", "Hours"]].copy()
    v["Volume"] = pd.to_numeric(v.Volume, errors="coerce").fillna(0.0)
    v["Hours"] = pd.to_numeric(v.Hours, errors="coerce")
    v.to_pickle(fp)
    if not had_raw and m < "2024-01":  # keep the cache the main map uses; drop old raw files
        shutil.rmtree(raw_dir, ignore_errors=True)
    return v


def monthly_history(keep: set, end: str, cache: str) -> pd.DataFrame:
    rows = []
    for m in [str(p) for p in pd.period_range(HIST_START, end, freq="M")]:
        v = _month_volumes(m, keep, cache)
        if v is None:
            P.log(f"  history {m}: not published, skipped")
            continue
        piv = v.pivot_table(index="FromToID", columns="ProductID", values="Volume",
                            aggfunc="sum", fill_value=0.0)
        for c in ("OIL", "GAS", "COND"):
            if c not in piv:
                piv[c] = 0.0
        hrs = v.groupby("FromToID").Hours.max()
        d = pd.DataFrame({
            "Oil": piv.OIL * P.BBL_PER_M3,
            "BOE": piv.OIL * P.BBL_PER_M3 + piv.COND * P.BBL_PER_M3 + piv.GAS * P.MCF_PER_E3M3 / P.MCF_PER_BOE,
        })
        d["Hours"] = hrs.reindex(d.index)
        d["Month"] = m
        rows.append(d.reset_index().rename(columns={"FromToID": "WellID"}))
    return pd.concat(rows, ignore_index=True)


def kb_elevation(cache: str) -> pd.Series:
    import pyogrio
    from pyogrio.raw import read
    gdb = glob.glob(os.path.join(cache, "st37", "**", "*.gdb"), recursive=True)[0]
    name = next(n for n, _ in pyogrio.list_layers(gdb) if "Bottom_Hole" in n)
    meta, _f, _g, vals = read(gdb, layer=name, columns=["Well_UWI", "Kelly_Bushing_Elevation",
                                                        "Ground_Elevation"], read_geometry=False)
    df = pd.DataFrame({k: v for k, v in zip(meta["fields"], vals)}).drop_duplicates("Well_UWI")
    kb = pd.to_numeric(df.Kelly_Bushing_Elevation, errors="coerce")
    gr = pd.to_numeric(df.Ground_Elevation, errors="coerce")
    kb = kb.where(kb > 0, gr + 4)  # fall back to ground + typical rig height
    return pd.Series(kb.values, index=df.Well_UWI)


def heading(sh, bh):
    if not bh:
        return None
    dy = bh[0] - sh[0]
    dx = (bh[1] - sh[1]) * np.cos(np.radians(sh[0]))
    return round(float(np.degrees(np.arctan2(dx, dy))) % 180)  # undirected: 0-179


def enrich(wells_json: list[dict], months: list[str], cache: str) -> None:
    P.log("Step 3b  Well history for cross-company pairs")
    keep = {w["id"] for w in wells_json}
    h = monthly_history(keep, months[-1], cache)
    kb = kb_elevation(cache)
    first_avail = h.Month.min()
    win = set(months)
    by = {wid: g.sort_values("Month") for wid, g in h.groupby("WellID")}
    for w in wells_json:
        w["az"] = heading(w["sh"], w["bh"])
        e = kb.get(w["u"])
        w["ss"] = round(float(e) - w["tvd"]) if e is not None and not np.isnan(e) and w["tvd"] else None
        g = by.get(w["id"])
        w["ft"] = None
        if g is None:
            continue
        g = g[g.BOE > 0]
        if g.empty:
            continue
        ft = g.Month.iloc[0]
        days = (g.Hours.fillna(0) / 24).clip(upper=31)
        # Window (calendar) basis
        inw = g.Month.isin(win)
        w["yo"], w["yb"], w["yd"] = round(g.Oil[inw].sum()), round(g.BOE[inw].sum()), round(days[inw].sum(), 1)
        if ft == first_avail:
            continue  # started before public history: first-N-month basis unknown
        w["ft"] = ft
        start = pd.Period(ft, "M")
        idx = [str(start + i) for i in range(24)]
        s = g.set_index("Month").reindex(idx)
        sd = (s.Hours.fillna(0) / 24).clip(upper=31)
        avail = [m <= months[-1] for m in idx]
        n_av = sum(avail)
        w["c"] = [None if not a else round(x) for x, a in zip(s.BOE.fillna(0), avail)][:n_av]
        w["co"] = [None if not a else round(x) for x, a in zip(s.Oil.fillna(0), avail)][:n_av]
        for n in (6, 12):
            if n_av >= n:
                w[f"o{n}"] = round(s.Oil.iloc[:n].fillna(0).sum())
                w[f"b{n}"] = round(s.BOE.iloc[:n].fillna(0).sum())
                w[f"d{n}"] = round(sd.iloc[:n].sum(), 1)
    n12 = sum(1 for w in wells_json if "b12" in w)
    P.log(f"  {n12:,} wells have a full first 12 months (first production 2022-02 or later)")
