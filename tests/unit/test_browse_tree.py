from reportr.core.models import DataPoint
from reportr.web.routes.devices import browse_tree


def row(path, recorded=False):
    name = path.rsplit("/", 1)[-1]
    return {"point": DataPoint(f"ns=2;s={path}", name, name, "Double", path),
            "kind": "analog", "recorded": recorded}


def test_points_are_nested_by_path_with_totals():
    tree = browse_tree([row("LINX/CEA709 Port/Datapoints/nvoA", recorded=True),
                        row("LINX/CEA709 Port/Datapoints/nvoB"), row("LINX/Trend/t1")])
    linx = tree["folders"]["LINX"]
    assert list(linx["folders"]) == ["CEA709 Port", "Trend"]
    assert (linx["total"], linx["recorded"]) == (3, 1)
    datapoints = linx["folders"]["CEA709 Port"]["folders"]["Datapoints"]
    assert [item["name"] for item in datapoints["rows"]] == ["nvoA", "nvoB"]


def test_only_the_single_folder_chain_at_the_top_starts_open():
    linx = browse_tree([row("LINX/A/x"), row("LINX/B/y")])["folders"]["LINX"]
    assert linx["open"] and not any(child["open"] for child in linx["folders"].values())


def test_points_without_a_folder_and_an_empty_device():
    assert browse_tree([row("loose")])["rows"][0]["name"] == "loose"
    assert browse_tree([])["total"] == 0
