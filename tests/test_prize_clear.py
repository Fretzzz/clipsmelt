"""Words stay off the won card and its value when the app panel is on top, also while the title is up."""
import subprocess

from clipagent.media import bold_edit as be
from clipagent.media import placement


def test_words_keep_off_the_prize(tmp_path):
    v = tmp_path / "v.mp4"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "color=c=0x181830:s=540x960:r=10:d=6",
                    "-pix_fmt", "yuv420p", str(v)], check=True)
    title = (100, 843, 980, 1017)
    words = [(0.2, 0.8, 400, [title, *be.PRIZE]), (4.0, 4.6, 400, list(be.PRIZE)), (5.0, 5.5, 400)]
    spots = placement.plan_words(v, words, 6.0, [], prefer_y=960, also_y=[be.PRIZE_GAP_Y])
    for sp, (_, _, _, *off) in zip(spots, words):
        for x0, y0, x1, y1 in (off[0] if off else []):
            assert sp.x + 200 <= x0 or sp.x - 200 >= x1 or sp.y + 45 <= y0 or sp.y - 45 >= y1
    assert spots[1].y == spots[2].y          # and they don't jump around while the shot stays the same
