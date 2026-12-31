#!/usr/bin/env python3
"""Source / Build / Data Identity generator + verifier.

v1.7 P0-12: the single old manifest missed runtime-critical files
(backend/paper/broker.py, backend/paper/settings.py, requirements-lock.txt,
frontend/package-lock.json) and carried a stale agent_17_risk.py blob.
The identity is therefore SPLIT into three explicit, independently
verifiable sections:

  source_identity : every file that changes engine / agents / risk /
                    paper / API / restore / accounting / data logic
                    (backend/**/*.py, scripts/*.py, config/*.json).
  build_identity  : lock files, toolchain manifests, build scripts,
                    frontend source/assets and the CI workflow.
  data_identity   : the committed data registry / policy files plus the
                    declared dataset manifests (raw market data is never
                    committed; manifests are built at runtime with
                    scripts/build_dataset_manifest.py and verified with
                    engine.data.audit.verify_manifest).

Each entry carries:
  - git_blob_sha1  (sha1("blob <len>\\0" + content)) - what git stores;
  - sha256 of the content;
  - byte size.

The verifier recomputes the ACTUAL runtime-critical file set from the
tree for every section, so adding OR removing a runtime-critical file
without regenerating the manifest is a FAILURE (never a silent pass),
and hashes are compared per section (a changed lock file fails Build
Identity, a changed broker fails Source Identity).

v1.8 exec-spec: a COMMITTED identity can never record its own commit
SHA (the SHA depends on the identity file's own content - a
self-reference is impossible). ``--expected-commit`` is therefore a
HARD error only when passed EXPLICITLY (the CI gate that first
regenerates the identity AT the tested SHA); the ambient env binding
(PR_HEAD_SHA / GITHUB_SHA, e.g. a plain ``--verify`` in CI) is advisory
- a mismatch is recorded as a note. File drift remains a hard error in
every mode.

Modes:
  --generate [--expected-commit SHA]
  --verify   [--expected-commit SHA]

--expected-commit binds the tested_source_commit recorded in the
manifest to the expected SHA (explicit = hard error on mismatch).
Usage: python scripts/verify_source_identity.py --generate|--verify
"""
import argparse
import datetime
import hashlib
import json
import os
import subprocess
import sys

_repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
_IDENTITY_REL = os.path.join("docs", "evidence", "rc032-source-identity.json")

# ---- data identity declarative registry -----------------------------
# Raw OHLCV datasets are NEVER committed to the repo. The registry and
# policy files below declare where data comes from, what tiers exist and
# how a runtime manifest is verified. Runtime manifests, when a run
# produces one, live under data/manifests/ and are picked up below.
_DATA_REGISTRY_FILES = [
    "docs/DATA_SOURCES.md",
]
_DATA_MANIFEST_DIRS = ["data/manifests"]
_DATA_TIERS = ["synthetic_experiment", "real_exploratory_short",
               "historical_research"]


def _walk(root, rel_dir, suffix=".py", skip_parts=("__pycache__",)):
    base = os.path.join(root, rel_dir)
    out = []
    if not os.path.isdir(base):
        return out
    for cur, dirs, files in os.walk(base):
        dirs[:] = [d for d in dirs
                   if d not in skip_parts and d not in
                   (".venv", "venv", "node_modules", ".next", ".git")]
        for name in files:
            if suffix and not name.endswith(suffix):
                continue
            p = os.path.join(cur, name)
            rel = os.path.relpath(p, root).replace("\\", "/")
            out.append(rel)
    return sorted(out)


def runtime_sets(root=None):
    """The ACTUAL runtime-critical files on the tree, per identity."""
    root = root or _repo_root
    source_files = []
    source_files += _walk(root, "backend", ".py")
    source_files += _walk(root, "scripts", ".py")
    cfg = os.path.join(root, "config")
    if os.path.isdir(cfg):
        source_files += sorted(
            os.path.relpath(os.path.join(cfg, n), root).replace("\\", "/")
            for n in os.listdir(cfg) if n.endswith(".json"))
    source_files = sorted(set(source_files))

    build_files = []
    for rel in ("requirements.txt", "requirements-lock.txt",
                "frontend/package.json", "frontend/package-lock.json",
                "frontend/next.config.mjs"):
        if os.path.exists(os.path.join(root, rel)):
            build_files.append(rel)
    build_files += _walk(root, "frontend/app", "")
    build_files += _walk(root, "frontend/components", "")
    build_files += _walk(root, "frontend/lib", "")
    build_files += _walk(root, ".github/workflows", ".yml")
    build_files += _walk(root, ".github/workflows", ".yaml")
    build_files += _walk(root, "docs/ci", ".yml")
    build_files = sorted(set(build_files))

    data_files = [rel for rel in _DATA_REGISTRY_FILES
                  if os.path.exists(os.path.join(root, rel))]
    for mdir in _DATA_MANIFEST_DIRS:
        data_files += _walk(root, mdir, ".json")
    data_files = sorted(set(data_files))
    return {"source": source_files, "build": build_files,
            "data": data_files}


def git_blob_sha1(path):
    with open(path, "rb") as f:
        data = f.read()
    return hashlib.sha1(b"blob %d\x00" % len(data) + data).hexdigest()


def _git(*args):
    """Run a git command inside the repo; None when git is unavailable
    or the tree is not a git work tree."""
    try:
        return subprocess.run(
            ["git", *args], cwd=_repo_root, capture_output=True, text=True,
            timeout=30, check=True).stdout.strip()
    except Exception:
        return None


def _source_metadata():
    commit = _git("rev-parse", "HEAD")
    branch = _git("rev-parse", "--abbrev-ref", "HEAD")
    dirty = _git("status", "--porcelain")
    return {"tested_source_commit": commit,
            "pr_head_sha": commit,
            "branch": branch,
            "work_tree_clean": (dirty == "") if dirty is not None else None}


def _hash_entry(path):
    with open(path, "rb") as f:
        data = f.read()
    return {"git_blob_sha1": git_blob_sha1(path),
            "sha256": hashlib.sha256(data).hexdigest(),
            "bytes": len(data)}


def _section(root, rels):
    files = {}
    missing = []
    for rel in rels:
        path = os.path.join(root, rel)
        if not os.path.exists(path):
            missing.append(rel)
            continue
        files[rel] = _hash_entry(path)
    return files, missing


def build_identity(root=None):
    root = root or _repo_root
    sets = runtime_sets(root)
    src, src_missing = _section(root, sets["source"])
    bld, bld_missing = _section(root, sets["build"])
    dat, dat_missing = _section(root, sets["data"])
    union = {}
    union.update(dat)
    union.update(bld)
    union.update(src)
    ident = {
        "schema": "rc032-source-identity/v3-split",
        "generated_at": datetime.datetime.now(
            datetime.timezone.utc).isoformat(),
        "source_identity": {
            "file_count": len(src),
            "files": src,
            "missing_files": src_missing,
        },
        "build_identity": {
            "file_count": len(bld),
            "files": bld,
            "missing_files": bld_missing,
            "toolchain": {"python": "3.12", "node": "20"},
        },
        "data_identity": {
            "file_count": len(dat),
            "files": dat,
            "missing_files": dat_missing,
            "registry": "docs/DATA_SOURCES.md",
            "tiers": list(_DATA_TIERS),
            "committed_datasets": False,
            "manifest_dirs": list(_DATA_MANIFEST_DIRS),
            "manifest_builder": "scripts/build_dataset_manifest.py",
            "policy": ("raw OHLCV data is never committed; runtime "
                       "dataset manifests declare coverage, hashes, "
                       "source, timezone, sessions, tier and licenses "
                       "and are verified with "
                       "engine.data.audit.verify_manifest"),
        },
        # backward-compatible union view (T38/T39 and older tooling)
        "declared_file_count": len(union),
        "files": union,
        "missing_files": sorted(set(src_missing + bld_missing
                                    + dat_missing)),
        "tested_source_commit": None,
        "pr_head_sha": None,
        "branch": None,
        "work_tree_clean": None,
    }
    ident.update(_source_metadata())
    return ident


def _verify_section(root, declared_files, actual_rels):
    mismatches, missing, unlisted = [], [], []
    declared = dict(declared_files or {})
    keys = set(declared)
    actual = set(actual_rels)
    for rel in sorted(keys - actual):
        missing.append(rel)
    for rel in sorted(actual - keys):
        unlisted.append(rel)
    for rel, rec in sorted(declared.items()):
        path = os.path.join(root, rel)
        if not os.path.exists(path):
            if rel not in missing:
                missing.append(rel)
            continue
        data = open(path, "rb").read()
        actual_blob = hashlib.sha1(
            b"blob %d\x00" % len(data) + data).hexdigest()
        actual_sha = hashlib.sha256(data).hexdigest()
        if actual_blob != rec.get("git_blob_sha1") or \
                actual_sha != rec.get("sha256"):
            mismatches.append({"file": rel,
                               "declared": rec.get("git_blob_sha1"),
                               "actual": actual_blob})
    return {"mismatches": mismatches, "missing": sorted(set(missing)),
            "unlisted": unlisted,
            "ok": not (mismatches or missing or unlisted)}


def verify(expected_commit=None, root=None):
    root = root or _repo_root
    ident_path = os.path.join(root, _IDENTITY_REL)
    with open(ident_path) as f:
        ident = json.load(f)
    actual_sets = runtime_sets(root)
    errors, notes = [], []
    legacy = ident.get("schema") != "rc032-source-identity/v3-split"
    if legacy:
        # legacy v2 manifest: verify its single files table (kept so a
        # freshly checked-out old tag still gives a meaningful report)
        sections = {"legacy": _verify_section(
            root, ident.get("files", {}), actual_sets["source"])}
    else:
        sections = {
            "source": _verify_section(
                root, ident.get("source_identity", {}).get("files", {}),
                actual_sets["source"]),
            "build": _verify_section(
                root, ident.get("build_identity", {}).get("files", {}),
                actual_sets["build"]),
            "data": _verify_section(
                root, ident.get("data_identity", {}).get("files", {}),
                actual_sets["data"]),
        }
        for key in ("source_identity", "build_identity", "data_identity"):
            sec = ident.get(key)
            if not isinstance(sec, dict) or \
                    sec.get("file_count") != len(sec.get("files", {})):
                errors.append({"kind": "section_count_mismatch",
                               "section": key})
    for name, sec in sections.items():
        if not sec["ok"]:
            errors.append({"kind": f"{name}_identity_drift",
                           "section": name,
                           "missing": sec["missing"],
                           "unlisted": sec["unlisted"],
                           "mismatches": len(sec["mismatches"])})
    declared_count = ident.get("declared_file_count")
    if declared_count != len(ident.get("files", {})):
        errors.append({"kind": "declared_file_count_mismatch",
                       "declared": declared_count,
                       "actual_entries": len(ident.get("files", {}))})
    for field in ("tested_source_commit", "branch"):
        if not ident.get(field):
            errors.append({"kind": "metadata_missing", "field": field})
    current = _source_metadata()
    head = current.get("tested_source_commit")
    tested = ident.get("tested_source_commit")
    commit_advanced = bool(head and tested and head != tested)
    expected = expected_commit or os.environ.get("PR_HEAD_SHA") or \
        os.environ.get("GITHUB_SHA")
    # v1.8 exec-spec: a COMMITTED identity can never record its own
    # commit SHA (the SHA depends on the identity file's own content -
    # self-reference is impossible), so the AMBIENT env binding
    # (PR_HEAD_SHA / GITHUB_SHA, e.g. a plain `--verify` in CI) is
    # ADVISORY: a declared commit different from the ambient SHA is a
    # NOTE. Only an EXPLICIT --expected-commit (the CI gate that first
    # regenerates the identity AT the tested SHA) is a hard error.
    # File drift remains a hard error in every mode.
    explicit_expected = bool(expected_commit)
    if expected:
        if tested and tested != expected:
            mismatch = {"kind": "tested_source_commit_vs_pr_head",
                        "declared": tested, "expected": expected}
            if explicit_expected:
                errors.append(mismatch)
            else:
                notes.append(mismatch)
        if head and head != expected:
            notes.append({"kind": "checkout_head_differs_from_expected",
                          "head": head, "expected": expected})
    if current.get("branch") and ident.get("branch") and \
            current["branch"] != ident.get("branch"):
        notes.append({"kind": "branch_moved_after_merge",
                      "declared": ident.get("branch"),
                      "actual": current["branch"]})
    any_drift = any(not s["ok"] for s in sections.values())
    if commit_advanced and any_drift:
        errors.append({"kind": "tested_source_commit_mismatch_with_drift",
                       "declared": tested, "actual": head})
    all_matched = not any_drift and not errors
    result = {
        "verified_at": datetime.datetime.now(
            datetime.timezone.utc).isoformat(),
        "identity_file": _IDENTITY_REL.replace("\\", "/"),
        "schema": ident.get("schema"),
        "tested_source_commit": tested,
        "pr_head_sha": ident.get("pr_head_sha"),
        "branch": ident.get("branch"),
        "current_head": head,
        "expected_commit": expected,
        "commit_advanced": commit_advanced,
        "files_checked": len(ident.get("files", {}) or {}),
        "declared_file_count": declared_count,
        "sections": {
            name: {
                "ok": sec["ok"],
                "mismatches": sec["mismatches"],
                "missing": sec["missing"],
                "unlisted": sec["unlisted"],
            } for name, sec in sections.items()},
        # flat compatibility fields
        "mismatches": [m for sec in sections.values()
                       for m in sec["mismatches"]],
        "missing": sorted({m for sec in sections.values()
                          for m in sec["missing"]}),
        "unlisted": sorted({u for sec in sections.values()
                            for u in sec["unlisted"]}),
        "errors": errors,
        "notes": notes,
        "all_matched": all_matched,
    }
    return result


def main(argv):
    ap = argparse.ArgumentParser()
    ap.add_argument("--generate", action="store_true")
    ap.add_argument("--verify", action="store_true")
    ap.add_argument("--expected-commit", default=None)
    args = ap.parse_args(argv)
    if args.generate:
        ident = build_identity()
        out = os.path.join(_repo_root, _IDENTITY_REL)
        os.makedirs(os.path.dirname(out), exist_ok=True)
        with open(out, "w", encoding="utf-8") as f:
            json.dump(ident, f, indent=2, sort_keys=True)
            f.write("\n")
        print(f"identity written: {out} "
              f"(source={ident['source_identity']['file_count']}, "
              f"build={ident['build_identity']['file_count']}, "
              f"data={ident['data_identity']['file_count']}, "
              f"missing={len(ident['missing_files'])})")
        if ident["missing_files"]:
            print("MISSING:", ident["missing_files"])
            return 1
        return 0
    if args.verify:
        result = verify(expected_commit=args.expected_commit)
        print(json.dumps(result, indent=2))
        return 0 if result["all_matched"] else 1
    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
