"""SHACL + schema validation of the CGMES 3.0 and NCP 2.5 instance files.

Which files are validated with which shapes is in validation/cgmes-3.0.ttl and
validation/ncp-2.5.ttl, in the vocabulary of the W3C SHACL test suite. An entry
names a dataset (one file) or a model (several files) and its shapes graph.
buildScripts/generate_validation.py writes them.

A model is validated in two passes: constraints that count within a dataset run
on each file alone (data_scope=), everything else on the files of the model and
the files they depend on. Schema conformance is a third pass, straight from the
export schema. Outputs in reports/: one grouped SARIF per release and layer, the
full sh:ValidationReport of each model, summary.md. The summary also lists the
dependencies that are missing in the headers.

Run:
    uv run buildScripts/validate_instances.py --apl cgmes-3.0=.apl-cgmes --apl ncp-2.5=.apl-ncp
"""
import argparse
import json
import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote_plus, urlparse
from urllib.request import url2pathname

import pandas
import rdflib
import triplets
from triplets import cgmes_tools
from triplets.export_schema import schemas
from triplets.parser.turtle import read_statements
from triplets.validation.report import concat_violations
from triplets.validation.shacl import compile as compile_shapes

logging.getLogger("triplets.validation").setLevel(logging.ERROR)

REPO_ROOT = Path(__file__).resolve().parent.parent
MANIFESTS = REPO_ROOT / "validation"
REPORTS = REPO_ROOT / "reports"
LEVEL_ICONS = {"error": "🔴", "warning": "🟠", "note": "🔵"}

# The shapes come from the AP repositories entsoe/CGMES-AP (CGMES 3.0) and
# entsoe/NC-AP (NCP 2.5), each checked out on its own; the export schemas are the
# ones triplets bundles.
# "ignored_references": references the schema pass does not check (attribute or
# class names). isVersionOf names the model itself, across its versions: no file
# defines that IRI, so every NC header would get a triplets:missing finding.
RELEASES = {
    "cgmes-3.0": {"apl": ".apl-cgmes", "rdf_map": schemas.ENTSOE_CGMES_3_0_0_552_ED1,
                  "ignored_references": []},
    "ncp-2.5": {"apl": ".apl-ncp", "rdf_map": schemas.ENTSOE_NC_2_5_0_552_ED1,
                "ignored_references": ["isVersionOf"]},
}

# SHACL runs: literals typed from every profile of the release schema; target
# classes match the exact rdf:type (the APL shapes list the concrete classes,
# no RDFS inference). sh:deactivated is honoured by triplets per shape set.
SHACL_OPTIONS = {"rdf_map_scope": "*", "inheritance": False}

MF = rdflib.Namespace("http://www.w3.org/2001/sw/DataAccess/tests/test-manifest#")
SHT = rdflib.Namespace("http://www.w3.org/ns/shacl-test#")
OWL, DCTERMS, RDFS = rdflib.OWL, rdflib.DCTERMS, rdflib.RDFS

# per-dataset semantics — evaluated on each instance file, never on the files together:
# counting must not see other files' rdf:about continuation, and each profile's
# sh:closed AllowedProperties list only applies to datasets of THAT profile
# (e.g. ssi:OrdinaryContingency-AllowedProperties allows 2 properties; run over
# a frame with CO data it would reject every legitimate Contingency property).
# Shapes that count "in the data graph" (ClassCount, PrefixDeclaration) are
# per-dataset by construction — identified by shape id, see shape_ids.
PER_DATASET = ("sh:minCount", "sh:maxCount", "sh:closed")
PER_DATASET_SHAPE_FILES = {"NC-AP-Con-ClassCount-Complex-SHACL.ttl", "NC-AP-Con-PrefixDeclaration-Complex-SHACL.ttl"}


@dataclass
class Model:
    """A model entry of a manifest; paths are relative to the repository."""
    name: str
    files: list     # dcterms:hasPart: validated, findings reported
    context: list   # dcterms:requires: loaded, so that references resolve
    shapes: list    # shape files for the files together
    datasets: dict  # file -> shape files of its dataset entry


def index_shapes(apl_dir):
    """({owl:versionIRI and file name: shape file}, {shape file: IRIs it imports}) of an AP checkout."""
    files, imports = {}, {}
    for path in sorted(apl_dir.glob("*/SHACL/**/*.ttl")):
        try:
            statements, _ = read_statements(path.read_bytes(), "turtle", path.as_uri(), "")
        except ValueError as error:   # stops the run only when an entry needs the file
            print(f"::warning::{path.name} is not read: {error}")
            continue
        files[path.name] = path
        files.update(dict.fromkeys(statements.loc[statements["KEY"] == str(OWL.versionIRI), "VALUE"], path))
        imported = statements.loc[statements["KEY"] == str(OWL.imports), "VALUE"]
        imports[path] = imported[imported != str(rdflib.SH)].tolist()   # the SHACL vocabulary is no shape file
    return files, imports


def shape_files(manifest, shapes_graph, files, imports):
    """The shape files of a shapes graph with everything it imports. An import is an
    ontology of the manifest, an owl:versionIRI or the URL of a shape file."""
    found, queue = set(), [str(shapes_graph)]
    while queue:
        iri = queue.pop()
        local = [str(o) for o in manifest.objects(rdflib.URIRef(iri), OWL.imports)]
        if local:
            queue += local
            continue
        path = files.get(iri) or files.get(iri.rpartition("/")[2])
        if path is None:   # going on without the shapes would close their alerts
            raise SystemExit(f"no shape file for <{iri}>")
        if path not in found:
            found.add(path)
            queue += imports[path]
    return sorted(found)


def file_paths(manifest, data, relation):
    """The files *data* names with *relation*."""
    return sorted(repo_path(iri) for iri in manifest.objects(data, relation))


def repo_path(iri):
    return Path(url2pathname(urlparse(iri).path)).relative_to(REPO_ROOT).as_posix()


def read_manifest(release, apl_dir):
    """(models, {file: files missing in its header}) of validation/<release>.ttl; every file of a model has a
    dataset entry."""
    manifest = rdflib.Graph().parse(MANIFESTS / f"{release}.ttl")
    files, imports = index_shapes(apl_dir)
    entries = next(manifest.objects(None, MF.entries))

    models, datasets = [], {}
    for entry in manifest.items(entries):
        action = manifest.value(entry, MF.action)
        data = manifest.value(action, SHT.dataGraph)
        shapes = shape_files(manifest, manifest.value(action, SHT.shapesGraph), files, imports)
        if (data, DCTERMS.hasPart, None) in manifest:
            models.append((str(manifest.value(entry, RDFS.label)), data, shapes))
        else:
            datasets[repo_path(data)] = shapes
    missing = {repo_path(data): file_paths(manifest, data, DCTERMS.requires)
               for data in set(manifest.subjects(DCTERMS.requires)) - set(manifest.subjects(DCTERMS.hasPart))}
    return [Model(name, parts := file_paths(manifest, data, DCTERMS.hasPart), file_paths(manifest, data, DCTERMS.requires),
                  shapes, {path: datasets[path] for path in parts}) for name, data, shapes in models], missing


def read_instances():
    """(every instance file in one frame, {path: INSTANCE_ID})."""
    files = sorted(p.relative_to(REPO_ROOT).as_posix() for p in REPO_ROOT.glob("Instance/**/*.xml"))
    frame = pandas.read_RDF(files, max_workers=os.cpu_count())
    labels = frame[frame["KEY"] == "label"].drop_duplicates("INSTANCE_ID")
    return frame, dict(zip(labels["VALUE"], labels["INSTANCE_ID"]))


def shape_ids(shapes):
    """Shape ids declared by *shapes* (compile is cached — the same files are
    compiled for validation anyway)."""
    shapes = sorted({str(p) for p in shapes})
    return set(compile_shapes(shapes).ir["shape_id"]) if shapes else set()


def per_dataset_mask(violations, per_file_ids, count_ids):
    """Findings of the files on their own: a per-dataset constraint type, a
    data-graph counting shape, or a class-membership check (AllowedClasses:
    sh:in on rdf:type — "this class is not part of the profile" is about the
    dataset, not the model) — but only from shapes of the dataset entries;
    a counting constraint of a model shape (e.g. the dangling-reference checks of
    Common-Complex) stays with the files together."""
    rerun = violations["SOURCE_SHAPE"].isin(per_file_ids)
    class_membership = (violations["VIOLATION_TYPE"] == "sh:in") & (violations["KEY"].str.lower() == "type")
    return rerun & (violations["VIOLATION_TYPE"].isin(PER_DATASET) | violations["SOURCE_SHAPE"].isin(count_ids)
                    | class_membership)


def finish(violations, data, model, rdf_map, ids):
    """Dedupe → enrich → locate → filter to the files of the model."""
    if violations.empty:
        return violations, violations
    # one finding per fact and file that states it (INSTANCE_ID)
    violations = violations.drop_duplicates(subset=["ID", "KEY", "VALUE", "VIOLATION_TYPE", "SOURCE_SHAPE", "INSTANCE_ID"])
    enriched = violations.validation.report.enrich(data=data, shapes=all_shapes(model), rdf_map=rdf_map,
                                                   rdf_map_scope=SHACL_OPTIONS["rdf_map_scope"])
    located = enriched.validation.report.locate(sources=model.files + model.context)

    # a missing object has no file: the finding belongs to the file of the model that refers to
    # it, and is left out when only a loaded file does
    missing = located["SOURCE_URI"].isna() & (located["VIOLATION_TYPE"] == "sh:minCount") & (located["KEY"] == "Type")
    own = {ids[path]: path for path in model.files}
    refers = data[data["INSTANCE_ID"].isin(list(own)) & data["VALUE"].isin(located.loc[missing, "ID"])]
    located.loc[missing, "SOURCE_URI"] = located.loc[missing, "ID"].map(
        dict(zip(refers["VALUE"], refers["INSTANCE_ID"].map(own))))
    located = located[~missing | located["SOURCE_URI"].notna()]

    # what the models share (common data, boundary) is reported once, by its own model
    reported = located[located["SOURCE_URI"].isin(model.files) | located["SOURCE_URI"].isna()].copy()
    # findings about the whole model (a count over the model, a shape that did not run) have
    # no line: each model keeps its own, anchored to an in-repo path so GitHub can display the alert
    reported["SOURCE_URI"] = reported["SOURCE_URI"].fillna(model.files[0])
    reported["SOURCE_LINE"] = reported["SOURCE_LINE"].fillna(1)
    return located, reported


def run_shacl(data, shapes, rdf_map, data_scope=None):
    """One SHACL run on *data*, or on its instances in *data_scope*."""
    return data.validation.shacl.validate(shapes, rdf_map=rdf_map, data_scope=data_scope, **SHACL_OPTIONS)


def all_shapes(model):
    return sorted({str(p) for shapes in (model.shapes, *model.datasets.values()) for p in shapes})


def validate_model(frame, model, rdf_map, ids):
    """Constraints that count within a dataset run on each file with the shapes of its
    dataset entry; the references of those shapes and the shapes of the model run on
    all files together."""
    data = frame[frame["INSTANCE_ID"].isin([ids[path] for path in model.files + model.context])]
    dataset_shapes = {p for shapes in model.datasets.values() for p in shapes}
    dataset_ids = shape_ids(dataset_shapes)
    count_ids = shape_ids(p for p in dataset_shapes if p.name in PER_DATASET_SHAPE_FILES)

    together = run_shacl(data, all_shapes(model), rdf_map)
    passes = [together[~per_dataset_mask(together, dataset_ids, count_ids)]]
    for path, shapes in model.datasets.items():
        alone = run_shacl(data, shapes, rdf_map, [ids[path]])
        passes.append(alone[per_dataset_mask(alone, dataset_ids, count_ids)])
    return finish(concat_violations(passes), data, model, rdf_map, ids)


def run_schema_pass(frame, files, config, release, ids):
    """Schema conformance straight from the export schema, shapes-independent:
    each of *files* runs against the profiles its header declares, on its own
    rows. Reported as warnings — the SHACL constraints are the normative check.

    Every instance file is loaded, so references resolve."""
    violations = cgmes_tools.validate_by_header(frame, config["rdf_map"], data_scope=[ids[path] for path in files],
                                                associations=True, ignored_references=config["ignored_references"],
                                                severity="Warning")
    if violations.empty:
        return None, violations
    # enrich names each finding's file (INSTANCE_LABEL): locate puts a finding on an ID
    # two files share in its own file, not the first one read. Every loaded file is a
    # source, so a referenced object in another file gets its location too.
    enriched = violations.validation.report.enrich(data=frame, rdf_map=config["rdf_map"])
    located = enriched.validation.report.locate(sources=list(ids))
    sarif_path = located.validation.report.to_sarif(path=REPORTS / f"schema-{release}.sarif")
    return json.loads(Path(sarif_path).read_text()), located


def export_release(name, frames):
    # concat_violations keeps the run metadata (skipped shapes -> SARIF notifications)
    combined = concat_violations([f for f in frames if not f.empty]) if frames else pandas.DataFrame()
    if combined.empty:
        return None
    # a broken sh:sparql is reported once per model — keep one per shape
    meta = combined["VIOLATION_TYPE"].astype(str).str.contains("invalidSparql")
    combined = combined[~(meta & combined.duplicated(subset=["VIOLATION_TYPE", "MESSAGE", "SOURCE_SHAPE"]))]
    sarif_path = combined.validation.report.to_sarif(path=REPORTS / f"{name}.sarif")
    return json.loads(Path(sarif_path).read_text())


def rule_url(repo, branch, rule_id):
    """Code-scanning list filtered to one rule — links a summary row to its alerts."""
    query = quote_plus(f'is:open branch:{branch} rule:"{rule_id}"')
    return f"https://github.com/{repo}/security/code-scanning?query={query}"


def write_summary(release_sarifs, stats, without_entry, not_loaded, missing):
    lines = ["# SHACL + schema validation", ""]
    repo, branch = os.environ.get("GITHUB_REPOSITORY"), os.environ.get("GITHUB_REF_NAME")
    if repo and branch:
        # no tool filter: SHACL alerts are tool triplets-shacl, schema alerts triplets-rdfs
        alerts = f"https://github.com/{repo}/security/code-scanning?query=" + quote_plus(f"is:open branch:{branch}")
        lines += [f"**[Open the code scanning alerts of this branch →]({alerts})**", "",
                  "Full sh:ValidationReports (turtle + RDF/XML) per model are attached as the `shacl-reports` artifact.", ""]

    lines += ["| model | files | errors | warnings | notes | seconds |", "|---|---|---|---|---|---|"]
    for name, file_count, severities, seconds in stats:
        lines.append(f"| `{name}` | {file_count} | {severities.get('Violation', 0)} | "
                     f"{severities.get('Warning', 0)} | {severities.get('Info', 0)} | {seconds:.1f} |")

    for release, sarif in release_sarifs.items():
        if sarif is None:
            continue
        lines += ["", f"## {release} rules (grouped)", "", "| rule | level | occurrences |", "|---|---|---|"]
        for result in sarif["runs"][0]["results"]:
            icon = LEVEL_ICONS.get(result["level"], "")
            count = result.get("occurrenceCount", len(result.get("locations", [])))
            rule = f"`{result['ruleId']}`"
            if repo and branch:
                rule = f"[{rule}]({rule_url(repo, branch, result['ruleId'])})"
            lines.append(f"| {rule} | {icon} {result['level']} | {count} |")

    if without_entry:
        lines += ["", "## Files without an entry in validation/", ""] + [f"- `{path}`" for path in without_entry]
    if not_loaded:
        lines += ["", "## Declared model dependencies that are not loaded", ""] + [f"- {line}" for line in not_loaded]
    if missing:
        lines += ["", "## Missing model dependencies", "", "A file needs these files, but its header does not lead to "
                  "them: it refers to their objects, or it is built on the grid model they belong to.", "",
                  "| needed | by |", "|---|---|"]
        for needed in sorted(set().union(*missing.values())):
            lines.append(f"| `{needed}` | {', '.join(f'`{Path(p).name}`' for p in sorted(missing) if needed in missing[p])} |")
    lines += ["", "Which files run with which shapes: `validation/*.ttl`. Constraints that count within a dataset "
              "(cardinality, sh:closed, class counts) run on each file alone, everything else on the files of the "
              "model and the files they depend on."]
    (REPORTS / "summary.md").write_text("\n".join(lines) + "\n")


def main():
    os.chdir(REPO_ROOT)  # relative source paths => repo-relative SARIF artifact URIs
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apl", action="append", default=[], metavar="RELEASE=PATH",
                        help="APL checkout per release, e.g. cgmes-3.0=.apl-cgmes (repeatable)")
    args = parser.parse_args()
    for override in args.apl:
        release, _, path = override.partition("=")
        RELEASES[release]["apl"] = path

    print("triplets", triplets.__version__)
    REPORTS.mkdir(exist_ok=True)
    frame, ids = read_instances()
    print(f"parsed {len(frame):,} triples from {len(ids)} files")
    relations = cgmes_tools.get_model_relations(frame)
    unresolved = relations[relations["INSTANCE_ID_TO"].isna()]
    not_loaded = [f"{row.ID_FROM} -[{row.KEY}]-> {row.ID_TO}" for row in unresolved.itertuples()]
    print(f"model dependencies: {len(relations)} declared, {len(unresolved)} not loaded")

    stats, release_sarifs, validated, missing = [], {}, set(), {}
    for release, config in RELEASES.items():
        models, gaps = read_manifest(release, Path(config["apl"]).resolve())
        missing.update(gaps)
        print(f"{release}: {len(gaps)} files with a dependency missing in the header")
        files = sorted({path for model in models for path in model.files})
        validated.update(files)
        frames = []
        for model in models:
            start = time.monotonic()
            located, reported = validate_model(frame, model, config["rdf_map"], ids)
            seconds = time.monotonic() - start
            severities = reported["SEVERITY"].value_counts().to_dict() if len(reported) else {}
            stats.append((model.name, len(model.files), severities, seconds))
            print(f"{model.name}: {len(model.files)} files, {seconds:.1f}s, {severities or 'conforms'}")
            if len(located):  # full unfiltered report incl. context-file findings
                for suffix in ("ttl", "xml"):
                    located.validation.report.to_shacl_report(
                        path=REPORTS / f"{model.name}-shacl-report.{suffix}", report_source=model.name,
                        report_references=sorted({Path(p).name for p in all_shapes(model)}))
            frames.append(reported)
        release_sarifs[release] = export_release(f"shacl-{release}", frames)

        start = time.monotonic()
        schema_sarif, schema_located = run_schema_pass(frame, files, config, release, ids)
        if schema_sarif:
            release_sarifs[f"schema-{release}"] = schema_sarif
            severities = schema_located["SEVERITY"].value_counts().to_dict()
            stats.append((f"schema-{release}", len(files), severities, time.monotonic() - start))
            print(f"schema-{release}: {len(files)} files, {time.monotonic() - start:.1f}s, {severities}")

    write_summary(release_sarifs, stats, sorted(set(ids) - validated), not_loaded, missing)
    for key, sarif in release_sarifs.items():
        if sarif:
            name = key if key.startswith("schema-") else f"shacl-{key}"
            print(f"wrote reports/{name}.sarif: {len(sarif['runs'][0]['results'])} grouped results")
    print(f"wrote {REPORTS / 'summary.md'}")


if __name__ == "__main__":
    main()
