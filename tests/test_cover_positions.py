"""封面截取点与片头卡识别的回归测试（python3 -m pytest 或直接 import 调用 test_*）。"""
import os
import shutil
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from engine import cd2_extractor as cx


def test_positions_skip_intro_and_depend_on_duration_only():
    assert cx.cover_positions(601) == [60, 180, 300]
    assert cx.cover_positions(1800) == [180, 540, 900]
    assert cx.cover_positions(5 * 3600) == [600, 1800, 3600]  # 超长录播有上限
    assert cx.cover_positions(1800.0) == cx.cover_positions(1800.6)  # 不同清晰度的零头差不影响


def test_positions_short_videos_keep_midpoint_first():
    assert cx.cover_positions(300) == [150, 75, 225]
    assert cx.cover_positions(8) == [3]
    assert cx.cover_positions(4) == [2]
    assert cx.cover_positions(0) == [0]


def test_positions_webm_and_explicit_seek():
    assert cx.cover_positions(1200, ".webm")[0] == 3
    assert cx.cover_positions(1200, ".mp4", seek_sec=42) == [42]


def _make_video(path, card_seconds, total, fps=5):
    """前 card_seconds 秒是黑底小色块（仿厂牌片头），之后是测试图"""
    subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-y', '-f', 'lavfi', '-i', f'color=black:s=640x360:r={fps}:d={card_seconds}',
                    '-f', 'lavfi', '-i', f'testsrc2=s=640x360:r={fps}:d={total - card_seconds}', '-filter_complex',
                    '[0:v]drawbox=x=270:y=160:w=100:h=40:color=orange:t=fill[a];[a][1:v]concat=n=2:v=1:a=0,format=yuv420p',
                    '-c:v', 'libx264', '-preset', 'ultrafast', '-g', str(fps * 2), path], check=True, timeout=60)


def _extract(video, folder):
    poster = os.path.join(folder, "out-poster.jpg")
    diag = {}
    ok = cx.extract_cover_by_cd2(video, poster, diagnostic=diag)
    leftovers = [f for f in os.listdir(folder) if ".try" in f]
    return ok, (cx._dominant_share(poster) if ok else None), leftovers, diag


def test_card_at_first_position_moves_on():
    if not shutil.which("ffmpeg"):
        return
    with tempfile.TemporaryDirectory() as d:
        video = os.path.join(d, "a.mp4")
        _make_video(video, 100, 700)  # 首选点第 70 秒仍是片头卡，第二个点 210 秒是正片
        ok, share, leftovers, diag = _extract(video, d)
        assert ok and share < cx.CARD_SHARE and not leftovers, (ok, share, leftovers, diag)


def test_all_cards_still_yield_a_cover():
    if not shutil.which("ffmpeg"):
        return
    with tempfile.TemporaryDirectory() as d:
        video = os.path.join(d, "a.mp4")
        _make_video(video, 39, 40)
        ok, share, leftovers, diag = _extract(video, d)
        assert ok and share >= cx.CARD_SHARE and not leftovers, (ok, share, leftovers, diag)


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
