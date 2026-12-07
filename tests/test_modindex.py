import gzip
import json
import time

from lynxlauncher.modindex import ModIndex, compact


def pkg(owner, name, version="1.0.0", downloads=10, updated="2026-11-01T00:00:00Z", cats=("Tools",), desc="", dep=False,
        deps=()):
    return {"owner": owner, "name": name, "full_name": f"{owner}-{name}", "package_url": f"https://x/{owner}/{name}/",
            "date_updated": updated, "date_created": updated, "rating_score": downloads // 10, "is_deprecated": dep,
            "has_nsfw_content": False, "categories": list(cats),
            "versions": [{"version_number": version, "description": desc or f"{name} does things",
                          "icon": f"https://gcdn/{name}.png", "downloads": downloads, "dependencies": list(deps)},
                         {"version_number": "0.1.0", "downloads": 5}]}


def fake_site(packages_by_backend):
    def get_bytes(url, limit=None):
        for backend, pkgs in packages_by_backend.items():
            host = "hexium" if backend == "hexium" else "thunderstore"
            if host in url and url.endswith("package-listing-index/"):
                return gzip.compress(json.dumps([f"https://{host}/chunk0"]).encode())
            if url == f"https://{host}/chunk0":
                return gzip.compress(json.dumps(pkgs).encode())
        raise OSError("404")
    return get_bytes


def test_compact_sums_downloads_and_uses_newest_version():
    e = compact("thunderstore", pkg("A", "Mod", "2.0.0", downloads=100, deps=["X-Y-1.0.0"]))
    assert e["id"] == "A-Mod" and e["v"] == "2.0.0" and e["dl"] == 105 and e["deps"] == ["X-Y-1.0.0"]
    assert compact("thunderstore", {"full_name": "A-B", "versions": []}) is None


def test_index_loads_searches_and_caches(tmp_path):
    get = fake_site({
        "thunderstore": [pkg("ValheimModding", "Jotunn", downloads=9000, cats=("Libraries",)),
                         pkg("Azumatt", "AzuCraftyBoxes", downloads=500, desc="craft from nearby chests"),
                         pkg("Old", "Thing", downloads=99999, dep=True)],
        "hexium": [pkg("Hex", "Crafty_Stuff", downloads=50, updated="2026-12-05T00:00:00Z")],
    })
    idx = ModIndex(tmp_path / "cache", get)
    idx.ensure()
    for _ in range(100):
        if not any(s.loading for s in idx.sites.values()):
            break
        time.sleep(0.02)
    total, items = idx.search()
    assert total == 3 and [e["id"] for e in items] == ["ValheimModding-Jotunn", "Azumatt-AzuCraftyBoxes", "Hex-Crafty_Stuff"]
    assert idx.search(deprecated=True)[0] == 4
    # words match name, owner, description; name matches rank first
    assert [e["id"] for e in idx.search("crafty")[1]] == ["Hex-Crafty_Stuff", "Azumatt-AzuCraftyBoxes"]  # name starts with it
    assert [e["id"] for e in idx.search("nearby chests")[1]] == ["Azumatt-AzuCraftyBoxes"]
    assert [e["id"] for e in idx.search(source="hexium")[1]] == ["Hex-Crafty_Stuff"]
    assert [e["id"] for e in idx.search(category="Libraries")[1]] == ["ValheimModding-Jotunn"]
    assert idx.search(sort="updated")[1][0]["id"] == "Hex-Crafty_Stuff"
    assert {c["name"] for c in idx.categories()} == {"Tools", "Libraries"}
    # a second index reads the disk cache without touching the network
    idx2 = ModIndex(tmp_path / "cache", lambda *a: (_ for _ in ()).throw(OSError("offline")))
    idx2._load_disk()
    assert idx2.search()[0] == 3


def test_index_failure_is_reported_not_raised(tmp_path):
    idx = ModIndex(tmp_path / "cache", lambda *a: (_ for _ in ()).throw(OSError("offline")))
    idx.refresh("thunderstore")
    assert "offline" in idx.status()["thunderstore"]["error"]


def test_same_mod_on_both_sites_is_one_row(tmp_path):
    get = fake_site({
        "thunderstore": [pkg("Azumatt", "AzuCraftyBoxes", "1.8.0", downloads=500)],
        "hexium": [pkg("Azumatt", "AzuCraftyBoxes", "1.8.1", downloads=20), pkg("Hex", "Only", downloads=5)],
    })
    idx = ModIndex(tmp_path / "cache", get)
    idx.refresh("thunderstore")
    idx.refresh("hexium")
    total, items = idx.search()
    assert total == 2
    azu = items[0]
    assert azu["id"] == "Azumatt-AzuCraftyBoxes" and azu["dl"] == 505 + 25  # both sites together
    assert [(s["b"], s["v"]) for s in azu["sites"]] == [("hexium", "1.8.1"), ("thunderstore", "1.8.0")]
    assert azu["rec"] == "hexium" and azu["v"] == "1.8.1"  # newest wins
    # same version on both: Thunderstore is the default
    get2 = fake_site({"thunderstore": [pkg("A", "B", "1.0.0")], "hexium": [pkg("A", "B", "1.0.0")]})
    idx2 = ModIndex(tmp_path / "c2", get2)
    idx2.refresh("thunderstore")
    idx2.refresh("hexium")
    assert idx2.search()[1][0]["rec"] == "thunderstore"
    # filtering to one site shows just that site
    assert [s["b"] for s in idx.search(source="thunderstore")[1][0]["sites"]] == ["thunderstore"]
