# Contributing & Git Workflow Guidelines

This guide defines the team's Git branching model, commit conventions, pull request rules, and GitHub branch protection configuration aligned with [`docs/IMPLEMENTATION_PLAN.md`](./docs/IMPLEMENTATION_PLAN.md).

---

## 1. Branch Strategy

| Branch | Purpose | Merge Policy |
| :--- | :--- | :--- |
| `main` | Protected integration & release branch. Must remain green in CI at all times. | Updated only via milestone PRs from `dev` (or urgent hotfix PRs). |
| `dev` | Active integration branch where completed daily/feature PRs land. | Updated via PRs from feature branches (`feat/...`, `fix/...`, `infra/...`). |
| `feat/<handle>/<topic>` | Short-lived developer branches (e.g., `feat/aydin/billing-api`, `feat/ismet/order-idempotency`, `feat/metehan/kds-board`). | Rebase/merge latest `dev` before opening a PR; delete after merge. |

---

## 2. Commit Message Convention

Use **Conventional Commits**:

- `feat:` — New user-facing or API functionality
- `fix:` — Bug fix
- `infra:` — Docker, Nginx, Kubernetes, CI/CD, environment config
- `test:` — Unit, integration, E2E, load, or chaos tests
- `docs:` — Documentation, API contracts, README, responsibilities
- `chore:` — Repo scaffolding, dependency updates, housekeeping

Example:
```text
feat(billing): implement close bill flow with ready-order guard (FR-2)
```

---

## 3. Pull Request & Review Rules

1. **Target `dev`** for all feature/daily work. Only milestone merges target `main`.
2. **Minimum 1 teammate approval** is required before merging any PR.
3. **CI must pass** (lint, backend tests, frontend type-check/build once Day 05 CI workflow is active).
4. **Cross-service contract changes** (REST payloads, WebSocket events, Redis channels, shared DB schema) must be announced in the team chat and reflected in `docs/api-contract.md` before merging.
5. **Daily 10-Minute Async Sync (21:30 TRT):** Post 3 lines in team chat — *Done today*, *Working on tomorrow*, *Blockers / API dependencies*.

---

## 4. Module Ownership (`CODEOWNERS`)

| Member | GitHub | Owned Paths |
| :--- | :--- | :--- |
| Aydın Güler | `@aydin-eng` | `docker-compose.yml`, `infra/`, `k8s/`, `.github/`, `services/billing-reports-service/` |
| İsmet Can Sezgin | `@ismetcansezgin` | `services/order-service/`, `services/realtime-gateway/`, `services/stock-worker/`, `tests/load/` |
| Engin Deniz Yazar | `@Nizco07` | `services/shared/`, `services/auth-service/`, `services/menu-stock-service/`, `tests/integration/` |
| Metehan Karagül | `@Metehan29` | `frontend/`, `tests/e2e/` |

---

## 5. GitHub Branch Protection Setup (Repository Admin Checklist)

> **Action for repository owner (`@ismetcansezgin`):** Because only repository admins can activate GitHub Branch Protection rules, apply the following rules in **Settings → Branches → Add branch protection rule** for both `main` and `dev`:

- **Branch name pattern:** `main` (and repeat for `dev`)
  - [x] **Require a pull request before merging**
    - [x] Require approvals: **1**
    - [x] Dismiss stale pull request approvals when new commits are pushed
    - [x] Require review from Code Owners (optional, recommended)
  - [x] **Require status checks to pass before merging** *(enable CI check names once `.github/workflows/ci.yml` lands on Day 05)*
    - [x] Require branches to be up to date before merging
  - [x] **Require conversation resolution before merging**
  - [x] **Do not allow bypassing the above settings** (recommended for `main`)
  - [x] Block force pushes & branch deletions

### Quick CLI Command (for `@ismetcansezgin`)

```bash
# Protect main (run with repo admin credentials)
gh api -X PUT repos/ismetcansezgin/cloud-restaurant-management/branches/main/protection \
  -H "Accept: application/vnd.github+json" \
  --input - <<'EOF'
{
  "required_status_checks": null,
  "enforce_admins": false,
  "required_pull_request_reviews": {
    "dismiss_stale_reviews": true,
    "require_code_owner_reviews": false,
    "required_approving_review_count": 1
  },
  "restrictions": null,
  "required_conversation_resolution": true,
  "allow_force_pushes": false,
  "allow_deletions": false
}
EOF
```

Repeat with `branches/dev/protection` to apply the same baseline to `dev`.
