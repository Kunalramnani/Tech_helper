import shutil
import subprocess
import uuid

import pytest

from app import video

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")


@pytest.fixture
def clip(tmp_path, monkeypatch):
    up, out = tmp_path / "up", tmp_path / "out"
    up.mkdir(); out.mkdir()
    monkeypatch.setattr(video, "UPLOADS", up)
    monkeypatch.setattr(video, "OUTPUTS", out)
    fid = uuid.uuid4().hex
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=duration=6:size=160x120:rate=25",
                    "-f", "lavfi", "-i", "aevalsrc=sin(440*2*PI*t)*(lt(t\\,2)+gt(t\\,4)):s=44100:d=6",
                    "-shortest", "-pix_fmt", "yuv420p", str(up / f"{fid}_sample.mp4")], check=True)
    return fid


def test_detect_silence_finds_middle_gap(clip):
    r = video.detect_silence(clip)
    assert r["silent_count"] == 1 and 1.8 < r["silent_ranges"][0][0] < 2.2


def test_remove_silence_shortens_video(clip):
    r = video.remove_silence(clip)
    assert r["new_seconds"] < r["original_seconds"] - 1.5 and r["segments_kept"] == 2


def test_edl_has_two_cuts(clip):
    r = video.export_edl(clip)
    text = (video.OUTPUTS / r["output_name"]).read_text()
    assert r["cuts"] == 2 and "FROM CLIP NAME: sample.mp4" in text
