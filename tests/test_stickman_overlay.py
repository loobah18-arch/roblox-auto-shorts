import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from PIL import Image


class TestStickmanOverlay(unittest.TestCase):
    def test_generate_small_loop(self):
        from stickman_overlay import FPS, LOOP_SECONDS, generate_stickman_frames

        with tempfile.TemporaryDirectory() as td:
            pattern = generate_stickman_frames(td, seed=3, fps=4, loop_seconds=6)
            self.assertTrue(str(pattern).endswith("frame_%04d.png"))
            frames = sorted(Path(td).glob("frame_*.png"))
            self.assertEqual(len(frames), 24)
            im = Image.open(frames[0])
            self.assertEqual(im.size, (480, 560))
            self.assertEqual(im.mode, "RGBA")
            alpha = im.getchannel("A")
            self.assertGreater(sum(1 for px in alpha.getdata() if px > 200), 5000)

    def test_segment_plan_deck_no_adjacent_repeats(self):
        from stickman_overlay import _segment_plan

        plan = _segment_plan(11, 25)
        self.assertEqual(plan[0], ("bounce", "grin"))
        actions = [a for a, _ in plan]
        for a, b in zip(actions, actions[1:]):
            self.assertNotEqual(a, b)

    def test_with_stickman_rewrites_filter_and_adds_input(self):
        from anime_video_engine import _with_stickman

        cmd = ["ffmpeg", "-y", "-i", "in.mp4", "-i", "voice.mp3", "-stream_loop", "-1", "-i", "bgm.mp3"]
        fg = "[0:v]scale=1920:1080[base];[base]ass='subs.ass'[v]"
        cmd2, fg2 = _with_stickman(
            cmd, fg, "stick/frame_%04d.png",
            height_px=340, x_expr="100.0", y_expr="700", trim_start=5.0, flip=True,
        )
        self.assertEqual(cmd2.count("-i"), 4)
        self.assertIn("[3:v]trim=start=5.000,setpts=PTS-STARTPTS,scale=292:340", fg2)
        self.assertIn("hflip,format=rgba[stick]", fg2)
        self.assertIn("[vbase][stick]overlay=x='100.0':y='700'", fg2)
        self.assertTrue(fg2.endswith("[v]"))

    def test_derive_short_does_not_add_second_stickman(self):
        """Shorts inherit the stickman baked into master slices; the derive
        step must not composite a second copy."""
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from anime_video_engine import derive_short_from_master

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            master = td_path / "fake_master.mp4"
            master.write_bytes(b"fake")
            with patch("subprocess.run") as mock_run:
                mock_run.return_value.returncode = 0
                derive_short_from_master(
                    master_video_path=master,
                    output_short_path=td_path / "fake_short.mp4",
                    start_time=0.0,
                    end_time=8.0,
                    dry_run=False,
                    square_1to1=True,
                )
                cmd = mock_run.call_args[0][0]
                fg = cmd[cmd.index("-filter_complex") + 1]
                self.assertNotIn("[stick]", fg)
                self.assertEqual(fg.count("overlay="), 1)

    def test_stickman_x_expr_clamped(self):
        from anime_video_engine import _stickman_x_expr

        expr = _stickman_x_expr([0.95, 0.95, 0.95, 0.95], lambda cx: cx * 1920, 300, 1920, 1, 6.0)
        # right-edge anchor must clamp to out_w - stick_w - 4 = 1616
        self.assertIn("1616.0", expr)
        self.assertTrue(expr.startswith("if(lt(t"))


if __name__ == "__main__":
    unittest.main()
