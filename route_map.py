from __future__ import annotations

import json
import math
import os
from typing import Any

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.ticker as mticker
import numpy as np


try:
    import cartopy.crs as ccrs
    import cartopy.feature as cfeature
    _HAS_CARTOPY = True
except Exception:
    ccrs = None
    cfeature = None
    _HAS_CARTOPY = False


def _draw_local_geojson(ax, base_dir: str | None) -> bool:
    if not base_dir:
        return False
    candidates = [
        "ne_50m_land.geojson",
        "ne_110m_land.geojson",
        "ne_50m_coastline.geojson",
        "ne_110m_coastline.geojson",
        "coastlines.geojson",
    ]
    search_dirs = [base_dir, os.path.join(base_dir, "data")]
    drew = False
    for d in search_dirs:
        for fn in candidates:
            path = os.path.join(d, fn)
            if not os.path.exists(path):
                continue
            try:
                with open(path, "r", encoding="utf-8") as f:
                    gj = json.load(f)
                feats = gj.get("features") or []
                is_land = "land" in fn
                for feat in feats:
                    geom = feat.get("geometry") or {}
                    gtype = geom.get("type")
                    coords = geom.get("coordinates") or []
                    if gtype == "Polygon":
                        for ring in coords:
                            xs = [p[0] for p in ring]
                            ys = [p[1] for p in ring]
                            if is_land:
                                ax.fill(xs, ys, facecolor="#e9edf2", edgecolor="#94a3b8", linewidth=0.6, zorder=1)
                            else:
                                ax.plot(xs, ys, color="#64748b", linewidth=0.65, zorder=1)
                    elif gtype == "MultiPolygon":
                        for poly in coords:
                            for ring in poly:
                                xs = [p[0] for p in ring]
                                ys = [p[1] for p in ring]
                                if is_land:
                                    ax.fill(xs, ys, facecolor="#e9edf2", edgecolor="#94a3b8", linewidth=0.6, zorder=1)
                                else:
                                    ax.plot(xs, ys, color="#64748b", linewidth=0.65, zorder=1)
                    elif gtype == "LineString":
                        xs = [p[0] for p in coords]
                        ys = [p[1] for p in coords]
                        ax.plot(xs, ys, color="#64748b", linewidth=0.65, zorder=1)
                    elif gtype == "MultiLineString":
                        for line in coords:
                            xs = [p[0] for p in line]
                            ys = [p[1] for p in line]
                            ax.plot(xs, ys, color="#64748b", linewidth=0.65, zorder=1)
                drew = True
                break
            except Exception:
                continue
    return drew


def setup_geo_axes(
    fig,
    rect: list[float],
    min_lat: float,
    max_lat: float,
    min_lon: float,
    max_lon: float,
    base_dir: str | None = None,
) -> tuple[Any, bool]:
    lat_span = max(1.0, max_lat - min_lat)
    lon_span = max(1.0, max_lon - min_lon)
    mean_lat = 0.5 * (min_lat + max_lat)

    use_cartopy = _HAS_CARTOPY
    if use_cartopy:
        ax = fig.add_axes(rect, projection=ccrs.PlateCarree())
        ax.set_extent([min_lon, max_lon, min_lat, max_lat], crs=ccrs.PlateCarree())
        ax.add_feature(cfeature.OCEAN.with_scale("50m"), facecolor="#e8f1f8", zorder=0)
        ax.add_feature(cfeature.LAND.with_scale("50m"), facecolor="#f5f4ef", zorder=0)
        ax.add_feature(cfeature.COASTLINE.with_scale("50m"), linewidth=0.8, edgecolor="#475569", zorder=2)
        ax.add_feature(cfeature.BORDERS.with_scale("50m"), linewidth=0.55, linestyle="--", edgecolor="#64748b", zorder=2)
        gl = ax.gridlines(draw_labels=True, linewidth=0.6, color="#cbd5e1", alpha=0.85, linestyle=":")
        gl.top_labels = False
        gl.right_labels = False
        gl.xlabel_style = {"size": 9, "color": "#334155"}
        gl.ylabel_style = {"size": 9, "color": "#334155"}
    else:
        ax = fig.add_axes(rect)
        ax.set_facecolor("#f8fafc")
        _draw_local_geojson(ax, base_dir=base_dir)
        ax.set_xlim(min_lon, max_lon)
        ax.set_ylim(min_lat, max_lat)
        ax.set_aspect(1.0 / max(0.2, math.cos(math.radians(mean_lat))))

        def _pick_step(span: float) -> float:
            for st in (0.5, 1.0, 2.0, 5.0, 10.0):
                if span / st <= 8.0:
                    return st
            return 10.0

        ax.xaxis.set_major_locator(mticker.MultipleLocator(_pick_step(lon_span)))
        ax.yaxis.set_major_locator(mticker.MultipleLocator(_pick_step(lat_span)))
        ax.xaxis.set_major_formatter(
            mticker.FuncFormatter(lambda x, _: f"{abs(x):.1f}°{'E' if x >= 0 else 'W'}")
        )
        ax.yaxis.set_major_formatter(
            mticker.FuncFormatter(lambda y, _: f"{abs(y):.1f}°{'N' if y >= 0 else 'S'}")
        )
        ax.grid(True, linestyle=":", linewidth=0.7, color="#cbd5e1", alpha=0.95, zorder=1)
        ax.tick_params(labelsize=9, colors="#334155")
        ax.set_xlabel("Долгота", fontsize=10, color="#1e293b", labelpad=5)
        ax.set_ylabel("Широта", fontsize=10, color="#1e293b", labelpad=5)

    for sp in ax.spines.values():
        sp.set_edgecolor("#475569")
        sp.set_linewidth(0.9)

    return ax, use_cartopy


