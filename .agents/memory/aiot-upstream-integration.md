---
name: aiot-upstream-integration
description: Pair Octop and Harness fork revisions for AIOT upgrades (同步上游、迁移定制、请求隔离、离线发布).
type: project
updated: 2026-12-26
source: session
evidence:
  - https://github.com/landonzeng/Octop/releases/tag/v1.0.3b12.2
  - https://github.com/landonzeng/Octop/commit/83e6c2358b91ea35e6d24e511b55ec650a652d6f
  - https://github.com/landonzeng/octop-harness/commit/828001b2a2a4044025b84e74eb0dfcb64fd087e9
---
# AIOT upstream integration

AIOT ships a tested pair of fork commits. Historical example only, not local state or a permanent default: `v1.0.3b12.2`, branch `release/aiot-integration-1.0.3b12`, Octop `83e6c2358b91ea35e6d24e511b55ec650a652d6f`, Harness `828001b2a2a4044025b84e74eb0dfcb64fd087e9`.

**Why:** A Git fixture run by a hook previously polluted shared repository configuration in a linked worktree. Independent clones isolate that risk. Matching branch names do not select a dependency, floating refs drift, and installing the Octop wheel alone does not guarantee the custom Harness selected by uv.

**How to apply:** Follow the [root constraints](../../AGENTS.md) for the current task. This fork procedure does not change upstream production release policy.

**Release COS（用户明确规则）:** 只有 `TencentCloud/Octop` 上游可以上传 Release COS。`landonzeng/Octop` 不执行 Desktop、FnOS 或手工 `upload-release-cos.yml` 的 COS 上传，也不得配置 COS secrets 绕过；这些上传任务显示 skipped 是预期结果，不是失败。GitHub Release 构建与附件上传仍按原流程执行。

## Maintenance sequence

1. First check the current repository, branch and working tree for staged, unstaged and untracked changes. Any working directory or branch named in the current task takes precedence. Otherwise, prefer a clean, isolated, independent clone for merges, tests, commits and pushes, not a linked worktree. Verify fetch and push URLs: `upstream` is `TencentCloud/Octop` or `TencentCloud/octop-harness`; `origin` is the corresponding `landonzeng/Octop` or `landonzeng/octop-harness` fork. Check live remote HEADs (never assume `master`), target versions, tags and deployed customization refs. Resolve the actual remote baseline for each repo, not a local b11 checkout. Stop on ambiguity or sync divergence.
2. Fast-forward only the upstream mirrors. Branch separately from each matching stable upstream tag or commit, e.g. Harness `feature/aiot-runtime-<version>` and Octop `release/aiot-integration-<version>`. Compare ancestry and patch equivalents against both remote baselines. Identify changes already accepted upstream; merge the previous custom history if appropriate or port only missing changes, never cherry-pick duplicates. Carry forward the root memory links, index and entries.
3. Follow Harness guidance, run its tests and normal hooks, then push the new branch to its fork when authorized. Read back the full remote SHA and compare it with the tested commit before updating Octop.
4. Preserve compatible dependency extras and version constraints in [pyproject.toml](../../pyproject.toml). Add or update this source using the new verified 40-character SHA in place of the placeholder:

   ```toml
   [tool.uv.sources]
   octop-harness = { git = "https://github.com/landonzeng/octop-harness", rev = "<new-full-Harness-SHA>" }
   ```

   Generate [uv.lock](../../uv.lock) with `uv lock`; review the resolved URL, commit and unrelated churn. Run `uv lock --check`, then `uv sync --frozen`.
5. Run Octop `make all` and normal hooks separately. Complete the regression checks below before an authorized push of the new Octop branch to its fork. Read back its full remote SHA and match it to the tested commit.
   After each authorized merge and push of a new enterprise branch, verify the fork's full remote SHA against the tested commit. Recheck the local main working tree: if there are any staged, unstaged or untracked changes, preserve them, stop and report the paths. Never stash or reset without explicit permission.
   Only within the current task's authorization, automatically switch the clean main working tree to the new branch tracking the pushed fork branch. Verify the branch name, upstream and equality of HEAD, the remote-tracking ref and the verified remote SHA. Leave it checked out; never switch as a background action.
6. Only with explicit release authorization, check the target fork's tag policy, version, triggers and downstream effects in [Release](../../.github/workflows/release.yml), [Docker Publish](../../.github/workflows/docker-publish.yml) and any offline workflow at that revision. Create and push a new unused version tag matching the actual triggers (e.g. `v*`) on the approved commit. Never move an old tag or deploy automatically.

## Acceptance checklist

- [ ] Preserve SSO, browser URL handling, theme and persistent data volume mappings. Test against isolated data.
- [ ] Retain end-to-end tests for arbitrary JSON `extensions` from request through Octop and Harness to tools and scripts. Concurrent A/B requests see only their own snapshots; subsequent omitted values inherit nothing. For scripts, omission removes `OCTOP_EXTENSIONS_JSON`, explicit `null` yields the string `"null"`; in-process both read as `None`.
- [ ] Match the fork Release, tag, Actions runs and actual checkout SHA. Verify offline part count, order and individual SHA-256 checksums, then the complete reassembled archive's SHA-256. Confirm each required architecture (e.g. `linux/amd64`, `linux/arm64`) and variant from artifacts, not just a green workflow.
- [ ] In each target image verify Harness `direct_url.json` or equivalent provenance against the fork URL and pinned SHA; boot in isolation and check health. Record both full SHAs, tag, image digest, checksums, previous known-good pair and restorable configuration/data backups for rollback.
