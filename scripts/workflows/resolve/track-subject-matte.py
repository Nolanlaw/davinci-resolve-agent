"""Track a user-seeded subject in a local clip and write an RGBA matte sequence for Fusion."""
import argparse
import json
import shutil
import subprocess
import tempfile
from pathlib import Path


def coordinates(values, limit, size):
    x1, y1, x2, y2 = values
    width, height = size
    if not (0 <= x1 < x2 <= limit and 0 <= y1 < y2 <= limit):
        raise ValueError("Box coordinates must be increasing in the range 0 to 1000")
    return [x1 * width / limit, y1 * height / limit, x2 * width / limit, y2 * height / limit]


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("input", type=Path)
    p.add_argument("output", type=Path, help="New folder receiving matte-NNNNNN.png")
    p.add_argument("--model", type=Path, required=True, help="Official sam2.1_hiera_tiny.pt checkpoint")
    p.add_argument("--box", type=float, nargs=4, required=True, metavar=("X1", "Y1", "X2", "Y2"),
                   help="Seed rectangle on the first frame, normalized to 0–1000")
    p.add_argument("--fps", type=float, required=True)
    p.add_argument("--from-seconds", type=float, default=0.0)
    p.add_argument("--frames", type=int, required=True, help="Track one shot at a time")
    p.add_argument("--ffmpeg", default=shutil.which("ffmpeg"))
    p.add_argument("--device", choices=("cuda", "cpu"), default="cuda")
    a = p.parse_args()
    if not (a.input.is_file() and a.model.is_file() and a.ffmpeg and 1 <= a.frames and 1 <= a.fps <= 240
            and 0 <= a.from_seconds):
        p.error("Supply real local files, FFmpeg, and a valid shot range")
    coordinates(a.box, 1000, (1, 1))
    if a.output.exists():
        p.error("Choose a new output folder")

    import numpy as np
    from PIL import Image
    import torch
    from sam2.build_sam import build_sam2_video_predictor

    if a.device == "cuda" and not torch.cuda.is_available():
        raise ValueError("PyTorch CUDA is unavailable; choose --device cpu or install a matching CUDA build")
    predictor = build_sam2_video_predictor("configs/sam2.1/sam2.1_hiera_t.yaml", str(a.model),
                                           device=a.device, apply_postprocessing=False)
    a.output.parent.mkdir(parents=True, exist_ok=True)
    rows = []
    with tempfile.TemporaryDirectory(prefix="matte-", dir=a.output.parent) as temp:
        temp = Path(temp)
        inputs, masks = temp / "frames", temp / "masks"
        inputs.mkdir()
        masks.mkdir()
        subprocess.run([a.ffmpeg, "-nostdin", "-v", "error", "-xerror", "-ss", str(a.from_seconds),
                        "-i", str(a.input), "-map", "0:v:0", "-vf", f"fps={a.fps}", "-threads", "1",
                        "-frames:v", str(a.frames), "-q:v", "2", str(inputs / "%06d.jpg")], check=True)
        first = inputs / "000001.jpg"
        if len(list(inputs.glob("*.jpg"))) != a.frames:
            raise ValueError("The requested range runs past the available source frames")
        with Image.open(first) as image:
            box = coordinates(a.box, 1000, image.size)
        amp_dtype = torch.bfloat16 if a.device == "cuda" and torch.cuda.is_bf16_supported() else torch.float32
        with torch.inference_mode(), torch.autocast(a.device, dtype=amp_dtype, enabled=amp_dtype == torch.bfloat16):
            state = predictor.init_state(str(inputs), offload_video_to_cpu=True)
            predictor.add_new_points_or_box(state, frame_idx=0, obj_id=1, box=np.array(box, np.float32))
            for number, ids, logits in predictor.propagate_in_video(state):
                if ids != [1] or number != len(rows):
                    raise RuntimeError("Unexpected masked subject or frame order")
                alpha = (logits[0, 0].float().sigmoid().cpu().numpy() * 255).round().astype(np.uint8)
                rgba = Image.new("RGBA", (alpha.shape[1], alpha.shape[0]), (255, 255, 255, 0))
                rgba.putalpha(Image.fromarray(alpha))
                rgba.save(masks / f"matte-{number:06d}.png")
                rows.append({"frame": number, "coverage": round(float((alpha > 127).mean()), 6)})
            if len(rows) != a.frames or not any(0.002 < f["coverage"] < 0.95 for f in rows):
                raise RuntimeError("The tracker did not return a usable matte through the shot")
        report = {"input": str(a.input.resolve()), "fps": a.fps, "start": a.from_seconds,
                  "pixel_box": box, "device": a.device, "model": a.model.name, "frames": rows}
        (masks / "matte.json").write_text(json.dumps(report, indent=2), encoding="utf8")
        masks.rename(a.output)
    print(json.dumps({"frames": len(rows), "directory": str(a.output.resolve())}))


if __name__ == "__main__":
    main()
