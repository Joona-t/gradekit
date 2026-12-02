"""cli.py — argument parsing and orchestration for `gradekit analyze`.

Flow:
  load frame -> linearize -> white balance -> exposure -> skin -> bake .cube -> validate
  -> optional before/after preview -> print report.

Everything is local; the only subprocess is ffmpeg/ffprobe inside frameio.
"""
from __future__ import annotations

import argparse
import os
import sys

import numpy as np

from . import __version__
from . import colorscience as cs
from . import exposure as exposure_mod
from . import frameio
from . import lut as lut_mod
from . import report as report_mod
from . import safeoutput as output_mod
from . import skin as skin_mod
from . import whitebalance as wb_mod


def _log_decision(tool, subject, action, params):
    """Best-effort append to the shared grade/cut decision ledger. Never raises."""
    try:
        import importlib.util
        p = os.path.expanduser("~/.claude/data/grade-decisions/log_decision.py")
        spec = importlib.util.spec_from_file_location("log_decision", p)
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        m.log(tool=tool, subject=subject, action=action, params=params)
    except Exception:
        pass


def parse_region(s: str):
    """Parse a 'x,y,w,h' string into an (int, int, int, int) tuple."""
    parts = s.split(",")
    if len(parts) != 4:
        raise argparse.ArgumentTypeError("expected four comma-separated numbers: x,y,w,h")
    try:
        x, y, w, h = (int(round(float(p))) for p in parts)
    except ValueError:
        raise argparse.ArgumentTypeError("region values must be numbers: x,y,w,h")
    if w <= 0 or h <= 0:
        raise argparse.ArgumentTypeError("width and height must be positive")
    return (x, y, w, h)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="gradekit",
        description="Local color-analysis tool: diagnose a frame and bake the fix into a .cube LUT.",
    )
    p.add_argument("--version", action="version", version=f"gradekit {__version__}")
    sub = p.add_subparsers(dest="command")

    a = sub.add_parser("analyze", help="analyze a video/image and write a corrective .cube LUT")
    a.add_argument("input", help="path to a video or image")
    a.add_argument("--t", type=float, default=None,
                   help="grab the frame at this timestamp in seconds (video only; default ~10%% in)")
    a.add_argument("--brightest", type=int, nargs="?", const=9, default=None, metavar="N",
                   help="sample N frames (default 9) and grade the BRIGHTEST — so highlight "
                        "recovery protects the worst case on bright/light-wardrobe subjects "
                        "(video only; ignored if --t is given)")
    a.add_argument("--neutral", type=parse_region, default=None,
                   help="region 'x,y,w,h' that should read neutral white/gray (drives precise WB)")
    a.add_argument("--skin", type=parse_region, default=None,
                   help="optional skin sample region 'x,y,w,h'")
    a.add_argument("--lut", default=None,
                   help="output .cube path (default: ./<input-stem>.cube)")
    a.add_argument("--size", type=int, default=33, help="LUT cube size (default 33, min 2)")
    a.add_argument("--preview", default=None, help="write a before/after PNG to this path")
    a.add_argument("--contrast", type=float, default=0.10,
                   help="gentle contrast S-curve strength baked into the LUT (default 0.10; 0 = none)")
    a.add_argument("--force", action="store_true",
                   help="atomically replace existing outputs and retain their hidden recovery "
                        "backups (input collisions are never allowed)")
    a.add_argument("--report-only", action="store_true",
                   help="analyze and print the report without writing a LUT, preview, or decision log")
    return p


def _run_analysis(args, transaction: output_mod.OutputTransaction | None) -> int:
    """Analyze one source and optionally stage/publish the requested derived artifacts."""
    lut_path = transaction.targets[0].path if transaction is not None else None
    preview_path = (
        transaction.targets[1].path
        if transaction is not None and len(transaction.targets) > 1
        else None
    )

    # 1) Load a single frame as encoded RGB in [0,1]. A writing transaction uses the resolved
    # source captured at preflight so retargeting the user's input symlink cannot change the media.
    load_path = transaction.source_path if transaction is not None else args.input
    arr_encoded, info = frameio.load_frame(load_path, t=args.t, brightest=args.brightest)
    if transaction is not None:
        transaction.assert_source_unchanged()
    img_linear = cs.srgb_to_linear(arr_encoded)

    # 2) White balance — neutral patch if given, else gray-world.
    patch_linear = None
    if args.neutral is not None:
        patch_linear = cs.srgb_to_linear(frameio.crop_region(arr_encoded, args.neutral))
    wb = wb_mod.estimate_white_balance(img_linear, patch_linear=patch_linear)

    # 3) Exposure/tone — measured on the ORIGINAL frame (that's what's "wrong" with it).
    ex = exposure_mod.analyze_exposure(img_linear)

    # 4) Skin — judged on the WB-corrected frame (the graded skin, not the raw cast).
    corrected_linear = wb_mod.apply_gains_linear(img_linear, wb.gains)
    corrected_encoded = np.clip(cs.linear_to_srgb(np.clip(corrected_linear, 0.0, None)), 0.0, 1.0)
    skin_result = None
    skin_skipped = False
    if args.skin is not None:
        skin_result = skin_mod.analyze_skin(corrected_encoded, region=args.skin)
    else:
        skin_result = skin_mod.analyze_skin(corrected_encoded, region=None)
        if skin_result is None:
            skin_skipped = True

    # 5) Bake derived outputs into sibling temporary files. Nothing user-visible changes until
    # every requested artifact has been generated and the staged LUT has validated.
    ok = None
    rows_seen = 0
    problems = []
    if transaction is not None:
        lut_bgr = lut_mod.build_lut(args.size, wb.gains, ex.exposure_stops, args.contrast)
        staged_lut = transaction.stage(transaction.targets[0])
        with transaction.open_staged(staged_lut, "w") as handle:
            lut_mod.write_cube_file(handle, lut_bgr, args.size, title="gradekit look")
        with transaction.open_staged(staged_lut, "r") as handle:
            ok, _size_seen, rows_seen, problems = lut_mod.validate_cube_file(handle)
        if not ok:
            # A malformed staged LUT is reported with exit 1 and never reaches its target.
            preview_path = None
        else:
            # 6) Optional before/after preview, rendered from the ACTUAL staged LUT data.
            if preview_path is not None:
                staged_preview = transaction.stage(transaction.targets[1])
                after = lut_mod.apply_lut_trilinear(arr_encoded, lut_bgr, args.size)
                with transaction.open_staged(staged_preview, "wb") as handle:
                    frameio.save_side_by_side_file(
                        handle, arr_encoded, after, image_format="PNG"
                    )
            for warning in transaction.publish():
                print(f"gradekit: warning: {warning}", file=sys.stderr)

    # 7) Report.
    ctx = {
        "input": args.input, "info": info, "wb": wb, "exposure": ex,
        "skin": skin_result, "skin_skipped": skin_skipped,
        "lut_path": lut_path, "lut_size": args.size, "lut_rows": rows_seen,
        "lut_ok": ok, "lut_problems": problems,
        "preview_path": preview_path, "contrast": args.contrast,
        "report_only": transaction is None,
    }
    report_mod.print_report(ctx)
    if transaction is not None:
        _log_decision("gradekit", os.path.basename(args.input), "analyze",
                      {"temperature": round(getattr(wb, "lumetri_temp", 0) or 0, 1),
                       "tint": round(getattr(wb, "lumetri_tint", 0) or 0, 1),
                       "wb_confidence": getattr(wb, "confidence", None),
                       "exposure_stops": round(ex.exposure_stops, 2),
                       "contrast": args.contrast, "lut": lut_path,
                       "brightest": bool(getattr(args, "brightest", False)), "lut_ok": ok})
    return 0 if transaction is None or ok else 1


def cmd_analyze(args) -> int:
    if args.size < 2:
        print("error: --size must be >= 2", file=sys.stderr)
        return 2

    if args.report_only and (args.lut is not None or args.preview is not None or args.force):
        raise ValueError("--report-only cannot be combined with --lut, --preview, or --force")

    if args.report_only:
        return _run_analysis(args, transaction=None)

    # Resolve and validate every destination before reading the input. Normal operation is
    # no-clobber; --force permits replacing derived artifacts but never the source itself.
    requested_lut = args.lut or f"{os.path.splitext(os.path.basename(args.input))[0]}.cube"
    output_specs = [output_mod.OutputSpec("LUT", requested_lut)]
    if args.preview is not None:
        output_specs.append(output_mod.OutputSpec("preview", args.preview))
    transaction = output_mod.OutputTransaction(args.input, output_specs, force=args.force)
    try:
        return _run_analysis(args, transaction)
    finally:
        for warning in transaction.close():
            print(f"gradekit: warning: {warning}", file=sys.stderr)


def main(argv=None) -> int:
    if argv is None:
        argv = sys.argv[1:]
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command != "analyze":
        parser.print_help()
        return 1
    try:
        return cmd_analyze(args)
    except (OSError, ValueError, RuntimeError) as e:
        # Friendly one-line errors instead of a traceback for the common failure modes.
        print(f"gradekit: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
