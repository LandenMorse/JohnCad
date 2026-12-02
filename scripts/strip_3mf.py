#!/usr/bin/env python3
"""Remove the 3D models from OrcaSlicer / Bambu Studio project .3mf files,
keeping their printer, process and filament settings.

The site does this itself to every template uploaded on /printers/
(`jobs.threemf.strip_models`); this runs the same code on files on your own
computer. The original files are never changed.

    python scripts/strip_3mf.py Perfect_Circle.3mf
        -> Perfect_Circle_template.3mf next to it
    python scripts/strip_3mf.py *.3mf --out-dir templates/
    python scripts/strip_3mf.py P1S.3mf -o P1S_PLA.3mf

With --stl it instead writes the project JohnCad gives OrcaSlicer for a job
(`jobs.threemf.build_job_project`: the settings with that .stl on the
plate), for trying the slicer by hand (README, "Smoke-test slicing"):

    python scripts/strip_3mf.py P1S.3mf --stl part.stl -o job.3mf

Run it with the project's virtualenv (it needs Django installed, not a
database or .env).
"""
import argparse
import glob
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from django.conf import settings  # noqa: E402

settings.configure(USE_I18N=False)

from django.core.exceptions import ValidationError  # noqa: E402
from django.core.files import File  # noqa: E402

from jobs.threemf import BadModel, build_job_project, read_presets, strip_models  # noqa: E402


def expand(patterns):
    """The files named, expanding wildcards here since Windows shells don't."""
    paths = []
    for pattern in patterns:
        matches = glob.glob(pattern) if glob.has_magic(pattern) else [pattern]
        if not matches:
            print('%s: no files match' % pattern, file=sys.stderr)
        paths.extend(Path(m) for m in sorted(matches))
    return paths


def strip(src, dst, stl=None):
    """Write the settings-only copy of `src` to `dst`, or with `stl` the job
    project with that .stl in it; return its Presets."""
    tmp = dst.with_name(dst.name + '.part')
    try:
        with src.open('rb') as f:
            upload = File(f)
            presets = read_presets(upload)
            if stl:
                build_job_project(upload, stl.read_bytes(), stl.name, tmp)
            else:
                tmp.write_bytes(strip_models(upload))
        tmp.replace(dst)
    finally:
        tmp.unlink(missing_ok=True)
    return presets


def main(argv=None):
    parser = argparse.ArgumentParser(
        description='Remove the 3D models from .3mf projects, keeping the slicer settings.')
    parser.add_argument('files', nargs='+', help='.3mf project files (wildcards allowed)')
    parser.add_argument('-o', '--output', type=Path, help='output file (only with one input)')
    parser.add_argument('--out-dir', type=Path,
                        help='folder for the outputs (default: next to each input)')
    parser.add_argument('--suffix', default='_template',
                        help='added to the file name (default: %(default)s)')
    parser.add_argument('-f', '--force', action='store_true',
                        help='overwrite outputs that already exist')
    parser.add_argument('--stl', type=Path,
                        help='put this .stl on the plate (the project JohnCad slices for a job)')
    args = parser.parse_args(argv)

    files = expand(args.files)
    if args.output and len(files) != 1:
        parser.error('-o/--output needs exactly one input file')
    if args.out_dir:
        args.out_dir.mkdir(parents=True, exist_ok=True)

    failed = not files
    for src in files:
        dst = args.output or (args.out_dir or src.parent) / (src.stem + args.suffix + '.3mf')
        if dst.resolve() == src.resolve():
            print('%s: output would replace the input; skipped' % src, file=sys.stderr)
            failed = True
            continue
        if dst.exists() and not args.force:
            print('%s: %s already exists (use --force to overwrite); skipped'
                  % (src, dst), file=sys.stderr)
            failed = True
            continue
        try:
            presets = strip(src, dst, args.stl)
        except BadModel as exc:
            print('%s: %s' % (args.stl, exc), file=sys.stderr)
            failed = True
            continue
        except ValidationError as exc:
            print('%s: %s' % (src, ' '.join(exc.messages)), file=sys.stderr)
            failed = True
            continue
        except OSError as exc:
            print('%s: %s' % (src, exc), file=sys.stderr)
            failed = True
            continue
        print('%s -> %s (%d KB)' % (src, dst, dst.stat().st_size // 1024))
        print('    printer:  %s\n    process:  %s\n    filament: %s\n    saved with: %s' % (
            presets.machine, presets.process, ', '.join(presets.filaments), presets.saved_with))
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
