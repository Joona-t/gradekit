# Transactional output-safety implementation plan

Objective: make `gradekit analyze` incapable of overwriting its input, refuse implicit replacement of existing outputs, publish complete artifacts atomically, and support a genuinely no-output analysis mode.

Source: `research.md`, selected recommendation 1.

## Scope

In scope:

- Canonical source/LUT/preview collision detection, including existing symlinks.
- Refuse existing output paths unless the user passes `--force`.
- Always refuse source collisions, even with `--force`.
- Reject LUT/preview collisions with each other.
- Stage LUT and preview beside their destinations; validate the staged LUT before publication.
- Publish staged artifacts atomically and roll back publications if a multi-output commit fails.
- Add `--report-only` for analysis/report generation without LUT, preview, or decision-ledger writes.
- Friendly errors, help text, tests, README/manual updates, and bug/iteration log entry.

Out of scope:

- Color math, exposure/WB/skin algorithms, source color management, HDR behavior, frame sampling, JSON recipes, Premiere GUI steps, UXP, packaging, CI, and decision-logger redesign.

## Design contract

1. Resolve user paths once, open the source and each output parent, and retain their descriptor identities through analysis and publication.
2. A destination that resolves to the input, or conservatively aliases its case/Unicode-normalized filename in the same directory, is always an error.
3. LUT and preview destinations must remain distinct under inode, parent-directory, case, and Unicode alias checks.
4. Existing files or symlinks are errors by default; `--force` permits replacement but never directories, special files, or source collisions.
5. Artifact generation occurs only through descriptor-owned sibling staging files; path retargeting cannot redirect writes.
6. The staged LUT must pass existing `.cube` validation before any destination changes, and preview generation must also finish first.
7. Publication never unlinks or overwrites a pathname: new outputs use atomic no-replace rename; forced outputs use atomic swap and retain the prior entry at the reported private path.
8. Handled multi-output failures attempt every rollback action. Concurrent entries are never overwritten; ambiguous prior outputs stay in named recovery files for manual inspection.
9. Post-commit cleanup failures are warnings, not command failures. Process/power interruption remains outside the best-effort rollback guarantee.
10. `--report-only` rejects `--lut`, `--preview`, and `--force`, skips LUT construction, writes no output, and skips the external decision ledger.
11. Existing normal invocations that target new files remain compatible on Unix filesystems with the required atomic rename primitive.

## Implementation checklist

- [x] Add CLI flags and argument-combination validation for `--force` and `--report-only`.
- [x] Add canonical path-equivalence and output preflight helpers.
- [x] Add descriptor-owned sibling staging and non-destructive retention reporting.
- [x] Add atomic multi-artifact publication with no-clobber behavior and rollback.
- [x] Stage and validate LUT output before publication.
- [x] Stage preview output before publication.
- [x] Update report context/output for report-only mode.
- [x] Ensure report-only mode does not call the external decision logger.
- [x] Preserve prior exit-code intent: 0 success, 1 LUT validation failure, 2 input/argument/I/O failure.
- [x] Add regression test: LUT destination equals source; source bytes remain unchanged.
- [x] Add regression test: preview destination equals source; source bytes remain unchanged.
- [x] Add regression test: LUT and preview destinations collide.
- [x] Add regression test: existing output is refused without `--force` and remains unchanged.
- [x] Add regression test: `--force` replaces an existing output with a valid LUT.
- [x] Add regression test: symlink destination resolving to source is refused.
- [x] Add regression test: preview staging failure preserves an existing forced LUT.
- [x] Add regression test: report-only writes no default LUT and skips the logger.
- [x] Add regression test: report-only rejects output/force flags.
- [x] Add regression tests for output-parent symlink retargeting and source moves during commit.
- [x] Add regression tests for case-only aliases and private stage-name substitution.
- [x] Add regression tests for syscall-success-before-raise and interruption rollback.
- [x] Add regression tests for concurrent destination preservation and rollback continuation.
- [x] Add regression tests for unsupported atomic rename, non-fatal post-commit sync failure, and exact forced-output mode.
- [x] Update README CLI reference and safety contract.
- [x] Update the self-contained HTML CLI/agent contract.
- [x] Record the bug, root cause, fix, and prevention in `BUGS_AND_ITERATIONS.md`.
- [x] Run focused CLI/output tests.
- [x] Run the complete test suite without bytecode/cache writes.
- [x] Run CLI help/version smoke tests.
- [x] Run a temporary-directory manual smoke test for no-clobber, force, report-only, and source preservation.
- [x] Verify the final tracked diff contains only intended files and `IMG_7889.cube` remains untouched/untracked.
- [x] Route the multi-file safety change through an independent tier-1 review and address any findings.

## Acceptance criteria

- No supported CLI invocation can replace the input path, including through an existing symlink.
- Existing outputs survive unless `--force` is explicit.
- A generation/validation failure leaves all destination contents unchanged.
- Successful outputs are never visible partially written.
- `--report-only` creates no LUT/preview and does not invoke hidden ledger logging.
- All baseline tests and new safety regressions pass.
- Documentation matches actual behavior.
- No user media, Premiere project, remote GitHub state, or pre-existing untracked file is modified.
