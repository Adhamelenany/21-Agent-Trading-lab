#!/usr/bin/env python3
"""Source Identity generator + verifier (v1.5.2-RC-03.2, spec 11/22,
tests T38-T43).

The identity declares EVERY source, test and script file the RC-03.2
closure tested, with:
  - git blob SHA1  (the hash `git` itself stores: sha1("blob <len>\\0" +
    content)) - verifiable against the GitHub tree with any client;
  - sha256 of the file content;
  - byte size.

Modes:
  --generate   write docs/evidence/rc032-source-identity.json
  --verify     compare the declared blob SHAs against the CURRENT tree
               (exit 1 on any mismatch) - the T38-T43 gate.

Usage: python scripts/verify_source_identity.py --generate|--verify
"""
import argparse
import datetime
import hashlib
import json
import os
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
    # config
    "config/config.json",
    "requirements.txt",
]


def git_blob_sha1(path):
    with open(path, "rb") as f:
        data = f.read()
    return hashlib.sha1(b"blob %d\x00" % len(data) + data).hexdigest()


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
    return {"schema": "rc032-source-identity/v1",
            "generated_at": datetime.datetime.now(
                datetime.timezone.utc).isoformat(),
            "declared_file_count": len(FILES),
            "missing_files": missing,
            "files": files}


def verify():
    ident_path = os.path.join(_repo_root, "docs", "evidence",
                              "rc032-source-identity.json")
    with open(ident_path) as f:
        ident = json.load(f)
    mismatches, missing = [], []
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
    all_matched = (not mismatches and not missing)
    result = {"verified_at": datetime.datetime.now(
                  datetime.timezone.utc).isoformat(),
              "identity_file": os.path.relpath(ident_path, _repo_root),
              "files_checked": checked,
              "missing": missing,
              "mismatches": mismatches,
              "all_matched": all_matched}
    return result


def main(argv):
    ap = argparse.ArgumentParser()
    ap.add_argument("--generate", action="store_true")
    ap.add_argument("--verify", action="store_true")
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
        result = verify()
        print(json.dumps(result, indent=2))
        return 0 if result["all_matched"] else 1
    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
