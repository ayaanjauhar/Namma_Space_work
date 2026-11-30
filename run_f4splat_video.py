import argparse
import json
import sys
from pathlib import Path

import cv2
import numpy as np


def parse_args():
    parser = argparse.ArgumentParser(
        description="Predict and export a Gaussian scene from sampled video frames using F4Splat."
    )
    parser.add_argument("video", type=Path, help="Path to the source video")
    parser.add_argument(
        "--f4splat-repo",
        type=Path,
        required=True,
        help="Path to a local clone of https://github.com/mlvlab/F4Splat",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("assets/reconstruction-f4splat.ply"),
        help="Output Gaussian PLY path",
    )
    parser.add_argument("--start-seconds", type=float, default=27.0)
    parser.add_argument("--end-seconds", type=float, default=55.0)
    parser.add_argument("--views", type=int, default=8, help="Number of sampled images (2-16)")
    parser.add_argument(
        "--budget-ratio",
        type=float,
        default=0.2,
        help="Gaussian density budget ratio (0-1]; larger values use more GPU memory",
    )
    parser.add_argument(
        "--model-subfolder",
        choices=("re10k-2view", "acid-2view"),
        default="re10k-2view",
        help="F4Splat pretrained model variant",
    )
    args = parser.parse_args()

    if not args.video.is_file():
        parser.error(f"Video file does not exist: {args.video}")
    if not (2 <= args.views <= 16):
        parser.error("--views must be between 2 and 16.")
    if args.start_seconds < 0:
        parser.error("--start-seconds must be non-negative.")
    if args.end_seconds <= args.start_seconds:
        parser.error("--end-seconds must be greater than --start-seconds.")
    if not (0 < args.budget_ratio <= 1):
        parser.error("--budget-ratio must be greater than 0 and at most 1.")
    if not (args.f4splat_repo / "src" / "model" / "f4splat_hub.py").is_file():
        parser.error("--f4splat-repo must point to a local F4Splat clone.")
    return args


def sample_video(video_path: Path, start_seconds: float, end_seconds: float, view_count: int, torch):
    from PIL import Image, ImageOps

    capture = cv2.VideoCapture(str(video_path))
    if not capture.isOpened():
        raise RuntimeError(f"Could not open video: {video_path}")

    try:
        fps = capture.get(cv2.CAP_PROP_FPS)
        total_frames = int(capture.get(cv2.CAP_PROP_FRAME_COUNT))
        if not np.isfinite(fps) or fps <= 0 or total_frames <= 0:
            raise RuntimeError("The video does not report a valid frame rate and frame count.")

        start_frame = max(0, round(start_seconds * fps))
        end_frame = min(total_frames, round(end_seconds * fps))
        if start_frame >= end_frame:
            raise RuntimeError("The selected time range contains no video frames.")

        frame_indices = np.rint(
            np.linspace(start_frame, end_frame - 1, num=view_count)
        ).astype(np.int64)
        if len(np.unique(frame_indices)) != view_count:
            raise RuntimeError("The selected time range is too short for the requested view count.")

        images = []
        for frame_index in frame_indices:
            capture.set(cv2.CAP_PROP_POS_FRAMES, int(frame_index))
            ok, frame = capture.read()
            if not ok:
                raise RuntimeError(f"Could not read sampled video frame {frame_index}.")

            image = Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
            width, height = image.size
            scale = max(256 / width, 256 / height)
            resized = image.resize(
                (round(width * scale), round(height * scale)),
                Image.Resampling.LANCZOS,
            )
            left = (resized.width - 256) // 2
            top = (resized.height - 256) // 2
            cropped = ImageOps.exif_transpose(resized.crop((left, top, left + 256, top + 256)))
            array = np.asarray(cropped, dtype=np.float32) / 255.0
            images.append(torch.from_numpy(array).permute(2, 0, 1))

        frame_times = [round(index / fps, 3) for index in frame_indices]
        return torch.stack(images, dim=0), frame_times
    finally:
        capture.release()


def main():
    args = parse_args()
    sys.path.insert(0, str(args.f4splat_repo.resolve()))

    try:
        import torch
        from huggingface_hub import snapshot_download
        from src.model.f4splat_hub import F4SplatHubModel
    except ImportError as exc:
        raise SystemExit(
            "F4Splat dependencies are missing. Use its Python 3.11/CUDA setup "
            "and install requirements.txt from the F4Splat repository."
        ) from exc

    if not torch.cuda.is_available():
        raise SystemExit("F4Splat inference requires a working NVIDIA CUDA GPU.")

    print(f"Using CUDA device: {torch.cuda.get_device_name(0)}")
    images, frame_times = sample_video(
        args.video,
        args.start_seconds,
        args.end_seconds,
        args.views,
        torch,
    )
    print(f"Sampled {len(frame_times)} frames at seconds: {frame_times}")

    snapshot_path = Path(
        snapshot_download(
            repo_id="Knowing/F4Splat",
            repo_type="model",
            allow_patterns=[f"{args.model_subfolder}/**"],
        )
    )
    model_path = snapshot_path / args.model_subfolder
    model = F4SplatHubModel.from_pretrained(str(model_path), token=None)
    model.eval().cuda()

    scene = model.infer_gaussians(images, budget_ratio=args.budget_ratio)
    gaussian_count = int(scene.gaussians[0].means.shape[0])
    args.output.parent.mkdir(parents=True, exist_ok=True)
    model.export_scene_ply(
        scene,
        args.output,
        shift_and_scale=True,
        save_sh_dc_only=True,
    )

    summary = {
        "source": args.video.name,
        "method": "F4Splat feed-forward prediction",
        "model": args.model_subfolder,
        "sampled_views": len(frame_times),
        "sampled_times_seconds": frame_times,
        "budget_ratio": args.budget_ratio,
        "gaussian_count": gaussian_count,
        "representation": "predicted 3D Gaussian splats",
        "navigation_ready": False,
    }
    summary_path = args.output.with_name("reconstruction-f4splat-summary.json")
    summary_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(json.dumps(summary, indent=2))
    print(f"Gaussian PLY: {args.output.resolve()}")
    print(f"Summary: {summary_path.resolve()}")


if __name__ == "__main__":
    main()
