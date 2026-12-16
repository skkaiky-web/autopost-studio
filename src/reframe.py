"""Local face-aware horizontal framing for vertical clips."""
from pathlib import Path
import sys
import tempfile


def _curve(points):
    """Piecewise linear center, with a balanced expression for FFmpeg."""
    if len(points) == 1:
        return f'{points[0][1]:.5f}'
    if len(points) == 2:
        (a, x), (b, y) = points
        return f'({x:.5f}+({y-x:.5f})*clip((t-{a:.4f})/{b-a:.4f},0,1))'
    mid = len(points) // 2
    return f'if(lt(t,{points[mid][0]:.4f}),{_curve(points[:mid+1])},{_curve(points[mid:])})'


def face_center(source, clip, stop):
    import av
    import cv2
    from clips import check, run_ffmpeg

    model = Path(getattr(sys, '_MEIPASS', Path(__file__).resolve().parents[1])) / 'third_party/yunet/face_detection_yunet_2023mar.onnx'
    length = clip['end'] - clip['start']
    interval = max(.5, length / 48)
    points = []
    center = None
    with tempfile.TemporaryDirectory(prefix='autopost_faces_') as tmp:
        proxy = Path(tmp) / 'frames.mkv'
        run_ffmpeg(['-ss', str(clip['start']), '-i', str(source), '-t', str(length),
                    '-map', '0:v:0', '-an', '-vf', f'fps=1/{interval:.5f},scale=480:480:force_original_aspect_ratio=decrease:force_divisible_by=2',
                    '-c:v', 'ffv1', str(proxy)], stop)
        with av.open(str(proxy)) as media:
            stream = media.streams.video[0]
            detector = cv2.FaceDetectorYN.create(str(model), '', (stream.width, stream.height), .75)
            for frame in media.decode(stream):
                check(stop)
                _, faces = detector.detect(frame.to_ndarray(format='bgr24'))
                if faces is not None and len(faces):
                    def priority(face):
                        x = (face[0] + face[2] / 2) / frame.width
                        distance = abs(x - center) if center is not None else 0
                        return face[2] * face[3] / (1 + 4 * distance)
                    face = max(faces, key=priority)
                    x = float((face[0] + face[2] / 2) / frame.width)
                    center = x if center is None or abs(x - center) > .30 else center + .6 * (x - center)
                if center is not None:
                    points.append((float(frame.time), center))
    return _curve(points) if points else None
