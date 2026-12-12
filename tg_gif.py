#!/usr/bin/env python3
"""Turn images, GIFs and videos into multi-frame GIFs that Telegram saves to "My GIFs".

A single-frame GIF or a picture is sent by Telegram as a photo and never shows up
in saved GIFs. So a static input gets expanded into many frames; one corner pixel
flickers between two near-identical colors so encoders can't merge the frames back
into one (invisible to the eye).

Usage:
    python tg_gif.py picture.png anim.gif clip.webm ...
    python tg_gif.py -d 4 -s 480 cat.jpg -o out/
"""
import argparse
import sys
from pathlib import Path

from goydik.adapters.conversion import convert


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("inputs", nargs="+", type=Path)
    p.add_argument("-o", "--out", type=Path, help="output folder (default: next to input)")
    p.add_argument("-d", "--duration", type=float, default=2, help="seconds for static images (default 2)")
    p.add_argument("-s", "--size", type=int, default=480, help="max width/height (default 480)")
    p.add_argument("--fps", type=int, default=10)
    args = p.parse_args()

    failed = 0
    for src in args.inputs:
        out_dir = args.out or src.parent
        out_dir.mkdir(parents=True, exist_ok=True)
        try:
            convert(src, out_dir, args.duration, args.size, args.fps)
        except Exception as e:
            failed += 1
            print(f"{src}: failed: {e}", file=sys.stderr)
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
