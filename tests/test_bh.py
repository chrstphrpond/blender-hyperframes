"""Checks for bh.py that need neither Blender nor the network.

    python3 -m unittest discover -s tests -v
"""
import argparse
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = next(p for p in (ROOT / "scripts/bh.py", ROOT / "skill/scripts/bh.py") if p.is_file())
SPEC = importlib.util.spec_from_file_location("bh", SCRIPT)
bh = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(bh)


def render_args(**kw):
    base = dict(res=None, frames=None, stills=None, percent=None, samples=None, fps=None)
    base.update(kw)
    return argparse.Namespace(**base)


class RenderArgs(unittest.TestCase):
    def test_good_values_pass(self):
        bh.check_render_args(render_args(res="1920x1080", frames="1-120", fps=30, samples=64, percent=50))
        bh.check_render_args(render_args(stills="1, 60,120"))
        bh.check_render_args(render_args(frames="12"))

    def test_bad_values_stop_with_a_message(self):
        for kw in (dict(res="1920"), dict(res="0x1080"), dict(res="wide"), dict(frames="10-1"), dict(frames="a-b"),
                   dict(stills="1;2"), dict(stills="1", frames="1-2"), dict(fps=0), dict(percent=0), dict(samples=-4)):
            with self.subTest(kw=kw), self.assertRaises(SystemExit) as stop:
                bh.check_render_args(render_args(**kw))
            self.assertIn("bh:", str(stop.exception))


class Frames(unittest.TestCase):
    def folder(self, numbers, empty=()):
        d = Path(tempfile.mkdtemp())
        for n in numbers:
            (d / f"frame_{n:04d}.png").write_bytes(b"" if n in empty else b"png")
        return d

    def manifest(self, d, **data):
        (d / bh.MANIFEST).write_text(json.dumps(data), encoding="utf-8")
        return d

    def test_continuous_run(self):
        files, first, info = bh.frames_in(self.folder(range(5, 15)))
        self.assertEqual((len(files), first, info), (10, 5, None))

    def test_render_that_stopped_early_is_refused(self):
        d = self.manifest(self.folder(range(1, 41)), frames=[1, 120], fps=30, complete=False)
        with self.assertRaises(SystemExit) as stop:
            bh.frames_in(d)
        self.assertIn("stopped before it finished", str(stop.exception))
        self.assertIn("41-120 of 1-120", str(stop.exception))

    def test_frames_left_by_an_older_longer_render_are_ignored(self):
        d = self.manifest(self.folder(range(1, 151)), frames=[1, 120], fps=24, complete=True)
        files, first, info = bh.frames_in(d)
        self.assertEqual((len(files), first, files[-1].name, info["fps"]), (120, 1, "frame_0120.png", 24))

    def test_a_stills_folder_is_named_as_such(self):
        d = self.manifest(self.folder([1, 60, 120]), stills=[1, 60, 120], complete=True)
        with self.assertRaises(SystemExit) as stop:
            bh.frames_in(d)
        self.assertIn("holds stills", str(stop.exception))

    def test_a_broken_manifest_falls_back_to_the_gap_check(self):
        d = self.folder([1, 2, 3])
        (d / bh.MANIFEST).write_text("{not json", encoding="utf-8")
        self.assertEqual(len(bh.frames_in(d)[0]), 3)

    def test_gap_is_refused_and_named(self):
        with self.assertRaises(SystemExit) as stop:
            bh.frames_in(self.folder([1, 2, 4, 5]))
        self.assertIn("Missing: 3 of 1-5", str(stop.exception))

    def test_empty_file_counts_as_missing(self):
        with self.assertRaises(SystemExit) as stop:
            bh.frames_in(self.folder([1, 2, 3], empty=(2,)))
        self.assertIn("Missing: 2 of 1-3", str(stop.exception))

    def test_no_frames_and_no_folder(self):
        with self.assertRaises(SystemExit):
            bh.frames_in(self.folder([]))
        with self.assertRaises(SystemExit):
            bh.frames_in(Path(tempfile.mkdtemp()) / "nope")

    def test_other_pngs_are_ignored(self):
        d = self.folder([1, 2])
        (d / "frame_final.png").write_bytes(b"x")
        (d / "sheet.png").write_bytes(b"x")
        self.assertEqual(len(bh.frames_in(d)[0]), 2)

    def test_dialog_that_is_not_utf8_is_named(self):
        f = Path(tempfile.mkdtemp()) / "dialog.txt"
        f.write_bytes("dev: hi".encode("utf-16"))
        with self.assertRaises(SystemExit) as stop:
            bh.parse_dialog(f)
        self.assertIn("not UTF-8", str(stop.exception))


class Small(unittest.TestCase):
    def test_alpha_formats(self):
        for fmt in ("rgba", "rgba64be", "ya8", "ya16be\n", "gbrap"):
            self.assertTrue(bh.has_alpha(fmt), fmt)
        for fmt in ("rgb24", "gray", "pal8", "rgb48be", ""):
            self.assertFalse(bh.has_alpha(fmt), fmt)

    def test_newest_blender_wins(self):
        paths = ["/home/u/blender-4.2.3-linux-x64/blender", "/home/u/blender-5.0.1-linux-x64/blender",
                 "/Applications/Blender.app/Contents/MacOS/Blender"]
        self.assertEqual(max(paths, key=bh.version_key), paths[1])
        self.assertEqual(bh.version_key(r"C:\Program Files\Blender Foundation\Blender 4.5\blender.exe"), [4, 5])

    def test_percent_in_a_folder_name_is_escaped_for_ffmpeg(self):
        self.assertEqual(bh.seq(Path("renders/50% done")), "renders/50%% done")

    def test_blender_env_may_point_at_the_app_folder(self):
        import os
        app = Path(tempfile.mkdtemp()) / "Blender.app"
        (app / "Contents/MacOS").mkdir(parents=True)
        (app / "Contents/MacOS/Blender").write_text("x")
        old = os.environ.get("BLENDER")
        try:
            os.environ["BLENDER"] = f'"{app}"'
            self.assertEqual(bh.find_blender(), str(app / "Contents/MacOS/Blender"))
            os.environ["BLENDER"] = str(app.parent)
            with self.assertRaises(SystemExit):
                bh.find_blender()
        finally:
            os.environ.pop("BLENDER", None) if old is None else os.environ.__setitem__("BLENDER", old)


class Dialog(unittest.TestCase):
    def parse(self, text):
        f = Path(tempfile.mkdtemp()) / "dialog.txt"
        f.write_text(text, encoding="utf-8")
        return bh.parse_dialog(f)

    def test_lines_cards_and_comments(self):
        lines, cards = self.parse("﻿// note\ndev: Ship it.\n#card BUILD | 87% | passing\nBuddy : On it: now.\n#card off\n")
        self.assertEqual([(ln["speaker"], ln["text"]) for ln in lines], [("dev", "Ship it."), ("buddy", "On it: now.")])
        self.assertEqual(cards[0]["progress"], 0.87)
        self.assertEqual(cards[0]["after"], 1)
        self.assertTrue(cards[1]["off"])

    def test_bad_lines_name_the_line_number(self):
        for text, where in (("just words\n", ":1:"), ("dev: hi\n#card only-label\n", ":2:"), ("// nothing\n", "no spoken")):
            with self.subTest(text=text), self.assertRaises(SystemExit) as stop:
                self.parse(text)
            self.assertIn(where, str(stop.exception))


class Paths(unittest.TestCase):
    def test_inside_keeps_downloads_in_their_folder(self):
        base = Path(tempfile.mkdtemp())
        self.assertEqual(bh.inside(base, "textures/a.png"), (base / "textures/a.png").resolve())
        for rel in ("../escape.png", "a/../../escape.png", "/etc/hosts"):
            with self.subTest(rel=rel), self.assertRaises(SystemExit):
                bh.inside(base, rel)

    def test_downloads_must_be_https(self):
        with self.assertRaises(SystemExit) as stop:
            bh.fetch("http://example.com/x.hdr", 5)
        self.assertIn("not https", str(stop.exception))

    def test_missing_inputs_are_named(self):
        with self.assertRaises(SystemExit) as stop:
            bh.need_file("/nope/scene.blend", ".blend file")
        self.assertIn(".blend file not found", str(stop.exception))


class Compose(unittest.TestCase):
    def test_captions_cannot_break_out_of_the_script_tag(self):
        d = Path(tempfile.mkdtemp())
        (d / "voice.wav").write_bytes(b"RIFF")
        (d / "clip.mp4").write_bytes(b"mp4")
        nasty = "</script><script>alert(1)</script><!--  "
        timing = {"fps": 30, "duration": 2.0, "audio": "voice.wav", "cards": [],
                  "lines": [{"i": 0, "speaker": "dev", "text": nasty, "start": 0.4, "end": 1.2, "file": "lines/000.wav"}]}
        (d / "timing.json").write_text(json.dumps(timing), encoding="utf-8")
        a = argparse.Namespace(timing=str(d / "timing.json"), clip=str(d / "clip.mp4"), out=str(d / "video"),
                               style="punch", title="<b>T</b>")
        with redirect_stdout(io.StringIO()):
            bh.compose(a)
        html = (d / "video/index.html").read_text(encoding="utf-8")
        blob = html.split('id="skit-data">', 1)[1].split("</script>", 1)[0]
        self.assertNotIn("<", blob)
        self.assertNotIn(" ", blob)
        self.assertEqual(json.loads(blob)["lines"][0]["text"], nasty)
        self.assertNotIn("{{", html)

    def test_a_file_that_is_not_a_timing_file_is_refused(self):
        d = Path(tempfile.mkdtemp())
        (d / "timing.json").write_text("{}", encoding="utf-8")
        a = argparse.Namespace(timing=str(d / "timing.json"), clip="x", out=str(d), style="punch", title=None)
        with self.assertRaises(SystemExit) as stop:
            bh.compose(a)
        self.assertIn("not a timing file", str(stop.exception))


if __name__ == "__main__":
    unittest.main()
