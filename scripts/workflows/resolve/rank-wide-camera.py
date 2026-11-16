"""Suggest a wide camera from repeated local face measurements on synced interview shots."""
import argparse
import json
from pathlib import Path
from statistics import median

import cv2


def measure(camera, detector, samples):
    video = cv2.VideoCapture(str(camera))
    try:
        count = int(video.get(cv2.CAP_PROP_FRAME_COUNT))
        if count < samples:
            raise ValueError(f"Not enough frames to rank {camera}")
        observations = []
        for i in range(samples):
            video.set(cv2.CAP_PROP_POS_FRAMES, int((i + 0.5) / samples * count))
            ok, image = video.read()
            if not ok:
                continue
            height, width = image.shape[:2]
            scale = min(1.0, 720 / max(height, width))
            image = cv2.resize(image, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
            height, width = image.shape[:2]
            detector.setInputSize((width, height))
            _, faces = detector.detect(image)
            if faces is not None and len(faces):
                areas = [float(w * h) / (width * height) for _, _, w, h, *_ in faces]
                observations.append((len(areas), max(areas)))
    finally:
        video.release()
    if len(observations) < max(3, samples // 2):
        raise ValueError(f"Too few observable faces to rank {camera}")
    return {"file": str(camera), "valid_samples": len(observations),
            "median_faces": median(n for n, _ in observations),
            "median_largest_face_fraction": median(a for _, a in observations)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cameras", type=Path, nargs="+", help="Synced camera files in Resolve angle order")
    parser.add_argument("--model", type=Path, required=True, help="Local OpenCV YuNet ONNX file")
    parser.add_argument("--samples", type=int, default=12)
    args = parser.parse_args()
    files = [p.resolve(strict=True) for p in args.cameras]
    if len(files) < 2 or len(set(files)) != len(files) or not 6 <= args.samples <= 100:
        parser.error("Supply distinct camera files and 6 to 100 samples")
    detector = cv2.FaceDetectorYN.create(str(args.model.resolve(strict=True)), "", (640, 480), 0.83, 0.3, 5000)
    rows = [dict(measure(file, detector, args.samples), angle=index) for index, file in enumerate(files, 1)]
    ranked = sorted(rows, key=lambda row: (-row["median_faces"], row["median_largest_face_fraction"]))
    best, second = ranked[:2]
    if best["median_largest_face_fraction"] > second["median_largest_face_fraction"] * 0.8:
        print(json.dumps({"suggested_index": None, "observations": rows, "reason": "No clear size separation"}, indent=2))
        raise SystemExit(2)
    print(json.dumps({"suggested_index": best["angle"], "observations": rows}, indent=2))


if __name__ == "__main__":
    main()
