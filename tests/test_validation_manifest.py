"""The manifests in validation/ name every instance file that declares an application profile, with the shapes of that profile."""
import rdflib
import pytest
from triplets import cgmes_tools

from validate_instances import DCTERMS, MANIFESTS, MF, OWL, REPO_ROOT, SHT, read_instances, repo_path

COPIES = "Instance/Jotunheim/GridSituation/"        # of the datasets in Instance/Jotunheim/NetworkCode
NO_SHAPES = {"https://ap.cim4.eu/Provenance/1.0"}   # NC-AP has no validation set for it


@pytest.fixture(scope="module")
def manifest():
    graph = rdflib.Graph()
    for path in MANIFESTS.glob("*.ttl"):
        graph.parse(path)
    return graph


@pytest.fixture(scope="module")
def model_files(manifest):
    return {repo_path(part) for part in manifest.objects(None, DCTERMS.hasPart)}


@pytest.fixture(scope="module")
def dataset_shapes(manifest):
    """{file: shapes graph and what it imports} of the dataset entries."""
    shapes = {}
    for action in manifest.objects(None, MF.action):
        data, graph = manifest.value(action, SHT.dataGraph), manifest.value(action, SHT.shapesGraph)
        if (data, DCTERMS.hasPart, None) not in manifest:
            shapes[repo_path(data)] = {str(graph), *map(str, manifest.objects(graph, OWL.imports))}
    return shapes


def test_every_dataset_is_part_of_a_model(dataset_shapes, model_files):
    assert model_files == set(dataset_shapes)


def test_files_exist(manifest, model_files):
    required = {repo_path(data) for data in manifest.objects(None, DCTERMS.requires) if str(data).endswith(".xml")}
    assert [path for path in sorted(model_files | required) if not (REPO_ROOT / path).exists()] == []


def test_datasets_use_the_shapes_of_their_profile(dataset_shapes, monkeypatch):
    monkeypatch.chdir(REPO_ROOT)
    frame, _ = read_instances()
    wrong = []
    for row in cgmes_tools.get_loaded_profiles(frame).itertuples():
        if row.VALUE in NO_SHAPES or row.label.startswith(COPIES):
            continue
        if row.VALUE.startswith("https://ap.cim4.eu/"):
            expected = row.VALUE.replace("ap.cim4.eu", "ap-val.cim4.eu")
        elif row.KEY == "Model.profile":
            expected = row.VALUE.replace("/3.0", "/Constraints/3.0")
        else:
            continue
        if expected not in dataset_shapes.get(row.label, ()):
            wrong.append((row.label, expected))
    assert wrong == []
