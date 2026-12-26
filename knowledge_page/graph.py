"""The map: a drawing of how people, projects and topics are connected."""

import sqlite3
from math import sqrt

import networkx as nx
import numpy as np

from .store import marks

WIDTH, HEIGHT = 1000, 560
LINKS = 3  # drawn for each entity, the strongest ones: all of them would be a hairball


def top(db: sqlite3.Connection, spaces: list[str], kind: str = "", limit: int = 40) -> list[sqlite3.Row]:
    """The entities with the most documents."""
    return db.execute(
        f"""SELECT e.*, count(*) AS count FROM entity e JOIN doc_entity ON entity_id = e.id
        WHERE e.space IN ({marks(spaces)}) AND (? = '' OR kind = ?) AND name NOT IN ('Me', 'Others')
        GROUP BY e.id ORDER BY count DESC, name LIMIT ?""",
        (*spaces, kind, kind, limit),
    ).fetchall()


def around(db: sqlite3.Connection, entity_ids: list[int]) -> dict | None:
    """The drawing of these entities."""
    return draw(
        db,
        db.execute(
            f"""SELECT e.*, count(*) AS count FROM entity e JOIN doc_entity ON entity_id = e.id
            WHERE e.id IN ({marks(entity_ids)}) GROUP BY e.id ORDER BY count DESC, name""",
            entity_ids,
        ).fetchall(),
    )


def shared_documents(db: sqlite3.Connection, ids: list[int]) -> np.ndarray:
    """How many documents each pair shares. A matrix product: SQL needs seconds for a large archive."""
    rows = db.execute(f"SELECT doc_id, entity_id FROM doc_entity WHERE entity_id IN ({marks(ids)})", ids)
    pairs = np.array([tuple(row) for row in rows], dtype=np.int64).reshape(-1, 2)
    docs, row = np.unique(pairs[:, 0], return_inverse=True)
    found = np.zeros((len(docs), len(ids)), dtype=np.float32)
    column = {entity_id: i for i, entity_id in enumerate(ids)}
    found[row, [column[entity_id] for entity_id in pairs[:, 1].tolist()]] = 1
    return found.T @ found


def draw(db: sqlite3.Connection, entities: list) -> dict | None:
    """Positions for the entities and their strongest links, or None when there is nothing to connect."""
    count = {row["id"]: row["count"] for row in entities}
    ids = list(count)
    shared = shared_documents(db, ids)
    # Compared with all their documents, so that a busy entity does not win everywhere.
    weight = {
        (a, b): shared[i, j] / sqrt(count[a] * count[b])
        for i, a in enumerate(ids)
        for j, b in enumerate(ids[i + 1 :], i + 1)
        if shared[i, j]
    }
    if not weight:
        return None
    graph = nx.Graph()
    graph.add_nodes_from(ids)
    for entity_id in ids:
        mine = sorted((pair for pair in weight if entity_id in pair), key=lambda pair: (-weight[pair], pair))
        graph.add_edges_from(mine[:LINKS])
    drawn = list(graph.edges)
    # Faint links from everything to everything keep separate groups on the page.
    pull = nx.complete_graph(ids)
    nx.set_edge_attributes(pull, 0.03, "weight")
    pull.add_weighted_edges_from((a, b, 1) for a, b in drawn)
    layout = nx.spring_layout(pull, k=1.6 / sqrt(len(ids)), iterations=150, seed=1)

    old = {row[0] for row in db.execute("SELECT entity_id FROM deprecated")}
    most = max(count.values())
    nodes = [
        {
            **dict(row),
            "x": WIDTH / 2 + float(layout[row["id"]][0]) * WIDTH * 0.45,
            "y": HEIGHT / 2 + float(layout[row["id"]][1]) * HEIGHT * 0.42,
            "r": round(11 + 13 * sqrt(row["count"] / most)),
            "deprecated": row["id"] in old,
            "label": row["name"] if len(row["name"]) <= 22 else row["name"][:21] + "…",
        }
        for row in entities
    ]
    spread(nodes)
    at = {node["id"]: node for node in nodes}
    return {"width": WIDTH, "height": HEIGHT, "nodes": nodes, "links": [(at[a], at[b]) for a, b in drawn]}


def spread(nodes: list[dict]) -> None:
    """Move nodes apart until neither circles nor the labels below them overlap."""
    for node in nodes:
        node["w"] = max(node["r"], len(node["label"]) * 3.9) + 5  # half of the width
    for _ in range(300):
        moved = False
        for i, a in enumerate(nodes):
            for b in nodes[i + 1 :]:
                dx, dy = b["x"] - a["x"], b["y"] - a["y"]
                over_x = a["w"] + b["w"] - abs(dx)
                over_y = a["r"] + b["r"] + 22 - abs(dy)
                if over_x <= 0 or over_y <= 0:
                    continue
                moved = True
                axis, push = ("x", over_x) if over_x < over_y * 1.5 else ("y", over_y)
                sign = 1 if (dx if axis == "x" else dy) >= 0 else -1
                a[axis] -= sign * push / 2
                b[axis] += sign * push / 2
        for node in nodes:
            node["x"] = min(max(node["x"], node["w"]), WIDTH - node["w"])
            node["y"] = min(max(node["y"], node["r"] + 4), HEIGHT - node["r"] - 22)
        if not moved:
            break
    for node in nodes:
        node["x"], node["y"] = round(node["x"]), round(node["y"])
