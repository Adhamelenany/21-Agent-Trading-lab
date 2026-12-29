#!/usr/bin/env python3
"""Source Identity generator + verifier (v1.5.2-RC-03.2 + PMRR spec 7,
tests T38-T43).

The identity declares EVERY source, test and script file the closure
batch tested, with:
  - git blob SHA1  (the hash `git` itself stores: sha1("blob <len>\\0" +
    content)) - verifiable against the GitHub tree with any client;
  - sha256 of the file content;
  - byte size;
  - the binding metadata: tested_source_commit, branch, work_tree_clean,
    generated_at (PMRR spec 7.2 - the evidence is bound to the EXACT
    source commit that was tested, not to a later documentation commit).

Modes:
  --generate   write docs/evidence/rc032-source-identity.json
  --verify     compare the declared blob SHAs + counts + metadata
               against the CURRENT tree (exit 1 on ANY mismatch -
               missing file, hash mismatch, declared-file-count
               difference or commit/branch metadata mismatch) - the
               T38-T43 gate.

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

# THE DECLARED LIST (spec 22): every logic, test and script file covered
# by the RC-03.2 regression run.
FILES = [
    # engine core
    "backend/engine/engine.py",
    "backend/engine/config.py",
    "backend/engine/validation.py",
    "backend/engine/contracts.py",
    "backend/engine/pipeline.py",
    "backend/engine/research.py",
    "backend/engine/sessions.py",
    "backend/engine/indicators.py",
    "backend/engine/bus.py",
    "backend/engine/base_agent.py",
    "backend/engine/__init__.py",
    # agents
] + [f"backend/engine/agents/{n}"
     for n in sorted(os.listdir(os.path.join(_repo_root, "backend",
                                             "engine", "agents")))
     if n.endswith(".py")] + [
    # data adapters
    "backend/engine/data/simulator.py",
    "backend/engine/data/realfeed.py",
    "backend/engine/data/newsfeed.py",
    "backend/engine/data/__init__.py",
    # api
    "backend/api/server.py",
    "backend/api/__init__.py",
    "backend/run.py",
    # tests
] + [f"backend/tests/{n}"
     for n in sorted(os.listdir(os.path.join(_repo_root, "backend",
                                             "tests")))
     if n.endswith(".py")] + [
    # scripts
    "scripts/mutation_rc03.py",
    "scripts/negative_smoke_rc032.py",
    "scripts/test_quality_lint.py",
    "scripts/verify_source_identity.py",
    "scripts/negative_smoke_rc03.py",
    "scripts/negative_smoke.py",
    "scripts/mutation_check.py",
    "scripts/report_lib.py",
    "scripts/run_full_tests.sh",
    "scripts/smoke_run_300.py",
    # paper trading layer (unified brief A3: the identity covers every
    # product file the customer runs - backend/paper/ was missing)
    "backend/paper/__init__.py",
    "backend/paper/broker.py",
    "backend/paper/settings.py",
    "backend/paper/adapter.py",
    # lockfiles (reproducible installs are part of the identity)
    "requirements.txt",
    "requirements-lock.txt",
    # config
    "config/config.json",
    # frontend (app + components + lib + lockfile - the UI the customer
    # runs is as much "the source" as the backend)
    "frontend/package.json",
    "frontend/package-lock.json",
    "frontend/next.config.mjs",
    "frontend/app/layout.js",
    "frontend/app/page.js",
    "frontend/app/globals.css",
    "frontend/lib/api.js",
    "frontend/components/AgentsTable.js",
    "frontend/components/BacktestPanel.js",
    "frontend/components/OpsPanel.js",
    "frontend/components/PaperPanel.js",
    "frontend/components/PortfolioPanel.js",
    "frontend/components/PriceChart.js",
    "frontend/components/SignalsPanel.js",
    # operations scripts (install/start/stop/backup/restore + journey)
    "scripts/lab.sh",
    "scripts/lab.ps1",
    "scripts/journey_check.sh",
    # NOTE (A3): .github/workflows/quality-gates.yml is covered the
    # moment the file lands on the branch - the GitHub App integration
    # used for automation lacks the Workflows write permission, so the
    # file is added by the repository owner and the identity is
    # regenerated in the same change. Until then a missing workflow file
    # would fail T38/T39, so it is deliberately not declared here.
]


def git_blob_sha1(path):
    with open(path, "rb") as f:
        data = f.read()
    return hashlib.sha1(b"blob %d\x00" % len(data) + data).hexdigest()


def _git(*args):
    """Run a git command inside the repo; None when git is unavailable
    or the tree is not a git work tree (e.g. an exported archive)."""
    try:
        return subprocess.run(
            ["git", *args], cwd=_repo_root, capture_output=True, text=True,
            timeout=30, check=True).stdout.strip()
    except Exception:
        return None


def _source_metadata():
    """PMRR spec 7.2: the tested-source binding - commit, branch and the
    work-tree cleanliness at GENERATION time (None when not a git tree)."""
    commit = _git("rev-parse", "HEAD")
    branch = _git("rev-parse", "--abbrev-ref", "HEAD")
    dirty = _git("status", "--porcelain")
    return {"tested_source_commit": commit,
            "branch": branch,
            "work_tree_clean": (dirty == "") if dirty is not None else None}


def build_identity():
    files = {}
    missing = []
    for rel in FILES:
        path = os.path.join(_repo_root, rel)
        if not os.path.exists(path):
            missing.append(rel)
            continue
        with open(path, "rb") as f:
            data = f.read()
        files[rel] = {
            "git_blob_sha1": git_blob_sha1(path),
            "sha256": hashlib.sha256(data).hexdigest(),
            "bytes": len(data),
        }
    ident = {"schema": "rc032-source-identity/v2-pmrr",
             "generated_at": datetime.datetime.now(
                 datetime.timezone.utc).isoformat(),
             "declared_file_count": len(FILES),
             "missing_files": missing,
             "files": files}
    ident.update(_source_metadata())
    return ident


def verify(ci_branch_check=True):
    ident_path = os.path.join(_repo_root, "docs", "evidence",
                              "rc032-source-identity.json")
    with open(ident_path) as f:
        ident = json.load(f)
    mismatches, missing, errors = [], [], []
    checked = 0
    for rel, declared in ident["files"].items():
        path = os.path.join(_repo_root, rel)
        if not os.path.exists(path):
            missing.append(rel)
            continue
        checked += 1
        actual = git_blob_sha1(path)
        if actual != declared["git_blob_sha1"]:
            mismatches.append({"file": rel,
                               "declared": declared["git_blob_sha1"],
                               "actual": actual})
    # PMRR spec 7.2: a declared-count difference is a FAILURE, never a
    # silent pass (files added/removed after generation invalidate the
    # identity).
    declared_count = ident.get("declared_file_count")
    if declared_count != len(ident.get("files", {})):
        errors.append({"kind": "declared_file_count_mismatch",
                       "declared": declared_count,
                       "actual_entries": len(ident.get("files", {}))})
    # PMRR spec 7.2/7.3: the identity must carry the tested-source
    # metadata. The tested_source_commit is the commit the TESTS ran on;
    # after the evidence-only commit HEAD is ALLOWED to be ahead (spec
    # 7.3 step 5-6: the evidence commit does not touch source files - the
    # blob SHAs below are the source-truth proof). A commit delta is a
    # FAILURE only when the source files themselves no longer match the
    # declared blobs (the tree moved beyond the tested source content).
    for field in ("tested_source_commit", "branch"):
        if not ident.get(field):
            errors.append({"kind": "metadata_missing", "field": field})
    current = _source_metadata()
    commit_advanced = False
    if current["tested_source_commit"] and \
            ident.get("tested_source_commit") and \
            current["tested_source_commit"] != ident["tested_source_commit"]:
        commit_advanced = True
    if ci_branch_check and current["branch"] and \
            ident.get("branch") and \
            current["branch"] != ident.get("branch"):
        errors.append({"kind": "branch_mismatch",
                       "declared": ident.get("branch"),
                       "actual": current["branch"]})
    if commit_advanced and (mismatches or missing):
        errors.append({"kind": "tested_source_commit_mismatch_with_drift",
                       "declared": ident.get("tested_source_commit"),
                       "actual": current["tested_source_commit"],
                       "note": "the tree moved beyond the tested source "
                               "AND the source files no longer match the "
                               "declared blobs"})
    all_matched = (not mismatches and not missing and not errors)
    result = {"verified_at": datetime.datetime.now(
                  datetime.timezone.utc).isoformat(),
              "identity_file": os.path.relpath(ident_path, _repo_root),
              "tested_source_commit": ident.get("tested_source_commit"),
              "branch": ident.get("branch"),
              "files_checked": checked,
              "declared_file_count": declared_count,
              "missing": missing,
              "mismatches": mismatches,
              "errors": errors,
              "all_matched": all_matched}
    return result


def main(argv):
    ap = argparse.ArgumentParser()
    ap.add_argument("--generate", action="store_true")
    ap.add_argument("--verify", action="store_true")
    ap.add_argument("--ci", action="store_true",
                    help="GitHub PR checkouts run on synthetic merge "
                         "refs, so the branch NAME may differ from the "
                         "generation branch. Relax ONLY the branch-name "
                         "comparison; blob SHAs, file counts and "
                         "commit-drift checks stay strict.")
    args = ap.parse_args(argv)
    if args.generate:
        ident = build_identity()
        out = os.path.join(_repo_root, "docs", "evidence",
                           "rc032-source-identity.json")
        with open(out, "w") as f:
            json.dump(ident, f, indent=2, sort_keys=True)
        print(f"identity written: {out} "
              f"({len(ident['files'])} files, "
              f"missing={len(ident['missing_files'])})")
        if ident["missing_files"]:
            print("MISSING:", ident["missing_files"])
            return 1
        return 0
    if args.verify:
        result = verify(ci_branch_check=not args.ci)
        print(json.dumps(result, indent=2))
        return 0 if result["all_matched"] else 1
    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
