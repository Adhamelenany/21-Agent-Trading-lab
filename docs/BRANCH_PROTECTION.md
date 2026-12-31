# Branch Protection Rules — 21 Agents Trading Lab

**Status:** P0-13 partially implemented. This document declares the required
branch protection settings for `main`/`master` and release branches.

---

## Required Checks

The following continuous integration checks MUST pass before a PR can be
merged:

| Check Name | Description | Location |
|------------|-------------|----------|
| `backend-quality-gates` | Test suite + pytest collection | `.github/workflows/ci.yml` |
| `frontend-build` | Next.js build completes (Node 20) | `frontend/package.json` |

---

## Branch Protection Settings

Configure in repository **Settings → Branches → Branch protection rules**:

1. **Rule pattern:** `main` (or `master`)
2. **Require a pull request before merging:**
   - ✓ Require PRs
   - ✓ Required approvals: 1
   - ✓ Dismiss stale approvals when new commits are pushed
3. **Status checks:**
   - ✓ Require status checks to pass before merging
   - ✓ Include `backend-quality-gates`
   - ✓ Include `frontend-build`
   - ✓ Require branches to be up to date before merging
4. **Restrictions:**
   - ✓ Restrict who can push to matching branches
   - ✓ Restrict who can dismiss reviews
   - Do not allow force pushes
   - Do not allow deletions

---

## Why These Rules?

- **No force-pushes:** Prevents history rewriting that could corrupt
  the persistent ledger state or hide failed experiments.
- **Status checks:** Every merge must pass the full test suite; the 21-agent
  architecture is sensitive to state corruption.
- **PR approval:** Human review before any change reaches main.
- **CI gates:** Ensures the environment can reproduce locally (Linux/Mac/Windows).

---

## CI Workflow

The workflow file `.github/workflows/ci.yml` runs:

```yaml
jobs:
  backend-quality-gates:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with: {python-version: '3.12'}
      - name: Install backend deps
        run: pip install -r requirements-lock.txt
      - name: Run tests
        run: pytest backend/tests -q --junitxml=results.xml
      - name: Upload results
        uses: actions/upload-artifact@v4
        with: {name: junit, path: results.xml}

  frontend-build:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-node@v4
        with: {node-version: '20', cache: 'npm'}
      - name: Install frontend deps
        run: cd frontend && npm ci
      - name: Build
        run: cd frontend && npm run build
```

---

## GitHub App Permissions

The GitHub App used by Actions must have:

- **Actions:** Read/write
- **Contents:** Read
- **Workflows:** Write (needed to create/update workflow files)

---

## Local Verification

Before pushing, verify locally:

```bash
# Install exactly
pip install -r requirements-lock.txt

# Collect + run tests
python -m pytest backend/tests --collect-only
python -m pytest backend/tests -q

# Verify source identity (optional but recommended)
python scripts/verify_source_identity.py --verify
```

---

## History

- v1.7-closure: P0-12 source identity, P0-13 CI gates prepared.
- P0-13 requires repository owner to apply these settings from the
  GitHub web UI.