"""Write validation/cgmes-3.0.ttl and validation/ncp-2.5.ttl: which instance files are validated with which shapes.

- The shapes of a profile come from the PROF descriptors of CGMES-AP and NC-AP.
- The profile of a file, and the files it depends on, come from its header.
- A file that a header should name, but does not, is found with the references in the data and with the folder. It
  is loaded as if it was named, and listed in validation/ as a missing dependency.
- What none of them says is in the rules below.

Run it when instance files or their headers have changed, or the application profiles, and commit
the result. It reads .apl-cgmes and .apl-ncp: update them first, CI uses the current main of both.
CI runs it with --check.

    uv run buildScripts/generate_validation.py           # write the files
    uv run buildScripts/generate_validation.py --check   # show the difference, exit 1 when there is one
"""
import argparse
import difflib
import os
from collections import defaultdict, namedtuple
from pathlib import Path

import pandas
import rdflib
from triplets import cgmes_tools

from validate_instances import MANIFESTS, OWL, RELEASES, REPO_ROOT, read_instances

# ---- Rules: what PROF and the headers do not say ----

# Copies of the datasets in Instance/Jotunheim/NetworkCode, with the same IDs in the header.
COPIES = "Instance/Jotunheim/GridSituation/"

# Other versions of a dataset, with the same objects: each is a model of its own.
VERSIONS = "/Dataset_version_dependency/"

# The boundary files and the common data of the grid are one model. The boundary files declare no profile, the
# common data EQ: in CGMES 3.0 a boundary is a small EQ dataset. The boundary shapes are for these files only,
# although the PROF descriptor of EQ names them too.
BOUNDARY = ("Instance/boundaryData/Grid/", "Instance/commonData/Grid/")
EQ, EQBD = "http://iec.ch/TC57/ns/CIM/CoreEquipment-EU/3.0", "http://iec.ch/TC57/ns/CIM/EquipmentBoundary-EU/3.0"

# Shapes for the files of a model together that no PROF descriptor names.
MODEL_SHAPES = {"cgmes-3.0": "http://iec.ch/TC57/ns/CIM/All-EU/constraints/IEC61970-600-1/3.0",
                "ncp-2.5": "https://ap-val.cim4.eu/NCP/AllComplex/2.5"}

# A Network Code file is built on a grid model: with the EQ file it also needs the SSH file in the same folder.
SSH = "http://iec.ch/TC57/ns/CIM/SteadyStateHypothesis-EU/3.0"

# The value is an ID in another file, but the file is not needed.
NO_DEPENDENCY = {
    "Model.Supersedes", "previousVersion", "nextVersion", "replaces",   # another version of the dataset
    "IdentifiedObject.mRID", "identifier",                              # the ID of the object itself, as text
    "ConnectivityNode.TopologicalNode"}   # of a neighbour, at the boundary: a grid model is complete without it

LABELS = {"cgmes-3.0": "cgmes", "ncp-2.5": "nc"}

TEMPLATE = """\
# Written by buildScripts/generate_validation.py. Do not edit: run the script and commit the result.
#
# The {release} files of Instance/ and the shapes they are validated with, in the vocabulary of the W3C SHACL
# test suite (https://w3c.github.io/data-shapes/data-shapes-test-suite/). buildScripts/validate_instances.py
# runs every entry:
# - a dataset: sht:dataGraph is one file, sht:shapesGraph the constraints of its profile;
# - a model: sht:dataGraph is a set of files that belong together, sht:shapesGraph the constraints that need
#   all of them. dcterms:hasPart are the files in the folder of an area, they are reported. dcterms:requires are
#   the files they depend on, they are only loaded.
# Of the constraints of a dataset, those that count within it (cardinality, sh:closed, class counts, the
# classes of the profile) run on the file alone, the others with the model.
#
# A shapes graph is the owl:versionIRI of a shape file, or an ontology below that imports such files.
{without_entry}
@prefix mf:      <http://www.w3.org/2001/sw/DataAccess/tests/test-manifest#> .
@prefix sht:     <http://www.w3.org/ns/shacl-test#> .
@prefix owl:     <http://www.w3.org/2002/07/owl#> .
@prefix rdfs:    <http://www.w3.org/2000/01/rdf-schema#> .
@prefix dcterms: <http://purl.org/dc/terms/> .

{missing}{nodes}
<> a mf:Manifest ; mf:entries (
{entries}) .
"""

MISSING = """\
# Missing dependencies: the file needs these files, but its header does not lead to them.
"""

Shapes = namedtuple("Shapes", "keyword alone together")   # of a profile: for one file, for the files of a model


def profile_shapes(apl_dir):
    """{profile: Shapes} from the PROF descriptors, where a shape file is named by its owl:versionIRI.

    NC-AP has a validation set for each profile, a shape file that imports the others. CGMES-AP has none: there
    the "Simple" constraints are for one file and the rest for the files of a model. What it lists with the role
    validation are variants (solved or not solved models, cross-profile, inverse associations), not used here."""
    prof = rdflib.Graph()
    for path in sorted(apl_dir.glob("*/PROF/*.rdf")):
        prof.parse(path)
    if not prof:
        raise SystemExit(f"no PROF descriptors in {apl_dir}: check out the application profiles first")

    shapes = {}
    for profile in set(prof.subjects(rdflib.PROF.hasResource)):
        sets, simple, together = set(), set(), set()
        for resource in prof.objects(profile, rdflib.PROF.hasResource):
            name = prof.value(resource, rdflib.PROF.hasArtifact)
            role = prof.value(resource, rdflib.PROF.hasRole).rpartition("/")[2]
            if role == "validation" and "-Validation-" in name:
                sets.add(str(resource))
            elif role == "constraints":
                (simple if "-Simple-" in name else together).add(str(resource))
        shapes[str(prof.value(profile, OWL.versionIRI))] = Shapes(
            str(prof.value(profile, rdflib.DCAT.keyword)), *((sets, set()) if sets else (simple, together)))
    if EQ in shapes:
        shapes[EQ] = Shapes("EQ", shapes[EQ].alone - shapes[EQBD].alone, shapes[EQ].together - shapes[EQBD].together)
    return shapes


def model_name(path):
    if path.startswith(BOUNDARY):
        return "boundary"
    return Path(path).stem if VERSIONS in path else Path(path).parts[1]


def required_files(files, dependencies):
    """The files that *files* depend on, with the files those depend on."""
    found, queue = set(), list(files)
    while queue:
        new = dependencies.get(queue.pop(), set()) - found
        found |= new
        queue += new
    return found


def first_files(files, dependencies):
    """Of *files* that have the same object, those that do not depend on another one: EQ, not SSH."""
    return {path for path in files if not files & required_files([path], dependencies)}


def find_references(frame, paths):
    """{(file, whether its header refers): {the files that have the object}, ...} for the objects of other files."""
    types = frame.loc[frame["KEY"] == "Type", ["INSTANCE_ID", "ID", "VALUE"]]
    headers = types[types["VALUE"].isin(["FullModel", "Dataset"])].set_index("INSTANCE_ID")["ID"]
    found = frame[~frame["KEY"].isin(NO_DEPENDENCY) & frame["VALUE"].isin(types["ID"])]
    found = found.assign(HEADER=found["ID"] == found["INSTANCE_ID"].map(headers))
    found = found[["INSTANCE_ID", "VALUE", "HEADER"]].drop_duplicates()
    own = pandas.MultiIndex.from_frame(types[["INSTANCE_ID", "ID"]])
    found = found[~pandas.MultiIndex.from_frame(found[["INSTANCE_ID", "VALUE"]]).isin(own)]
    found = found.merge(types[["INSTANCE_ID", "ID"]], left_on="VALUE", right_on="ID", suffixes=("", "_TO"))
    found["FILE"] = found["INSTANCE_ID_TO"].map(paths)
    found = found[~found["FILE"].str.contains(VERSIONS)]
    references = defaultdict(set)
    for (instance_id, header, _), files in found.groupby(["INSTANCE_ID", "HEADER", "VALUE"], observed=True)["FILE"]:
        references[paths[instance_id], header].add(frozenset(files))
    return references


def find_dependencies(frame, paths, ssh_files, network_code):
    """({file: files its header names}, {file: files it needs, but its header does not lead to})."""
    named, missing = defaultdict(set), {}
    relations = cgmes_tools.get_model_relations(frame).dropna(subset=["INSTANCE_ID_TO"])
    for source, target in zip(relations["INSTANCE_ID_FROM"].map(paths), relations["INSTANCE_ID_TO"].map(paths)):
        named[source].add(target)
    grid_models = {file: path for path in ssh_files for file in named[path] if Path(file).parent == Path(path).parent}

    references = find_references(frame, paths)
    for path in network_code:   # the header names reference data by the IRI of the object
        for files in references[path, True]:
            if not files & named[path]:
                named[path] |= first_files(files, named)
    for path in paths.values():
        loaded = required_files([path], named)
        files = {file for having in references[path, False] if not having & loaded for file in first_files(having, named)}
        if path in network_code:
            files |= {grid_models[file] for file in files | named[path] if file in grid_models} - loaded
        if files:
            missing[path] = files - required_files(files, named)
    return named, missing


def statement(subject, pairs):
    return f"{subject}\n" + " ;\n".join(f"    {key}\n        " + " ,\n        ".join(values)
                                        for key, values in pairs if values) + " .\n"


def entry(data, shapes, label=""):
    return f"    [ a sht:Validate ;{label} mf:action [\n        sht:dataGraph   {data} ;\n        sht:shapesGraph {shapes} ] ]\n"


def file_iris(paths):
    return [f"<../{path}>" for path in sorted(paths)]


def manifest(release, profiles, shapes, dependencies):
    """(nodes, entries): the two parts of the Turtle text of a release; *profiles*: {file: its profiles}."""
    ontologies, models, entries, datasets = {}, [], [], []

    def shapes_graph(used, attribute, extra=(), suffix=""):
        """The IRI of the shape file, or of an ontology that imports the shape files of the *used* profiles."""
        members = sorted(set(extra).union(*(getattr(shapes[profile], attribute) for profile in used)))
        if len(members) == 1:
            return f"<{members[0]}>"
        name = f"<#{'-'.join(shapes[profile].keyword for profile in used)}{suffix}>"
        ontologies[name] = statement(f"{name} a owl:Ontology ;", [("owl:imports", [f"<{iri}>" for iri in members])])
        return name

    by_model = {}
    for path in sorted(profiles):
        by_model.setdefault(model_name(path), []).append(path)
    for name, files in by_model.items():
        used = sorted({profile for path in files for profile in profiles[path]})
        models.append(statement(f"<#{name}>", [
            ("dcterms:hasPart", file_iris(files)),
            ("dcterms:requires", file_iris(required_files(files, dependencies) - set(files)))]))
        entries.append(entry(f"<#{name}>", shapes_graph(used, "together", [MODEL_SHAPES[release]], "-model"),
                             f' rdfs:label "{LABELS[release]}-{name}" ;'))
        datasets.append(f"\n    # {name}\n")
        datasets += [entry(f"<../{path}>", shapes_graph(profiles[path], "alone")) for path in files]
    return "\n".join([*ontologies.values(), *models]), "".join(entries + datasets)


def generate():
    """{release: Turtle text} for the files in Instance/."""
    frame, ids = read_instances()
    ids = {path: instance_id for path, instance_id in ids.items() if not path.startswith(COPIES)}
    frame = frame[frame["INSTANCE_ID"].isin(list(ids.values()))]
    paths = {instance_id: path for path, instance_id in ids.items()}
    declared = cgmes_tools.get_loaded_profiles(frame)

    shapes, profiles = {}, {}
    for release, config in RELEASES.items():
        shapes[release] = profile_shapes(Path(config["apl"]).resolve())
        known = declared[declared["VALUE"].isin(shapes[release])]
        profiles[release] = {path: sorted(set(names)) for path, names in known.groupby("label", observed=True)["VALUE"]}
    profiles["cgmes-3.0"].update({path: [EQ, EQBD] for path in ids if path.startswith(BOUNDARY)})

    ssh_files = [path for path, names in profiles["cgmes-3.0"].items() if SSH in names]
    dependencies, missing = find_dependencies(frame, paths, ssh_files, profiles["ncp-2.5"])
    for path, files in missing.items():
        dependencies[path] |= files

    notes = "".join(f"# - {path}: no profile with shapes in its header\n"
                    for path in sorted(set(ids).difference(*profiles.values())))
    notes = f"#\n# Files in no entry:\n{notes}# - {COPIES}: copies of other files\n"
    texts = {}
    for release in RELEASES:
        gaps = [statement(iri, [("dcterms:requires", file_iris(missing[path]))])
                for path in sorted(missing) if path in profiles[release] for iri in file_iris([path])]
        nodes, entries = manifest(release, profiles[release], shapes[release], dependencies)
        texts[release] = TEMPLATE.format(release=release, without_entry=notes, nodes=nodes, entries=entries,
                                         missing="\n".join([MISSING, *gaps, ""]) if gaps else "")
    return texts


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--check", action="store_true", help="show the difference to the committed files, write nothing")
    check = parser.parse_args().check
    os.chdir(REPO_ROOT)

    changed = False
    for release, text in generate().items():
        path = MANIFESTS / f"{release}.ttl"
        old = path.read_text() if path.exists() else ""
        changed |= old != text
        if check:
            print(*difflib.unified_diff(old.splitlines(), text.splitlines(), "committed", path.name, lineterm=""), sep="\n")
        else:
            path.write_text(text)
    if check and changed:
        raise SystemExit("validation/ is not up to date. Update .apl-cgmes and .apl-ncp, run buildScripts/generate_validation.py,\n"
                         "check in the difference that no file or shapes were lost by mistake, and commit validation/.")


if __name__ == "__main__":
    main()
