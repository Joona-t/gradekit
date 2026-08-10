# GradeKit audit research

Collection time: 2026-08-09T21:08:50Z–2026-08-10 (Europe/Helsinki)

Scope: `Joona-t/gradekit`, local repository checkout, default branch `main`.

Evidence state:

- Local `HEAD`: `0d31612efa1b2a13bb35efdf250a7064823566fc`.
- GitHub `main`: `0d31612efa1b2a13bb35efdf250a7064823566fc` at collection time.
- Pre-existing workspace state: untracked `IMG_7889.cube`; no tracked or staged diff.
- Baseline verification: `PYTHONDONTWRITEBYTECODE=1 python3 -m pytest -q -p no:cacheprovider` passed 24 tests in 0.71 seconds.
- GitHub metadata: public MIT repository, no Actions workflows, releases, tags, open issues, or branch protection at collection time.
- No Premiere project, user media, or GUI was opened or changed during the audit.

## Product and architecture map

The product has two distinct layers:

1. The Python CLI reads one image/video frame, estimates white balance/exposure/skin diagnostics, writes a `.cube` LUT, optionally writes a before/after preview, and prints a human-readable report (`gradekit/cli.py:83-142`).
2. `skills/premiere-grade-bot/SKILL.md` is a prose-driven screen-control workflow that applies either typed Lumetri values or the LUT to a live Premiere project (`skills/premiere-grade-bot/SKILL.md:17-36,60-93`).

The Python modules are separated clearly by responsibility: frame I/O, color math, white balance, exposure, skin diagnostics, LUT generation, reporting, and CLI orchestration. Subprocess calls use argument arrays rather than a shell (`gradekit/frameio.py:61-90,132-140`). Temporary extracted frames are cleaned in a `finally` block (`gradekit/frameio.py:127-148`). These are verified strengths.

## Verified findings

### P0 — output paths can overwrite source media or unrelated files

- `--lut` and `--preview` accept unrestricted paths (`gradekit/cli.py:74-77`).
- The LUT path is opened directly with truncating mode `"w"` before validation (`gradekit/lut.py:76-89`; call site `gradekit/cli.py:113-117`).
- Preview output is written directly (`gradekit/cli.py:119-123`; `gradekit/frameio.py:231-242`).
- Therefore `--lut clip.mov` can truncate the input video after its frame is loaded, and `--preview frame.png` can replace the input image with a side-by-side preview.
- Existing LUTs/previews are silently replaced. A symlink output path follows its target during direct open/save.
- This contradicts the manual's documented contract that the tool never overwrites source media (`How it works.html:486-494`).
- Existing tests use distinct new output paths and do not cover collision, overwrite refusal, symlinks, atomicity, or rollback (`tests/test_cli.py:6-32`).

### P1 — the CLI-to-Premiere handoff is unstructured and loses safety provenance

- The manual calls stdout structured (`How it works.html:481-492`), but the CLI emits only human prose; there is no JSON/manifest option (`gradekit/cli.py:54-80`; `gradekit/report.py:59-176`).
- The LUT header is generic and contains no source identity, sampled timestamp, transfer function, gains, exposure, contrast, tool version, or hash (`gradekit/lut.py:76-90`).
- HDR transfer is only printed to stderr and stored transiently in an internal info dict (`gradekit/frameio.py:94-111,186-204`). The report and Premiere skill do not gate on it.
- Agents must scrape prose and separately remember which LUT belongs to which take, weakening reliability and recovery.

### P1 — Premiere Method A overstates fidelity

- The skill calls typed Lumetri values exact and makes that the default (`skills/premiere-grade-bot/SKILL.md:17-30`).
- Temperature/Tint are explicitly empirical approximations because Lumetri's mapping is proprietary (`gradekit/whitebalance.py:21-27,97-115`).
- The LUT applies the actual measured channel gains and exposure pipeline (`gradekit/lut.py:47-56`). No test establishes equivalence between typed values and the LUT.
- The skill contains footage-specific Outlast values (`skills/premiere-grade-bot/SKILL.md:95-110`), increasing stale/wrong-take risk.

### P1 — Premiere mutation lacks a recovery transaction

- The skill requires confirmation and screenshot checks, which are useful safeguards (`skills/premiere-grade-bot/SKILL.md:45-63`).
- It creates, places, resizes, selects, and grades an adjustment layer in a live project (`skills/premiere-grade-bot/SKILL.md:71-93`).
- It has no required sequence duplicate/project checkpoint, stable project/sequence/source identity assertion, existing-GradeKit-layer check, undo/rollback procedure, or cleanup for a partially applied grade.
- Premiere autosave and localization behavior were not runtime-tested; those remain assumptions.

### P1 — current color-management instructions are incomplete

- The repository documents an empirically verified HLG failure and tells users to reinterpret the source as Rec.709 before using the SDR LUT (`BUGS_AND_ITERATIONS.md:5-25`; `gradekit/frameio.py:94-111`).
- Current Adobe documentation (checked 2026-08-10) says Premiere color management transforms source media into a sequence working color space and that Look LUTs must be assigned the color space for which they were designed. It also recommends choosing the intended sequence Color Setup for SDR/HDR delivery rather than treating source override as a universal fix:
  - https://helpx.adobe.com/premiere/desktop/correct-color/set-up-color-management/about-color-management.html
  - https://helpx.adobe.com/premiere/desktop/correct-color/set-up-color-management/lumetri-enhancements.html
  - https://helpx.adobe.com/premiere/desktop/correct-color/set-up-color-management/configuring-sequence-color-management.html
- The repository workflow does not preflight source, working, LUT, and output color spaces together. The one-project Rec.709 override is verified project history, but its universal applicability is not verified.

### P1 — grading safety has known gaps beyond literal clipping

- The tool still grades one frame by default at approximately 10% duration (`gradekit/frameio.py:114-125`).
- `--brightest` samples 5%–95% and selects one frame by encoded luma p99.5 (`gradekit/frameio.py:151-183`). It does not aggregate scene changes, WB drift, skin, or per-channel clipping across time.
- The open iteration log explicitly records that a bright-but-not-clipped white subject can look featureless while producing no highlight recommendation (`BUGS_AND_ITERATIONS.md:44-47`).
- Exposure's positive-lift cap runs before white-balance gains (`gradekit/cli.py:92-103`; `gradekit/exposure.py:75-83`), while the final LUT combines both (`gradekit/lut.py:47-56`). A reproduced synthetic case introduced final channel clipping after a nominally safe exposure calculation. This reproduction is diagnostic evidence, not a representative-footage benchmark.
- Clip detection counts any channel near 0/1 (`gradekit/exposure.py:62-67`); saturated primaries can therefore be mislabeled simultaneously as blown and crushed. A pure-red synthetic reproduction produced 100% for both. No saturated-primary regression test exists.

### P1 — input color-space assumptions are advisory, not fail-closed

- Images are converted to 8-bit RGB without an explicit ICC workflow (`gradekit/frameio.py:49-58`).
- Video probing reads only `color_transfer`; it does not retain primaries, matrix, or range (`gradekit/frameio.py:78-91`).
- ffmpeg emits `rgb24`, after which the tool applies the sRGB transfer function (`gradekit/frameio.py:130-145`; `gradekit/cli.py:88-90`).
- HLG/PQ produces a warning but still emits a successful LUT. Probe failure/missing ffprobe is indistinguishable from verified SDR.
- The README honestly limits the intended domain to SDR/Rec.709-ish 8-bit material (`README.md:176-184`), but automation does not enforce that contract.

### P1 — parameter/resource limits and process timeouts are incomplete

- Only LUT size `<2` is rejected; there is no upper bound (`gradekit/cli.py:76,83-86`). LUT allocation is cubic (`gradekit/lut.py:59-73`).
- `--brightest N` is unbounded and launches one ffmpeg process per sample (`gradekit/cli.py:66-69`; `gradekit/frameio.py:168-180`).
- ffprobe calls use 30-second timeouts; ffmpeg frame extraction has no timeout (`gradekit/frameio.py:61-90,127-143`).
- `--contrast` accepts negative, non-finite, and very large values; negative values silently become identity (`gradekit/cli.py:78-79`; `gradekit/lut.py:28-44`).
- Memory/time impact is inferred from allocation/process structure; no 4K/HDR performance benchmark was run.

### P2 — neutral and skin diagnostics can express unsupported confidence

- Out-of-bounds regions are clamped to the frame and can collapse to an edge pixel instead of failing (`gradekit/frameio.py:217-228`).
- Every explicit neutral patch is labeled high confidence regardless of size, variance, saturation, clipping, or gain clamp (`gradekit/whitebalance.py:118-136`).
- Skin is judged after WB but before final exposure/contrast (`gradekit/cli.py:101-110`).
- The stated healthy hue band is 20–40 degrees, but hues 15–20 are not flagged (`gradekit/skin.py:22-25,78-86`). Achromatic samples have no uncertainty path.
- These are diagnostic-only features, reducing destructive risk, but the confidence language can still mislead automation.

### P2 — hidden environment-specific logging violates the documented write contract

- Every successful analysis attempts to import and execute `~/.claude/data/grade-decisions/log_decision.py` (`gradekit/cli.py:27-37,134-141`).
- Errors are silently discarded and the external module is not part of this repository.
- This is not verified remote collection, but it is an undocumented local side effect outside the declared LUT/preview outputs. Its implementation, schema, permissions, and network behavior were not audited.

### P2 — automated verification and distribution are thin

- Baseline unit tests pass, but video extraction, HDR warning propagation, failure injection, output collision, atomicity, parameter bounds, report schema, install/console-script behavior, and real Premiere behavior are untested.
- No tracked GitHub Actions workflow exists.
- `pyproject.toml` defines the package and console script but has no project URLs, classifiers, keywords, dev/test extra, or tool configuration (`pyproject.toml:5-28`).
- Package discovery includes only `gradekit*`, so the HTML manual and Premiere skill are repository-only assets rather than wheel-delivered artifacts.
- No release or tag exists on GitHub at collection time.

## High-value workflow opportunities

1. A versioned JSON grade recipe containing source identity, sample strategy/timestamp, probe status, color contract, exact gains, approximate Lumetri values, tonal dials, LUT hash, and validation results.
2. Premiere preflight that validates project/sequence/source identity, sequence working/output color spaces, LUT input space, and existing GradeKit layers before mutation.
3. Make the baked LUT the fidelity-preserving default; label typed Lumetri values as approximate/manual.
4. Per-take/scene analysis and timeline mapping rather than one grade across unrelated clips.
5. A structured final-grade validator that measures newly introduced clipping/headroom across all sampled frames.
6. Longer-term UXP integration. Adobe's current UXP API exposes active projects/sequences, adjustment-layer inspection, component parameters, and undoable project transactions, making it a stronger foundation than screenshot-only control:
   - https://developer.adobe.com/premiere-pro/uxp/ppro_reference/
   - https://developer.adobe.com/premiere-pro/uxp/ppro-reference/classes/project
   - https://developer.adobe.com/premiere-pro/uxp/ppro-reference/classes/componentparam/

## Prioritized recommendations

| Rank | Recommendation | Impact | Effort | Change risk |
| --- | --- | --- | --- | --- |
| 1 | Transactional output safety: source/output collision checks, no-clobber default, explicit `--force`, atomic staged writes, and `--report-only` | Very high | 1 day | Low |
| 2 | Post-WB/final-LUT highlight safety gate with introduced-clipping regression tests | Very high | 1–2 days | Low–medium |
| 3 | Versioned JSON grade recipe/provenance and Premiere validation contract | Very high | 1–2 days | Low–medium |
| 4 | Fail-closed color-space contract plus current Premiere color-management preflight | Very high | 2–4 days | Medium |
| 5 | Premiere checkpoint/idempotency/rollback protocol; then evaluate UXP transactions | High | 1–5 days | Medium |
| 6 | Multi-frame/per-scene aggregate validation and per-take recipes | High | 3–5 days | Medium |
| 7 | Validate ROI/confidence and bound size/count/time/contrast; add ffmpeg timeouts | High | 1–2 days | Low |
| 8 | Make ledger logging explicit/opt-in and disclose the local output | Medium-high | <1 day | Low |
| 9 | CI across Python 3.11–3.13 plus ffmpeg-gated, packaging, and console-script tests | Medium-high | 1–2 days | Low |
| 10 | Refresh README/manual and package/release metadata | Medium | 1 day | Low |

## Selected implementation

Implement recommendation 1 only.

Why it wins:

- Impact: it closes a permanent-data-loss path, including direct source-media replacement.
- Effort: bounded to CLI/output publication and regression tests.
- Risk: no color science, LUT math, Premiere project behavior, or remote state changes.
- Foundation: safe no-write analysis and explicit replacement semantics are prerequisites for reliable agent automation and later JSON/provenance work.

Deferred deliberately: all grading algorithm, color-management, Premiere GUI/UXP, packaging/CI, logging, and multi-frame changes listed above. They require independent acceptance criteria and should not be bundled into the safety patch.
