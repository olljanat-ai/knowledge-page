from knowledge_page import graph, knowledge
from knowledge_page.store import Doc


def add(db, space, uri, *names):
    with db:
        return knowledge.ingest(db, space, Doc(uri, "email", uri, uri, people=[(name, "") for name in names]))


def test_nothing_is_drawn_without_links(db):
    assert graph.draw(db, graph.top(db, [])) is None
    add(db, "work", "a", "Ann Lee")
    assert graph.draw(db, graph.top(db, ["work"])) is None


def test_map_links_what_shares_documents_and_stays_in_the_space(db):
    add(db, "work", "a", "Ann Lee", "Bob Ray")
    add(db, "work", "b", "Carla Diaz", "Dan Fox")
    add(db, "home", "c", "Eve Poe", "Ann Lee")
    drawing = graph.draw(db, graph.top(db, ["work"]))
    assert {node["name"] for node in drawing["nodes"]} == {"Ann Lee", "Bob Ray", "Carla Diaz", "Dan Fox"}
    linked = {frozenset((a["name"], b["name"])) for a, b in drawing["links"]}
    assert linked == {frozenset(("Ann Lee", "Bob Ray")), frozenset(("Carla Diaz", "Dan Fox"))}


def test_a_full_map_is_readable_and_always_the_same(db):
    for i in range(60):
        add(db, "work", str(i), f"Somebody Longname {i % 40}", f"Somebody Longname {i * 7 % 40}", "Hub Person")
    drawing = graph.draw(db, graph.top(db, ["work"]))
    nodes = drawing["nodes"]
    assert len(nodes) == 40
    for node in nodes:
        assert 0 <= node["x"] - node["r"] and node["x"] + node["r"] <= drawing["width"]
        assert 0 <= node["y"] - node["r"] and node["y"] + node["r"] <= drawing["height"]
    circles = [
        (a["name"], b["name"])
        for i, a in enumerate(nodes)
        for b in nodes[i + 1 :]
        if (a["x"] - b["x"]) ** 2 + (a["y"] - b["y"]) ** 2 < (a["r"] + b["r"]) ** 2
    ]
    assert circles == []
    assert graph.draw(db, graph.top(db, ["work"])) == drawing
