import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app.video import (build_command, is_lossless, output_pix_fmt)  # noqa: E402

for codec in ("ffv1", "libx264_lossless"):
    cmd = build_command("out.mkv", 30, 1936, 442, False, 8,
                        {"encoder": "ffv1"}, "gray8", raw_codec=codec)
    print(f"--- {codec} ---")
    print("  " + " ".join(cmd[1:]))
    print(f"  encoder_used would be reported as: "
          f"{'libx264_lossless' if codec == 'libx264_lossless' else 'ffv1'}")
    print(f"  is_lossless   = {is_lossless(codec, 'vbr', False, 8)}")
    print(f"  output_pix_fmt= {output_pix_fmt(codec, 'gray', 8)}")
