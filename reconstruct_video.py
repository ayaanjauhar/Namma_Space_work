import argparse
import json
import math
import tempfile
from pathlib import Path

import cv2
import numpy as np
import pycolmap


def reconstruct(
    video_path: Path,
    sample_fps: float,
    max_image_size: int,
    start_seconds: float,
    end_seconds: float | None,
    max_features: int,
):
    with tempfile.TemporaryDirectory(prefix="namma-sfm-") as workdir:
        work = Path(workdir)
        images_dir = work / "images"
        images_dir.mkdir()
        capture = cv2.VideoCapture(str(video_path))
        if not capture.isOpened():
            raise RuntimeError(f"Could not open video: {video_path}")

        fps = capture.get(cv2.CAP_PROP_FPS)
        if not math.isfinite(fps) or fps <= 0:
            capture.release()
            raise RuntimeError("The video does not report a valid frame rate.")

        total_frames = int(capture.get(cv2.CAP_PROP_FRAME_COUNT))
        start_frame = max(0, round(start_seconds * fps))
        end_frame = total_frames if end_seconds is None else min(total_frames, round(end_seconds * fps))
        if start_frame >= end_frame:
            capture.release()
            raise RuntimeError("The selected time range contains no video frames.")

        frame_step = max(1, round(fps / sample_fps))
        sampled_frames = 0
        frame_index = start_frame
        capture.set(cv2.CAP_PROP_POS_FRAMES, start_frame)
        while frame_index < end_frame:
            ok, frame = capture.read()
            if not ok:
                break
            if (frame_index - start_frame) % frame_step == 0:
                height, width = frame.shape[:2]
                scale = min(1.0, max_image_size / max(width, height))
                if scale < 1:
                    frame = cv2.resize(
                        frame,
                        (round(width * scale), round(height * scale)),
                        interpolation=cv2.INTER_AREA,
                    )
                image_path = images_dir / f"frame_{sampled_frames:06d}.jpg"
                if not cv2.imwrite(str(image_path), frame, [cv2.IMWRITE_JPEG_QUALITY, 94]):
                    capture.release()
                    raise RuntimeError(f"Could not write sampled frame: {image_path}")
                sampled_frames += 1
            frame_index += 1
        capture.release()

        if sampled_frames < 3:
            raise RuntimeError("The video is too short to reconstruct; at least 3 frames are required.")

        database_path = work / "database.db"
        sparse_dir = work / "sparse"
        sparse_dir.mkdir()

        extraction = pycolmap.FeatureExtractionOptions()
        extraction.use_gpu = False
        extraction.max_image_size = max_image_size
        extraction.num_threads = 4
        extraction.sift.max_num_features = max_features
        pycolmap.extract_features(
            database_path,
            images_dir,
            extraction_options=extraction,
            device=pycolmap.Device.cpu,
        )

        pairing = pycolmap.SequentialPairingOptions()
        pairing.overlap = max(10, math.ceil(sample_fps * 1.5))
        pairing.quadratic_overlap = False
        pairing.num_threads = 4
        matching = pycolmap.FeatureMatchingOptions()
        matching.use_gpu = False
        matching.num_threads = 4
        pycolmap.match_sequential(
            database_path,
            matching_options=matching,
            pairing_options=pairing,
            device=pycolmap.Device.cpu,
        )

        models = pycolmap.incremental_mapping(database_path, images_dir, sparse_dir)
        if not models:
            raise RuntimeError(
                "COLMAP could not find a connected set of overlapping frames. "
                "Capture the same area more slowly with more visual overlap."
            )

        model = max(models.values(), key=lambda item: len(item.images))
        return model, sampled_frames, end_frame / fps


def align_up_to_y(points: np.ndarray, up: np.ndarray) -> np.ndarray:
    up_norm = np.linalg.norm(up)
    if up_norm < 1e-8:
        return points
    up = up / up_norm
    target = np.array([0.0, 1.0, 0.0])
    cross = np.cross(up, target)
    sine = np.linalg.norm(cross)
    cosine = float(np.clip(np.dot(up, target), -1.0, 1.0))

    if sine < 1e-8:
        rotation = np.eye(3) if cosine > 0 else np.diag([1.0, -1.0, -1.0])
    else:
        skew = np.array(
            [
                [0.0, -cross[2], cross[1]],
                [cross[2], 0.0, -cross[0]],
                [-cross[1], cross[0], 0.0],
            ]
        )
        rotation = np.eye(3) + skew + skew @ skew * ((1.0 - cosine) / (sine * sine))

    return points @ rotation.T


def export_sparse_cloud(
    model,
    output_path: Path,
    sampled_frames: int,
    source_name: str,
    start_seconds: float = 0.0,
    end_seconds: float | None = None,
):
    point_items = list(model.points3D.values())
    if len(point_items) < 10:
        raise RuntimeError("The largest reconstruction contains too few points to preview.")

    points = np.asarray([point.xyz for point in point_items], dtype=np.float64)
    colors = np.asarray([point.color for point in point_items], dtype=np.uint8)
    camera_ups = []
    camera_down = np.array([0.0, -1.0, 0.0])
    for image in model.images.values():
        world_to_camera = image.cam_from_world().rotation.matrix()
        camera_ups.append(world_to_camera.T @ camera_down)
    up = np.mean(camera_ups, axis=0) if camera_ups else np.array([0.0, 1.0, 0.0])

    points = align_up_to_y(points, up)
    points -= points.mean(axis=0)
    extent = np.ptp(points, axis=0)
    largest_extent = float(np.max(extent))
    if largest_extent <= 1e-8:
        raise RuntimeError("The reconstructed points do not span a useful 3D volume.")
    points *= 20.0 / largest_extent

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", encoding="ascii", newline="\n") as ply:
        ply.write("ply\nformat ascii 1.0\n")
        ply.write(f"element vertex {len(points)}\n")
        ply.write("property float x\nproperty float y\nproperty float z\n")
        ply.write("property uchar red\nproperty uchar green\nproperty uchar blue\n")
        ply.write("end_header\n")
        for xyz, rgb in zip(points, colors):
            ply.write(
                f"{xyz[0]:.6f} {xyz[1]:.6f} {xyz[2]:.6f} "
                f"{int(rgb[0])} {int(rgb[1])} {int(rgb[2])}\n"
            )

    summary = {
        "source": source_name,
        "sampled_frames": sampled_frames,
        "registered_frames": len(model.images),
        "sparse_points": len(points),
        "registration_ratio": round(len(model.images) / sampled_frames, 3),
        "start_seconds": round(start_seconds, 2),
        "end_seconds": round(end_seconds, 2) if end_seconds is not None else None,
        "representation": "sparse colored point cloud",
        "navigation_ready": False,
    }
    summary_path = output_path.with_name("reconstruction-summary.json")
    summary_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    return summary


def main():
    parser = argparse.ArgumentParser(
        description="Build a CPU-only sparse 3D point cloud from a continuous indoor video."
    )
    parser.add_argument("video", type=Path, help="Path to the source MP4 or other OpenCV-readable video")
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("assets/reconstruction-partial.ply"),
        help="Output PLY path (default: assets/reconstruction-partial.ply)",
    )
    parser.add_argument("--sample-fps", type=float, default=4.0)
    parser.add_argument("--max-image-size", type=int, default=1280)
    parser.add_argument("--start-seconds", type=float, default=0.0)
    parser.add_argument("--end-seconds", type=float)
    parser.add_argument("--max-features", type=int, default=12000)
    args = parser.parse_args()

    if (
        args.sample_fps <= 0
        or args.max_image_size < 320
        or args.start_seconds < 0
        or args.max_features < 1000
    ):
        parser.error(
            "--sample-fps must be positive, --max-image-size at least 320, "
            "--start-seconds non-negative, and --max-features at least 1000."
        )
    if args.end_seconds is not None and args.end_seconds <= args.start_seconds:
        parser.error("--end-seconds must be greater than --start-seconds.")
    if not args.video.is_file():
        parser.error(f"Video file does not exist: {args.video}")

    model, sampled_frames, actual_end_seconds = reconstruct(
        args.video,
        args.sample_fps,
        args.max_image_size,
        args.start_seconds,
        args.end_seconds,
        args.max_features,
    )
    summary = export_sparse_cloud(
        model,
        args.output,
        sampled_frames,
        args.video.name,
        args.start_seconds,
        actual_end_seconds,
    )
    print(json.dumps(summary, indent=2))
    print(f"Point cloud: {args.output.resolve()}")
    print(f"Preview page: {Path('reconstruction-preview.html').resolve()}")


if __name__ == "__main__":
    main()
