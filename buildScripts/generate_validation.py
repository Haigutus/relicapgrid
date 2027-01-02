"""Write validation/cgmes-3.0.rdf and validation/ncp-2.5.rdf: which instance files are validated with which shapes.

- The shapes of a profile come from the PROF descriptors of CGMES-AP and NC-AP.
- The profile of a file, and the files it depends on, come from its header.
- A file that a header should name, but does not, is found with the references in the data and with the folder. It
  is loaded as if it were named, and listed in validation/ as a missing dependency.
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

from validate_instances import MANIFESTS, OWL, RELEASES, REPO_ROOT, index_shapes, read_instances

# ---- Rules: what PROF and the headers do not say ----

# Copies of the datasets in Instance/Jotunheim/NetworkCode, with the same IDs in the header.
COPIES = "Instance/Jotunheim/GridSituation/"

# Other versions of a dataset, with the same objects: each is a model of its own.
VERSIONS = "/Dataset_version_dependency/"

# The schedule as proposed and as agreed: two files with the same objects, but another status. Each is a model of its
# own too, but other files refer to their objects.
SCHEDULES = "/Svedala_RAS_Jotunheim_"

# The boundary files and the common data of the grid are one model. The boundary files declare no profile, the
# common data EQ: in CGMES 3.0 a boundary is a small EQ dataset. The boundary shapes are for these files only,
# although the PROF descriptor of EQ names them too.
BOUNDARY = ("Instance/boundaryData/Grid/", "Instance/commonData/Grid/")
EQ, EQBD = "http://iec.ch/TC57/ns/CIM/CoreEquipment-EU/3.0", "http://iec.ch/TC57/ns/CIM/EquipmentBoundary-EU/3.0"

# Shapes for the files of a model together that no PROF descriptor names.
MODEL_SHAPES = {"cgmes-3.0": "http://iec.ch/TC57/ns/CIM/All-EU/constraints/IEC61970-600-1/3.0",
                "ncp-2.5": "https://ap-val.cim4.eu/NCP/AllComplex/2.5"}

# "Complex" shapes of CGMES-AP that count the objects of one file: all files of a model together would have too many
# regions, and the substation of a boundary file would hide that an EQ file has only one.
FILE_SHAPES = {"http://iec.ch/TC57/ns/CIM/Equipment-EU/constraints/IEC61970-600-2/3.0"}

# Most Network Code files are valid for every scenario, or give a time with each value: they need the EQ file.
# Steady State Instruction is for one scenario, and the SSH file in the folder of the EQ file defines it. Such a file is
# a model of its own: the shapes of the other profiles are for the objects as the EQ file describes them.
SSH = "http://iec.ch/TC57/ns/CIM/SteadyStateHypothesis-EU/3.0"
SSI = "https://ap.cim4.eu/SteadyStateInstruction/2.5"

# The value is the ID of an object in another file, but the file is not loaded for it.
NO_DEPENDENCY = {
    "IdentifiedObject.mRID",              # of the object itself, no reference
    "ConnectivityNode.TopologicalNode"}   # at the boundary, from the TP file of a neighbour: a second topology

LABELS = {"cgmes-3.0": "cgmes", "ncp-2.5": "nc"}

TEMPLATE = """\
<?xml version="1.0" encoding="UTF-8"?>
<!--
Written by buildScripts/generate_validation.py. Do not edit: run the script and commit the result.

The {release} files of Instance/ and the shapes they are validated with, in the vocabulary of the W3C SHACL
test suite (https://w3c.github.io/data-shapes/data-shapes-test-suite/). First the sets of shape files and of
instance files, then the entries that use them. buildScripts/validate_instances.py runs every entry.

Files in no entry:
{no_entry}
-->
<rdf:RDF
    xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"
    xmlns:rdfs="http://www.w3.org/2000/01/rdf-schema#"
    xmlns:owl="http://www.w3.org/2002/07/owl#"
    xmlns:dcterms="http://purl.org/dc/terms/"
    xmlns:mf="http://www.w3.org/2001/sw/DataAccess/tests/test-manifest#"
    xmlns:sht="http://www.w3.org/ns/shacl-test#">

  <!-- Shapes: every shape file of a set, by its owl:versionIRI. -->
{shape_sets}

  <!-- Models: files that belong together. dcterms:hasPart are the files in the folder of an area, they are
       reported. dcterms:requires are the files they depend on, they are only loaded. -->
{file_sets}

  <!-- Files that need other files, but their header does not lead to them. They are loaded as if it did. -->
{missing}

  <!-- The entries with a label: a model and the constraints that need all its files.
       The others: one file and the constraints of its profile. Of those, the ones that look at a referenced
       object, such as its class, run with the model of the file. -->
  <mf:Manifest rdf:about="">
    <mf:entries rdf:parseType="Collection">
{entries}
    </mf:entries>
  </mf:Manifest>
</rdf:RDF>
"""

Shapes = namedtuple("Shapes", "keyword alone together")   # of a profile: for one file, for the files of a model


def profile_shapes(apl_dir):
    """{profile: Shapes} from the PROF descriptors, where a shape file is named by its owl:versionIRI.

    NC-AP has a validation set for each profile, a shape file that imports the others. CGMES-AP has none: there
    the "Simple" constraints and FILE_SHAPES are for one file and the rest for the files of a model. What it lists
    with the role validation are variants (solved or not solved models, cross-profile, inverse associations), not
    used here."""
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
                (simple if "-Simple-" in name or str(resource) in FILE_SHAPES else together).add(str(resource))
        shapes[str(prof.value(profile, OWL.versionIRI))] = Shapes(
            str(prof.value(profile, rdflib.DCAT.keyword)), *((sets, set()) if sets else (simple, together)))
    if EQ in shapes:
        shapes[EQ] = Shapes("EQ", shapes[EQ].alone - shapes[EQBD].alone, shapes[EQ].together - shapes[EQBD].together)
    return shapes


def model_name(path, profiles):
    if path.startswith(BOUNDARY):
        return "boundary"
    separate = VERSIONS in path or SCHEDULES in path or SSI in profiles
    return Path(path).stem if separate else Path(path).parts[1]


def required_files(files, dependencies):
    """The files that *files* depend on, with the files those depend on."""
    found, queue = set(), list(files)
    while queue:
        new = dependencies.get(queue.pop(), set()) - found
        found |= new
        queue += new
    return found


def first_file(files, dependencies):
    """One of *files* that have the same object, one that does not depend on another of them: EQ, not SSH."""
    return min(path for path in files if not files & required_files([path], dependencies))


def find_references(frame, paths):
    """{(file, True for its header): the sets of files that have an object it refers to}. An object that the file
    describes itself is not looked for in other files."""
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


def find_dependencies(frame, paths, ssh_files, network_code, scenario_files):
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
                named[path].add(first_file(files, named))
    for path in paths.values():
        loaded = required_files([path], named)
        files = {first_file(having, named) for having in references[path, False] if not having & loaded}
        if path in scenario_files:
            files |= {grid_models[file] for file in loaded if file in grid_models} - loaded
        if files:
            missing[path] = files - required_files(files, named)
    return named, missing


def with_imports(iris, files, imports):
    """The owl:versionIRI of these shape files and of everything they import. NC-AP imports by the URL of a file."""
    names = {path.name: iri for iri, path in files.items()}
    found, queue = set(), list(iris)
    while queue:
        iri = queue.pop()
        iri = iri if iri in files else names.get(iri.rpartition("/")[2], iri)
        if iri not in files:
            raise SystemExit(f"no shape file for <{iri}>")
        if iri not in found:
            found.add(iri)
            queue += imports[iri]
    return found


def links(name, iris):
    return [f'<{name} rdf:resource="{iri}"/>' for iri in sorted(iris)]


def file_links(name, paths):
    return links(name, [f"../{path}" for path in paths])


def node(name, iri, lines):
    return [f'<{name} rdf:about="{iri}">', *(f"  {line}" for line in lines), f"</{name}>"]


def entry(data, shapes, label=()):
    return ["<sht:Validate>", *(f"  {line}" for line in label), '  <mf:action rdf:parseType="Resource">',
            f'    <sht:dataGraph rdf:resource="{data}"/>', f'    <sht:shapesGraph rdf:resource="#{shapes}"/>',
            "  </mf:action>", "</sht:Validate>"]


def manifest(release, profiles, shapes, dependencies, missing, no_entry):
    """The RDF/XML text for a release; *profiles*: {file: its profiles}, *shapes*: {profile: Shapes}."""
    index = index_shapes(Path(RELEASES[release]["apl"]).resolve())
    shape_sets, file_sets, models, datasets, by_model = {}, [], [], [], defaultdict(list)

    def shape_set(used, attribute, name, extra=()):
        """The name of the set with the shapes of the *used* profiles."""
        used = [shapes[profile] for profile in used if getattr(shapes[profile], attribute)]
        name = "-".join([*(profile.keyword for profile in used), name])
        shape_sets[name] = with_imports(set(extra).union(*(getattr(profile, attribute) for profile in used)), *index)
        return name

    for path in sorted(profiles):
        by_model[model_name(path, profiles[path])].append(path)
    for name, files in by_model.items():
        used = sorted({profile for path in files for profile in profiles[path]})
        file_sets += node("rdf:Description", f"#{name}", file_links("dcterms:hasPart", files)
                          + file_links("dcterms:requires", required_files(files, dependencies) - set(files)))
        models += entry(f"#{name}", shape_set(used, "together", "model-shapes", [MODEL_SHAPES[release]]),
                        [f"<rdfs:label>{LABELS[release]}-{name}</rdfs:label>"])
        datasets.append(f"<!-- {name} -->")
        for path in files:
            datasets += entry(f"../{path}", shape_set(profiles[path], "alone", "shapes"))

    def text(lines, indent):
        return "\n".join(f"{indent}{line}" for line in lines)

    return TEMPLATE.format(
        release=release, no_entry=text(no_entry, "- "), file_sets=text(file_sets, "  "),
        shape_sets=text([line for name, iris in sorted(shape_sets.items())
                         for line in node("owl:Ontology", f"#{name}", links("owl:imports", iris))], "  "),
        missing=text([line for path in sorted(set(missing) & set(profiles))
                      for line in node("rdf:Description", f"../{path}", file_links("dcterms:requires", missing[path]))], "  "),
        entries=text(models + datasets, "      "))


def generate():
    """{release: RDF/XML text} for the files in Instance/."""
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
    ssi_files = [path for path, names in profiles["ncp-2.5"].items() if SSI in names]
    dependencies, missing = find_dependencies(frame, paths, ssh_files, profiles["ncp-2.5"], ssi_files)
    for path, files in missing.items():
        dependencies[path] |= files

    no_entry = [f"{path}: no profile with shapes in its header"
                for path in sorted(set(ids).difference(*profiles.values()))] + [f"{COPIES}: copies of other files"]
    return {release: manifest(release, profiles[release], shapes[release], dependencies, missing, no_entry)
            for release in RELEASES}


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--check", action="store_true", help="show the difference to the committed files, write nothing")
    check = parser.parse_args().check
    os.chdir(REPO_ROOT)

    changed = False
    for release, text in generate().items():
        path = MANIFESTS / f"{release}.rdf"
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
