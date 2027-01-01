"""The manifests in validation/ name every instance file, with the shapes of the profile it declares."""
import rdflib
import pytest
from triplets import cgmes_tools

from validate_instances import DCTERMS, MANIFESTS, MF, OWL, REPO_ROOT, SHT, read_instances, repo_path

# The reasons are in the header of validation/ncp-2.5.ttl
WITHOUT_ENTRY = ("Instance/Jotunheim/GridSituation/", "Instance/referenceData/",
                 "Instance/Svedala/NetworkCode/cimxml/Svedala_FAP_PV.xml")


@pytest.fixture(scope="module")
def manifest():
    graph = rdflib.Graph()
    for path in MANIFESTS.glob("*.ttl"):
        graph.parse(path)
    return graph


@pytest.fixture(scope="module")
def model_files(manifest):
    """The files of the models that have an entry."""
    return {repo_path(part) for part in manifest.objects(None, SHT.dataGraph / DCTERMS.hasPart)}


@pytest.fixture(scope="module")
def dataset_shapes(manifest):
    """{file: shapes graph and what it imports} of the dataset entries."""
    shapes = {}
    for action in manifest.objects(None, MF.action):
        data, graph = manifest.value(action, SHT.dataGraph), manifest.value(action, SHT.shapesGraph)
        if (data, DCTERMS.hasPart, None) not in manifest:
            shapes[repo_path(data)] = {str(graph), *map(str, manifest.objects(graph, OWL.imports))}
    return shapes


def test_every_file_is_a_dataset_and_part_of_a_model(dataset_shapes, model_files):
    files = {path.relative_to(REPO_ROOT).as_posix() for path in REPO_ROOT.glob("Instance/**/*.xml")}
    assert set(dataset_shapes) == model_files == {path for path in files if not path.startswith(WITHOUT_ENTRY)}


def test_required_files_exist(manifest):
    required = {repo_path(data) for data in manifest.objects(None, DCTERMS.requires) if str(data).endswith(".xml")}
    assert [path for path in sorted(required) if not (REPO_ROOT / path).exists()] == []


def test_datasets_use_the_shapes_of_their_profile(dataset_shapes, monkeypatch):
    monkeypatch.chdir(REPO_ROOT)
    frame, _ = read_instances()
    wrong = []
    for row in cgmes_tools.get_loaded_profiles(frame).itertuples():
        if row.label.startswith(WITHOUT_ENTRY):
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
