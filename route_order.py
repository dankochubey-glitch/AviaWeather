"""Merge overlapping screenshot rows without guessing their relative order."""
from collections import defaultdict
import math

def merge_pages(pages):
    nodes, edges, anchors, warnings = {}, defaultdict(set), {}, []
    for page in pages:
        keys = []
        for name, lat, lon, remaining in page:
            name = name.upper()
            key = next((k for k in nodes if k[0] == name and abs(k[1]-lat)<.012 and abs(k[2]-lon)<.012), None)
            if key is None:
                key = (name, lat, lon)
                if any(k[0] == name for k in nodes):
                    warnings.append(f"Разные координаты точки {name}; проверь скрины.")
                nodes[key] = len(nodes)
            if remaining is not None:
                if key in anchors and abs(anchors[key]-remaining)>3:
                    warnings.append(f"Разные удаления точки {name}; проверь скрины.")
                else:
                    anchors[key] = remaining
            if not keys or keys[-1] != key:
                keys.append(key)
        for a,b in zip(keys,keys[1:]):
            if a != b:
                edges[a].add(b)
    # First column decreases to zero at STAR; do NOT sort unnumbered SID/STAR
    # rows by name/distance. Their order comes from page adjacency/overlap.
    ordered = sorted(anchors, key=lambda k: -anchors[k])
    for a,b in zip(ordered,ordered[1:]):
        if anchors[a] - anchors[b] > 1:
            edges[a].add(b)
    indegree = {k:0 for k in nodes}
    for targets in edges.values():
        for k in targets:
            indegree[k] += 1
    result = []
    while len(result)<len(nodes):
        available = [k for k in nodes if indegree[k]==0 and k not in result]
        if not available:
            warnings.append("Порядок точек противоречив. Пришли скрины заново по ходу маршрута.")
            return [], list(dict.fromkeys(warnings))
        if len(available)>1:
            warnings.append("Не удалось однозначно определить порядок страниц. Пришли скрины по ходу маршрута с перекрытием соседних страниц.")
        a = min(available,key=lambda k:nodes[k])
        result.append(a)
        for b in edges[a]:
            indegree[b]-=1
    return result, list(dict.fromkeys(warnings))
