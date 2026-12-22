#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""基于已采集的 v2.0.0 静态截图合成轻量化演示 GIF（零额外重依赖，复用 Pillow）。"""
from __future__ import annotations

import argparse
from pathlib import Path

from PIL import Image

REPO = Path(__file__).resolve().parent.parent
SHOT_DIR = REPO / "docs" / "screenshots"
DEFAULT_FRAMES = (
    "01-welcome.png",
    "02-dashboard-light.png",
    "03-scheduling.png",
    "04-thermal.png",
    "05-dashboard-dark.png",
)


def build_demo_gif(
    shot_dir: Path = SHOT_DIR,
    out_path: Path | None = None,
    *,
    width: int = 1024,
    duration_ms: int = 2400,
) -> Path:
    frames = []
    for name in DEFAULT_FRAMES:
        p = shot_dir / name
        if not p.exists():
            raise FileNotFoundError(f"缺少截图帧：{p}")
        with Image.open(p) as im:
            rgb = im.convert("RGB")
            h = max(1, int(round(rgb.height * (width / rgb.width))))
            resized = rgb.resize((width, h), Image.Resampling.LANCZOS)
            frames.append(resized.quantize(colors=128, method=Image.Quantize.MEDIANCUT))
    dest = out_path or (shot_dir / "tideshift-demo.gif")
    frames[0].save(
        dest,
        save_all=True,
        append_images=frames[1:],
        duration=duration_ms,
        loop=0,
        optimize=True,
    )
    return dest


def main() -> int:
    ap = argparse.ArgumentParser(description="将 docs/screenshots/ 静态帧拼装为 tideshift-demo.gif")
    ap.add_argument("--width", type=int, default=1024)
    ap.add_argument("--duration-ms", type=int, default=2400)
    args = ap.parse_args()
    dest = build_demo_gif(width=args.width, duration_ms=args.duration_ms)
    print(f"✓ 已生成 {dest}（{dest.stat().st_size / 1024:.1f} KB）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
