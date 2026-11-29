#!/usr/bin/env python3
"""blender-hyperframes helper. Stdlib only, Python 3.10+, Windows, macOS and Linux.

    python bh.py doctor                      what is installed, what is missing, how to install it
    python bh.py build build_scene.py -- --out scene/scene.blend
    python bh.py stats scene/scene.blend     objects, polys, camera, frame range as JSON
    python bh.py render scene/scene.blend --out renders/shot01 --preview [--stills 1,60,120]
    python bh.py sheet renders/shot01        contact sheet (sheet.jpg) to look at
    python bh.py encode renders/shot01 --out video/assets/shot01.mp4 [--alpha webm|mov]
    python bh.py voices dialog.txt --out skit/ [--voice dev=am_michael --voice buddy=bm_george] [--gap 0.25] [--lead 0.4] [--speed 1.0]
    python bh.py compose skit/timing.json --clip shot.mp4 --out video/ [--style subtitle|punch|story] [--title "..."]
    python bh.py polyhaven list --type hdris --category studio
    python bh.py polyhaven get studio_small_09 --res 2k --out assets/
    python bh.py blender -- <any blender arguments>
    python bh.py --version

No Python on Windows: `uv run --no-project bh.py ...` runs it with uv's own Python.
Set BLENDER to the blender executable if `doctor` can't find it.
"""

import argparse
import glob
import http.client
import json
import math
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import time
import urllib.parse
import urllib.error
import urllib.request
from pathlib import Path

VERSION = "0.2.0"
HERE = Path(__file__).resolve().parent
TEMPLATES = HERE.parent / "templates"
JOB = HERE / "blender_job.py"
MANIFEST = "bh_render.json"  # written by blender_job.py into every render folder
IS_WIN = os.name == "nt"
UA = f"blender-hyperframes-skill/{VERSION}"
PH_API = "https://api.polyhaven.com"


def die(msg):
    raise SystemExit(f"bh: {msg}")


def need_file(path, what):
    """Resolve a path the user gave, or stop with a message that names what is missing."""
    p = Path(path).expanduser()
    if not p.is_file():
        die(f"{what} not found: {p}")
    return p.resolve()


def need_tool(name):
    hit = shutil.which(name)
    if not hit:
        die(f"{name} not found on PATH; run `bh.py doctor` for the install line")
    return hit


def need_job():
    if not JOB.is_file():
        die(f"{JOB.name} is missing next to bh.py ({HERE}). Keep the skill's scripts folder together: "
            "bh.py, blender_job.py and bh_scene.py")
    return str(JOB)


# ---------- finding tools ----------

def version_key(path):
    """Sort key from the last dotted version in a path: .../blender-4.2.3-linux-x64/blender gives [4, 2, 3]."""
    hits = re.findall(r"\d+(?:\.\d+)+", str(path))
    return [int(n) for n in hits[-1].split(".")] if hits else [0]


def find_blender():
    env = (os.environ.get("BLENDER") or "").strip().strip('"').strip("'")
    if env:
        p = Path(env).expanduser()
        if p.is_dir():  # the install folder or the macOS .app was given instead of the program inside it
            inner = [q for q in (p / "blender.exe", p / "Contents/MacOS/Blender", p / "blender") if q.is_file()]
            return str(inner[0]) if inner else die(f"BLENDER={env} is a folder with no Blender program in it; "
                                                   "set it to the full path of blender.exe or the Blender binary")
        return str(p) if p.is_file() else shutil.which(env) or die(f"BLENDER={env} does not exist")
    hit = shutil.which("blender")
    if hit:
        return hit
    candidates = []
    if IS_WIN:
        for root in (os.environ.get("ProgramFiles", r"C:\Program Files"),
                     os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
                     os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs")):
            candidates += glob.glob(os.path.join(root, "Blender Foundation", "Blender*", "blender.exe"))
            candidates += glob.glob(os.path.join(root, "Steam", "steamapps", "common", "Blender", "blender.exe"))
    elif sys.platform == "darwin":
        candidates += glob.glob("/Applications/Blender*.app/Contents/MacOS/Blender")
        candidates += glob.glob(os.path.expanduser("~/Applications/Blender*.app/Contents/MacOS/Blender"))
    else:
        candidates += [p for p in ("/snap/bin/blender", "/usr/local/bin/blender", "/opt/blender/blender") if Path(p).exists()]
        candidates += glob.glob(os.path.expanduser("~/blender*/blender"))
    return max(candidates, key=version_key) if candidates else None


def kill_tree(proc):
    """Stop a child and everything it started (Blender, or node behind npx.cmd), so nothing renders on unseen."""
    if proc.poll() is not None:
        return
    try:
        if IS_WIN:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True, timeout=30)
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, subprocess.SubprocessError):
        proc.kill()
    for stream in (proc.stdout, proc.stderr):
        if stream:
            stream.close()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        pass


def run(cmd, timeout=None, check=True, capture=True, hint="Raise --timeout"):
    """Run a tool in its own process group and never leave it running: on timeout, Ctrl-C or SIGTERM it is killed."""
    env = dict(os.environ, BH_SCRIPTS=str(HERE))  # build scripts import bh_scene from here
    own_group = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if IS_WIN else {"start_new_session": True}
    pipe = subprocess.PIPE if capture else None
    try:
        proc = subprocess.Popen(cmd, stdout=pipe, stderr=pipe, text=True, encoding="utf-8", errors="replace",
                                env=env, **own_group)
    except FileNotFoundError:
        die(f"not found: {cmd[0]}; run `bh.py doctor` for the install line")
    except OSError as e:
        die(f"could not start {cmd[0]}: {e}")
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        kill_tree(proc)
        die(f"{Path(cmd[0]).name} was stopped after {timeout} s. {hint}")
    except BaseException:
        kill_tree(proc)
        raise
    r = subprocess.CompletedProcess(cmd, proc.returncode, out, err)
    if check and r.returncode != 0:
        tail = "\n".join(((r.stdout or "") + (r.stderr or "")).strip().splitlines()[-25:])
        die(f"{Path(cmd[0]).name} failed (exit {r.returncode}):\n{tail}")
    return r


def tool_version(cmd, pattern=r"(\d+\.\d+(?:\.\d+)?)"):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return None
    m = re.search(pattern, (r.stdout or "") + (r.stderr or ""))
    return m.group(1) if m else None


def blender_cmd(*args):
    exe = find_blender()
    if not exe:
        die("Blender not found. Install it (see `bh.py doctor`) or set BLENDER to blender.exe")
    return [exe, *args]


def bh_json(stdout):
    for line in reversed(stdout.splitlines()):
        if line.startswith("BH_JSON "):
            return json.loads(line[8:])
    die("no result from blender_job.py:\n" + "\n".join(stdout.splitlines()[-25:]))


# ---------- commands ----------

INSTALL = {
    "blender": {"win": "winget install -e --id BlenderFoundation.Blender", "mac": "brew install --cask blender",
                "linux": "sudo snap install blender --classic"},
    "uv": {"win": "winget install -e --id astral-sh.uv", "mac": "brew install uv",
           "linux": "curl -LsSf https://astral.sh/uv/install.sh | sh"},
    "ffmpeg": {"win": "winget install -e --id Gyan.FFmpeg", "mac": "brew install ffmpeg", "linux": "sudo apt install ffmpeg"},
    "node": {"win": "winget install -e --id OpenJS.NodeJS.LTS", "mac": "brew install node", "linux": "use nodesource or nvm, Node 22+"},
    "mcp-for-blender": {"all": "claude mcp add blender uvx mcp-for-blender  (then: uvx mcp-for-blender install-addon, "
                               "enable the add-on in Blender, start its server)"},
    "hyperframes": {"all": "claude plugin marketplace add heygen-com/hyperframes && "
                           "claude plugin install hyperframes@hyperframes  (or: npx skills add heygen-com/hyperframes)"},
}


def fix_for(tool):
    hints = INSTALL[tool]
    key = "win" if IS_WIN else "mac" if sys.platform == "darwin" else "linux"
    return hints.get("all") or hints[key]


def doctor(a):
    rows = []

    def add(tool, ok, found, note="", required=True, fix=None):
        rows.append({"tool": tool, "ok": bool(ok), "required": required, "found": found or "", "note": note,
                     "fix": "" if ok else (fix or fix_for(tool))})

    parts = [HERE / "blender_job.py", HERE / "bh_scene.py", TEMPLATES / "build_scene.py",
             TEMPLATES / "skit_scene.py", TEMPLATES / "skit_overlay.html"]
    gone = [q.name for q in parts if not q.is_file()]
    add("skill files", not gone, str(HERE.parent) if not gone else "missing: " + ", ".join(gone),
        fix="reinstall the skill so scripts/ and templates/ sit next to each other")

    exe = find_blender()
    bver = tool_version([exe, "-b", "--factory-startup", "--version"], r"Blender (\d+\.\d+(?:\.\d+)?)") if exe else None
    old = bver and [int(x) for x in bver.split(".")[:2]] < [4, 2]
    add("blender", exe and bver and not old, f"{bver} {exe}" if exe else None, "needs 4.2 or later" if old else "")
    uvx = shutil.which("uvx")
    add("uv", uvx, tool_version(["uv", "--version"]), "optional: runs MCP for Blender", required=False)
    ff = shutil.which("ffmpeg")
    add("ffmpeg", ff and shutil.which("ffprobe"), tool_version(["ffmpeg", "-version"], r"ffmpeg version (\S+)"), "encodes renders; HyperFrames needs it")
    nver = tool_version(["node", "--version"])
    add("node", nver and int(nver.split(".")[0]) >= 22, nver, "HyperFrames needs Node 22+")
    claude = shutil.which("claude")
    if claude:
        try:
            ok = subprocess.run([claude, "mcp", "get", "blender"], capture_output=True, text=True, timeout=60).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            ok = False
        add("mcp-for-blender", ok, "claude mcp: blender" if ok else None,
            "optional: live scene control; headless scripts work without it", required=False)
    home = Path.home()
    hf = [p for p in (home / ".claude/skills/hyperframes", home / ".agents/skills/hyperframes") if p.exists()]
    hf += [Path(p) for p in glob.glob(str(home / ".claude/plugins/cache/hyperframes*/*/*"))]
    add("hyperframes", hf, str(hf[0]) if hf else None, "the HyperFrames skills for the edit")
    ready = all(r["ok"] for r in rows if r["required"])
    if a.json:
        print(json.dumps({"version": VERSION, "platform": platform.platform(), "ready": ready, "tools": rows}, indent=1))
    else:
        print(f"bh {VERSION} on {platform.platform()}")
        for r in rows:
            mark = "ok  " if r["ok"] else "MISS" if r["required"] else "opt "
            print(f"{mark} {r['tool']:<16} {r['found']}" + (f"  ({r['note']})" if r["note"] else ""))
            if not r["ok"]:
                print(f"     install: {r['fix']}")
        print("ready" if ready else "not ready: install what is marked MISS, then open a new terminal")
    if not ready:
        sys.exit(1)


def blender_passthrough(a):
    args = a.args[1:] if a.args[:1] == ["--"] else a.args
    r = subprocess.run(blender_cmd(*args))
    sys.exit(r.returncode)


def build(a):
    script = need_file(a.script, "build script")
    extra = a.args[1:] if a.args[:1] == ["--"] else a.args
    r = run(blender_cmd("-b", "--factory-startup", "--python-exit-code", "1", "-P", str(script), "--", *extra),
            timeout=a.timeout)
    print("\n".join(r.stdout.strip().splitlines()[-15:]))


def stats(a):
    blend = need_file(a.blend, ".blend file (build it first with `bh.py build`)")
    r = run(blender_cmd("-b", str(blend), "--python-exit-code", "1", "-P", need_job(), "--", "stats"),
            timeout=300)
    print(json.dumps(bh_json(r.stdout), indent=1))


def check_render_args(a):
    if a.res and not re.fullmatch(r"[1-9]\d{1,4}x[1-9]\d{1,4}", a.res.lower()):
        die(f"--res expects WIDTHxHEIGHT such as 1920x1080, got {a.res}")
    if a.frames:
        m = re.fullmatch(r"(\d+)(?:-(\d+))?", a.frames)
        if not m or (m.group(2) and int(m.group(2)) < int(m.group(1))):
            die(f"--frames expects START-END such as 1-120, got {a.frames}")
    if a.stills and not re.fullmatch(r"\d+(,\d+)*", a.stills.replace(" ", "")):
        die(f"--stills expects frame numbers such as 1,60,120, got {a.stills}")
    if a.frames and a.stills:
        die("use --frames or --stills, not both")
    for name, val, low, high in (("--percent", a.percent, 1, 400), ("--samples", a.samples, 1, 65536),
                                 ("--fps", a.fps, 1, 240)):
        if val is not None and not low <= val <= high:
            die(f"{name} must be between {low} and {high}, got {val}")


def render(a):
    check_render_args(a)
    blend = need_file(a.blend, ".blend file (build it first with `bh.py build`)")
    job = ["render", "--out", str(Path(a.out).resolve()), "--engine", a.engine]
    for flag, val in (("--res", a.res), ("--percent", a.percent), ("--samples", a.samples), ("--fps", a.fps),
                      ("--frames", a.frames), ("--stills", a.stills), ("--hide", a.hide)):
        if val:
            job += [flag, str(val).replace(" ", "") if flag == "--stills" else str(val)]
    job += ["--preview"] if a.preview else []
    job += ["--transparent"] if a.transparent else []
    r = run(blender_cmd("-b", str(blend), "--python-exit-code", "1", "-P", need_job(), "--", *job),
            timeout=a.timeout,
            hint="The frames already written are kept: render the rest with --frames, or raise --timeout")
    print(json.dumps(bh_json(r.stdout), indent=1))


def has_alpha(pix_fmt):
    """True for the PNG pixel formats that carry transparency."""
    return pix_fmt.strip() in {"rgba", "rgba64be", "rgba64le", "ya8", "ya16be", "ya16le", "gbrap", "gbrap16be", "gbrap16le"}


def seq(path):
    """A path for FFmpeg's image-sequence reader and writer, where a bare % starts a frame-number pattern."""
    return str(path).replace("%", "%%")


def read_manifest(folder):
    try:
        data = json.loads((Path(folder) / MANIFEST).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def frames_in(folder):
    """The frames of one continuous render, as (files, first frame number, manifest or None).

    With the manifest that `bh.py render` leaves in the folder, the frames must be exactly the range that was
    asked for: a render that stopped early is refused, and frames left over from an older, longer render are
    ignored. Without one (frames from elsewhere) the numbers found must simply have no gaps.
    """
    folder = Path(folder)
    if not folder.is_dir():
        die(f"render folder not found: {folder}")
    found = {}
    for f in folder.glob("frame_*.png"):
        m = re.fullmatch(r"frame_(\d+)", f.stem)
        if m and f.stat().st_size > 0:
            found[int(m.group(1))] = f
    if not found:
        die(f"no frame_####.png in {folder}; render first with `bh.py render`")
    info = read_manifest(folder)
    if info and info.get("stills"):
        die(f"{folder} holds stills ({', '.join(map(str, info['stills'][:8]))}), not a continuous render. "
            "Look at the PNGs directly; a sheet or a clip needs `bh.py render` without --stills")
    try:
        want = range(int(info["frames"][0]), int(info["frames"][1]) + 1) if info else None
    except (KeyError, IndexError, TypeError, ValueError):
        info, want = None, None
    nums = sorted(found)
    want = want or range(nums[0], nums[-1] + 1)
    missing = [n for n in want if n not in found]
    if missing:
        if len(missing) > 1 and missing == list(range(missing[0], missing[-1] + 1)):
            runs = f"{missing[0]}-{missing[-1]}"
        else:
            runs = ", ".join(map(str, missing[:12])) + (" ..." if len(missing) > 12 else "")
        why = "the render stopped before it finished" if info and not info.get("complete") else "frames are missing"
        die(f"{folder}: {why}, so the clip would be short. Missing: {runs} of {want[0]}-{want[-1]}. "
            f"Render them with `bh.py render ... --out {folder} --frames START-END`")
    return [found[n] for n in want], want[0], info


def sheet(a):
    need_tool("ffmpeg")
    if a.cols < 1 or a.rows < 1 or a.width < 16:
        die("--cols and --rows must be at least 1, and --width at least 16")
    files, first, _ = frames_in(a.dir)
    cells = a.cols * a.rows
    step = max(1, math.ceil(len(files) / cells))  # rounded up, so the sheet reaches the end of the shot
    out = Path(a.out or Path(a.dir) / "sheet.jpg")
    vf = (f"select='not(mod(n\\,{step}))*lt(n\\,{len(files)})',scale={a.width}:-2,"
          f"drawtext=text='%{{eif\\:n*{step}+{first}\\:d}}':x=8:y=8:fontsize=20:fontcolor=white:box=1:boxcolor=black@0.5,"
          f"tile={a.cols}x{a.rows}:padding=4:color=gray")
    cmd = ["ffmpeg", "-v", "error", "-y", "-start_number", str(first), "-i", seq(Path(a.dir)) + "/frame_%04d.png",
           "-vf", vf, "-frames:v", "1", "-q:v", "3", "-update", "1", str(out)]  # -update writes the name as given
    out.parent.mkdir(parents=True, exist_ok=True)
    slow = "The contact sheet took too long; try fewer --cols and --rows"
    labels = run(cmd, check=False, timeout=600, hint=slow).returncode == 0
    if not labels:  # some ffmpeg builds lack drawtext (no libfreetype): same sheet without frame numbers
        cmd[cmd.index("-vf") + 1] = re.sub(r"drawtext=[^,]*(?:\\,[^,]*)*,", "", vf)
        run(cmd, timeout=600, hint=slow)
    print(json.dumps({"sheet": str(out), "frames": len(files), "every": step, "first": first, "labels": labels}))


def encode(a):
    need_tool("ffmpeg"), need_tool("ffprobe")
    files, first, info = frames_in(a.dir)
    rendered = int(round(info["fps"])) if info and info.get("fps") else None
    warnings = []
    if a.fps is None:
        a.fps = rendered or 30
    elif rendered and rendered != a.fps:
        warnings.append(f"the frames were rendered at {rendered} fps but encoded at {a.fps}: "
                        f"the clip plays {a.fps / rendered:.2f}x speed")
    if not 1 <= a.fps <= 240:
        die(f"--fps must be between 1 and 240, got {a.fps}")
    probe = run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=pix_fmt",
                 "-of", "default=nw=1:nk=1", str(files[0])], timeout=120)
    alpha = has_alpha(probe.stdout)
    if a.alpha and not alpha:
        die(f"the frames in {a.dir} have no transparency. Render them with --transparent "
            "(and --hide the backdrop), then encode again")
    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    gop = str(a.fps)  # a keyframe every second keeps HyperFrames seeks frame-accurate
    src = ["ffmpeg", "-v", "error", "-y", "-framerate", str(a.fps), "-start_number", str(first),
           "-i", seq(Path(a.dir)) + "/frame_%04d.png", "-frames:v", str(len(files))]
    even = ["-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2"]
    if a.alpha == "webm":
        out = out.with_suffix(".webm")
        codec = ["-c:v", "libvpx-vp9", "-pix_fmt", "yuva420p", "-b:v", "0", "-crf", str(a.crf or 30),
                 "-row-mt", "1", "-auto-alt-ref", "0", "-g", gop]
    elif a.alpha == "mov":
        out = out.with_suffix(".mov")
        codec = ["-c:v", "prores_ks", "-profile:v", "4444", "-pix_fmt", "yuva444p10le", "-vendor", "apl0"]
    else:
        out = out.with_suffix(".mp4")
        codec = ["-c:v", "libx264", "-preset", "medium", "-crf", str(a.crf or 18), "-g", gop, "-keyint_min", gop,
                 "-pix_fmt", "yuv420p", "-movflags", "+faststart"]
    # encode beside the target and swap it in when done, so a failed encode never replaces the last good clip
    part = out.with_name(f"{out.stem}.part{out.suffix}")
    try:
        run(src + even + codec + [str(part)], timeout=a.timeout,
            hint="The encode took too long; raise --timeout")
        os.replace(part, out)
    finally:
        if part.exists():
            part.unlink()
    probe = run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                 "stream=width,height,codec_name,pix_fmt,r_frame_rate:format=duration",
                 "-of", "json", str(out)], timeout=120)
    info = json.loads(probe.stdout or "{}")
    if not info.get("streams"):
        die(f"ffmpeg wrote {out} but it has no video stream")
    s = info["streams"][0]
    # "alpha" is whether transparency was kept; ffprobe itself shows a VP9 cutout as plain yuv420p
    result = {"out": str(out), "codec": s.get("codec_name"), "size": [s.get("width"), s.get("height")],
              "pix_fmt": s.get("pix_fmt"), "alpha": bool(a.alpha), "fps": s.get("r_frame_rate"),
              "duration": float(info["format"].get("duration", 0)), "frames": len(files)}
    if warnings:
        result["warnings"] = warnings
    print(json.dumps(result))


# ---------- skit: voices and overlay ----------

DEFAULT_VOICES = {"dev": "am_michael", "buddy": "bm_george"}
FALLBACK_VOICE = "am_adam"
TAIL = 0.8  # silence after the last line


def hyperframes_cli():
    """Command prefix that runs the HyperFrames CLI: env var, newest plugin copy, then npx."""
    env = os.environ.get("HYPERFRAMES_CLI")
    node = shutil.which("node")
    if env:
        if not Path(env).exists():
            die(f"HYPERFRAMES_CLI={env} does not exist")
        return [node or die("node not found (HyperFrames needs Node 22+)"), env]
    pattern = str(Path.home() / ".claude/plugins/cache/hyperframes/hyperframes/*/skills/hyperframes/scripts/plugin-cli.mjs")
    hits = glob.glob(pattern)
    if hits and node:
        return [node, max(hits, key=version_key)]
    npx = shutil.which("npx.cmd" if IS_WIN else "npx")
    if not npx:
        die("HyperFrames CLI not found: set HYPERFRAMES_CLI to plugin-cli.mjs, or install Node 22+ for npx")
    return [npx, "--yes", "hyperframes"]


def parse_dialog(path):
    lines, cards = [], []  # cards: dicts with 'after' = index of the first spoken line they apply to
    try:
        text = Path(path).read_text(encoding="utf-8-sig")
    except UnicodeDecodeError:
        die(f"{path} is not UTF-8 text; save it as UTF-8 (Notepad: Save as, Encoding UTF-8)")
    for n, raw in enumerate(text.splitlines(), 1):
        t = raw.strip()
        if not t or t.startswith("//"):
            continue
        if t.startswith("#card"):
            body = t[5:].strip()
            if body.lower() == "off":
                cards.append({"after": len(lines), "off": True})
                continue
            parts = [x.strip() for x in body.split("|")]
            if len(parts) < 2 or not parts[0] or not parts[1]:
                die(f"{path}:{n}: expected '#card LABEL | VALUE | SUFFIX' or '#card off'")
            c = {"after": len(lines), "label": parts[0], "value": parts[1], "suffix": parts[2] if len(parts) > 2 else ""}
            m = re.match(r"^\s*(-?\d+(?:\.\d+)?)\s*%\s*$", c["value"])
            if m:
                c["progress"] = round(max(0.0, min(1.0, float(m.group(1)) / 100)), 4)
            cards.append(c)
            continue
        m = re.match(r"^([A-Za-z0-9_\- ]+?)\s*:\s*(.+)$", t)
        if not m:
            die(f"{path}:{n}: expected 'speaker: text', got: {t[:60]}")
        lines.append({"speaker": m.group(1).strip().lower(), "text": m.group(2).strip()})
    if not lines:
        die(f"{path}: no spoken lines")
    return lines, cards


def probe_duration(path):
    r = run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(path)],
            timeout=120)
    try:
        return float(r.stdout.strip())
    except ValueError:
        die(f"could not read the length of {path}")


def voices(a):
    need_tool("ffmpeg"), need_tool("ffprobe")
    if a.gap < 0 or a.lead < 0 or not 0.5 <= a.speed <= 2.0 or not 1 <= a.fps <= 240:
        die("--gap and --lead can't be negative, --speed is 0.5 to 2.0, --fps is 1 to 240")
    lines, raw_cards = parse_dialog(need_file(a.dialog, "dialog file"))
    vmap = dict(DEFAULT_VOICES)
    for item in a.voice or []:
        if "=" not in item:
            die(f"--voice expects speaker=voice, got {item}")
        k, v = item.split("=", 1)
        vmap[k.strip().lower()] = v.strip()
    out = Path(a.out)
    (out / "lines").mkdir(parents=True, exist_ok=True)
    cli = hyperframes_cli()
    speakers = {}
    for i, ln in enumerate(lines):
        voice = vmap.get(ln["speaker"], FALLBACK_VOICE)
        speakers.setdefault(ln["speaker"], {"voice": voice})
        wav = out / "lines" / f"{i:03d}.wav"
        # The words travel in a file, never on the command line: npx.cmd on Windows runs through cmd.exe, where
        # a quote or & in a line could run as a command, and a line that looks like a path or a flag would be
        # read as one.
        txt = out / "lines" / f"{i:03d}.txt"
        txt.write_text(ln["text"], encoding="utf-8")
        cmd = cli + ["tts", f"--text-file={txt}", "-o", str(wav), "-v", voice, "--json"]
        if a.speed != 1.0:
            cmd += ["-s", str(a.speed)]
        if wav.exists():
            wav.unlink()  # never reuse a stale take when the text changed
        r = run(cmd, timeout=600, check=False, hint="Text-to-speech took too long; the first run downloads its "
                                                    "voice model, so try once more")
        if r.returncode != 0 or not wav.exists() or wav.stat().st_size == 0:
            tail = "\n".join(((r.stdout or "") + (r.stderr or "")).strip().splitlines()[-6:])
            die(f"HyperFrames text-to-speech failed on line {i + 1} ({ln['speaker']}, voice {voice}). Its own "
                f"message follows; if it names missing Kokoro packages, show the user the install line.\n{tail}")
        dur = probe_duration(wav)
        start = a.lead if i == 0 else lines[i - 1]["end"] + a.gap
        ln.update(i=i, start=round(start, 3), end=round(start + dur, 3), file=f"lines/{i:03d}.wav")
    duration = round(lines[-1]["end"] + TAIL, 3)

    # cards run from the start of the next spoken line to the next #card (or off, or the end)
    cards = []
    for j, c in enumerate(raw_cards):
        if c.get("off") or c["after"] >= len(lines):
            continue
        nxt = raw_cards[j + 1] if j + 1 < len(raw_cards) else None
        if nxt is None:
            end = duration
        else:
            end = lines[nxt["after"]]["start"] if nxt["after"] < len(lines) else duration
        start = lines[c["after"]]["start"]
        if end <= start:
            continue
        card = {"start": start, "end": round(end, 3), "label": c["label"], "value": c["value"], "suffix": c["suffix"]}
        if "progress" in c:
            card["progress"] = c["progress"]
        cards.append(card)

    # mix: each line delayed to its start; lines never overlap, so a plain sum is exact
    cmd = ["ffmpeg", "-v", "error", "-y"]
    for ln in lines:
        cmd += ["-i", str(out / ln["file"])]
    parts, labels = [], []
    for k, ln in enumerate(lines):
        ms = int(round(ln["start"] * 1000))
        parts.append(f"[{k}:a]aresample=48000,aformat=channel_layouts=mono,adelay={ms}|{ms}[a{k}]")
        labels.append(f"[a{k}]")
    parts.append("".join(labels) + f"amix=inputs={len(lines)}:normalize=0:duration=longest,apad=whole_dur={duration}[m]")
    cmd += ["-filter_complex", ";".join(parts), "-map", "[m]", "-t", str(duration), "-ar", "48000", "-ac", "1",
            "-c:a", "pcm_s16le", str(out / "voice.wav")]
    run(cmd, timeout=600, hint="Mixing the voices took too long")

    timing = {"fps": a.fps, "duration": duration, "audio": "voice.wav", "speakers": speakers,
              "lines": [{k: ln[k] for k in ("i", "speaker", "text", "start", "end", "file")} for ln in lines],
              "cards": cards}
    (out / "timing.json").write_text(json.dumps(timing, indent=1, ensure_ascii=False), encoding="utf-8")
    print(json.dumps({"lines": len(lines), "cards": len(cards), "duration": duration, "out": str(out / "timing.json")}))


def compose(a):
    tpath = need_file(a.timing, "timing.json (make it with `bh.py voices`)")
    try:
        timing = json.loads(tpath.read_text(encoding="utf-8"))
        duration = float(timing["duration"])
        timing["lines"][0]["start"]
    except (ValueError, KeyError, IndexError, TypeError):
        die(f"{tpath} is not a timing file from `bh.py voices` (needs duration and lines)")
    clip = need_file(a.clip, "clip")
    audio = need_file(tpath.parent / Path(str(timing.get("audio", "voice.wav"))).name, "voice audio")
    template = TEMPLATES / "skit_overlay.html"
    if not template.is_file():
        die(f"skit_overlay.html is missing from {TEMPLATES}; reinstall the skill with its templates folder")
    out = Path(a.out).resolve()
    assets = out / "assets"
    assets.mkdir(parents=True, exist_ok=True)
    clip_dst, audio_dst = assets / f"clip{clip.suffix}", assets / f"voice{audio.suffix}"
    for src, dst in ((clip, clip_dst), (audio, audio_dst)):
        if src != dst:
            shutil.copyfile(src, dst)
    data = {"style": a.style, "title": a.title or "", "duration": duration,
            "lines": timing["lines"], "cards": timing.get("cards", [])}
    # the JSON sits inside a <script> tag: nothing in a caption may close the tag or start a comment
    blob = (json.dumps(data, ensure_ascii=False).replace("<", "\\u003c").replace("\u2028", "\\u2028")
            .replace("\u2029", "\\u2029"))
    html = template.read_text(encoding="utf-8")
    for key, val in (("{{DURATION}}", f"{duration:g}"), ("{{CLIP}}", f"assets/{clip_dst.name}"),
                     ("{{AUDIO}}", f"assets/{audio_dst.name}"), ("{{DATA}}", blob)):
        html = html.replace(key, val)
    (out / "index.html").write_text(html, encoding="utf-8")
    result = {"index": str(out / "index.html"), "style": a.style, "duration": duration,
              "lines": len(data["lines"]), "cards": len(data["cards"])}
    warnings = []
    if shutil.which("ffprobe"):
        r = run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                 "stream=width,height,r_frame_rate:format=duration", "-of", "json", str(clip)], check=False, timeout=120)
        try:
            info = json.loads(r.stdout or "{}")
            w, h = info["streams"][0]["width"], info["streams"][0]["height"]
            length = float(info["format"]["duration"])
            num, _, den = info["streams"][0]["r_frame_rate"].partition("/")
            clip_fps, want_fps = float(num) / float(den or 1), float(timing.get("fps", 30))
            if abs(clip_fps - want_fps) > 0.01:
                warnings.append(f"the clip is {clip_fps:g} fps but the voices were timed for {want_fps:g} fps, so the "
                                f"picture drifts from the sound; encode with --fps {want_fps:g}")
            if w >= h:
                warnings.append(f"the clip is {w}x{h} but the skit overlay is vertical (1080x1920); "
                                "build the scene without --horizontal")
            if length + 0.1 < duration:
                warnings.append(f"the clip is {length:.2f} s but the voices run {duration:.2f} s; "
                                "render the whole frame range before the final")
        except (ValueError, KeyError, IndexError, TypeError, ZeroDivisionError):
            warnings.append("could not read the clip's size and length")
    if warnings:
        result["warnings"] = warnings
    print(json.dumps(result))


# ---------- Poly Haven (CC0 assets, no key) ----------

def fetch(url, timeout, attempts=3, missing=None):
    """Open an https URL, retrying when the server is busy or the connection drops.

    `missing` is the message for a 404, for callers that know what was being looked up.
    """
    if not url.startswith("https://"):
        die(f"refusing a download that is not https: {url}")
    last = "no response"
    for n in range(attempts):
        try:
            return urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=timeout)
        except urllib.error.HTTPError as e:
            last = f"HTTP {e.code}"
            if e.code == 404 and missing:
                die(missing)
            if e.code not in (429, 500, 502, 503, 504):
                die(f"{url.split('/')[2]} refused the request (HTTP {e.code}) for {url.rsplit('/', 1)[-1]}")
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last = str(getattr(e, "reason", e))
        if n + 1 < attempts:
            time.sleep(2 * (n + 1))
    die(f"could not reach {url.split('/')[2]} ({last}). Check the connection and try again")


def ph_get(path, missing=None):
    with fetch(PH_API + path, 60, missing=missing) as r:
        try:
            return json.loads(r.read().decode())
        except ValueError:
            die("Poly Haven sent an answer that is not JSON; try again in a minute")
        except (OSError, http.client.HTTPException) as e:
            die(f"the connection to Poly Haven dropped ({e}); run the command again")


def download(url, dest):
    """Fetch to a .part file and rename when complete, so a dropped download is never taken for a finished one."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists() and dest.stat().st_size > 0:
        return False
    part = dest.with_name(dest.name + ".part")
    try:
        with fetch(url, 300) as r, open(part, "wb") as f:
            shutil.copyfileobj(r, f)
            want = r.headers.get("Content-Length")
        if want and part.stat().st_size != int(want):
            die(f"download of {dest.name} stopped at {part.stat().st_size} of {want} bytes; run the command again")
        os.replace(part, dest)
    except (OSError, http.client.HTTPException) as e:
        die(f"download of {dest.name} failed ({e}); run the command again")
    finally:
        if part.exists():
            part.unlink()
    return True


def inside(base, rel):
    """A path under base for a name that came from the network; anything that climbs out is refused."""
    dest = (base / rel).resolve()
    if base.resolve() not in dest.parents:
        die(f"refusing to write outside {base}: {rel}")
    return dest


def polyhaven(a):
    if a.action == "list":
        q = f"/assets?t={a.type}" + (f"&c={urllib.parse.quote(a.category)}" if a.category else "")
        assets = ph_get(q)
        rows = []
        for aid, info in assets.items():
            blob = " ".join([aid, info.get("name", ""), *info.get("tags", []), *info.get("categories", [])]).lower()
            if a.query and not all(w in blob for w in a.query.lower().split()):
                continue
            rows.append({"id": aid, "name": info.get("name"), "categories": info.get("categories", [])[:5],
                         "downloads": info.get("download_count", 0)})
        rows.sort(key=lambda r: -r["downloads"])
        print(json.dumps(rows[: a.limit], indent=1))
        return
    if not re.fullmatch(r"[A-Za-z0-9_\-]{1,80}", a.id):
        die(f"not a Poly Haven asset id: {a.id} (ids look like studio_small_09; see `bh.py polyhaven list`)")
    if not re.fullmatch(r"\d{1,2}k", a.res):
        die(f"--res expects 1k, 2k, 4k or 8k, got {a.res}")
    unknown = f"Poly Haven has no asset called {a.id}; see `bh.py polyhaven list`"
    info = ph_get(f"/info/{a.id}", missing=unknown)
    if not isinstance(info, dict) or info.get("type") not in (0, 1, 2):
        die(unknown)
    files = ph_get(f"/files/{a.id}", missing=unknown)
    out = Path(a.out) / a.id
    kind = {0: "hdri", 1: "texture", 2: "model"}[info["type"]]
    fmt = a.format or {"hdri": "hdr", "model": "gltf", "texture": "blend"}[kind]
    if kind == "hdri":
        entry = files.get("hdri", {}).get(a.res, {}).get(fmt)
    else:
        entry = files.get(fmt, {}).get(a.res, {}).get(fmt)
    if not isinstance(entry, dict) or not entry.get("url"):
        die(f"{a.id}: no {fmt} at {a.res}; try --res 1k/2k/4k or --format (hdri: hdr/exr; models: gltf/blend/fbx)")
    main = inside(out, Path(entry["url"].split("?")[0]).name)
    download(entry["url"], main)
    for rel, inc in (entry.get("include") or {}).items():
        download(inc["url"], inside(out, rel))
    print(json.dumps({"id": a.id, "kind": kind, "file": str(main), "license": "CC0 (polyhaven.com/license)",
                      "includes": len(entry.get("include") or {})}))


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--version", action="version", version=f"bh {VERSION}")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("doctor")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=doctor)

    p = sub.add_parser("blender", help="run Blender with any arguments")
    p.add_argument("args", nargs=argparse.REMAINDER)
    p.set_defaults(fn=blender_passthrough)

    p = sub.add_parser("build", help="run a scene build script headless (factory settings)")
    p.add_argument("script")
    p.add_argument("--timeout", type=int, default=1800)
    p.add_argument("args", nargs=argparse.REMAINDER, help="-- arguments passed to the script")
    p.set_defaults(fn=build)

    p = sub.add_parser("stats")
    p.add_argument("blend")
    p.set_defaults(fn=stats)

    p = sub.add_parser("render")
    p.add_argument("blend")
    p.add_argument("--out", required=True, help="folder for frame_####.png")
    p.add_argument("--preview", action="store_true", help="50%% size, 16 samples unless set")
    p.add_argument("--engine", choices=["eevee", "cycles", "workbench"], default="eevee")
    p.add_argument("--res", help="WIDTHxHEIGHT")
    p.add_argument("--percent", type=int)
    p.add_argument("--samples", type=int)
    p.add_argument("--fps", type=int)
    p.add_argument("--frames", help="START-END")
    p.add_argument("--stills", help="e.g. 1,60,120")
    p.add_argument("--transparent", action="store_true")
    p.add_argument("--hide", help="object names left out of this render, e.g. Floor for a cutout")
    p.add_argument("--timeout", type=int, default=7200)
    p.set_defaults(fn=render)

    p = sub.add_parser("sheet", help="contact sheet of rendered frames")
    p.add_argument("dir")
    p.add_argument("--out")
    p.add_argument("--cols", type=int, default=4)
    p.add_argument("--rows", type=int, default=3)
    p.add_argument("--width", type=int, default=480)
    p.set_defaults(fn=sheet)

    p = sub.add_parser("encode", help="PNG frames to a clip HyperFrames can seek")
    p.add_argument("dir")
    p.add_argument("--out", required=True)
    p.add_argument("--fps", type=int, help="default: the rate the frames were rendered at, else 30")
    p.add_argument("--alpha", choices=["webm", "mov"], help="keep transparency")
    p.add_argument("--crf", type=int)
    p.add_argument("--timeout", type=int, default=3600)
    p.set_defaults(fn=encode)

    p = sub.add_parser("voices", help="dialog text file to per-line voices, one mixed voice.wav and timing.json")
    p.add_argument("dialog")
    p.add_argument("--out", required=True, help="folder for lines/, voice.wav, timing.json")
    p.add_argument("--voice", action="append", help="speaker=voice, repeatable (defaults dev=am_michael, buddy=bm_george)")
    p.add_argument("--gap", type=float, default=0.25, help="seconds between lines")
    p.add_argument("--lead", type=float, default=0.4, help="seconds before the first line")
    p.add_argument("--speed", type=float, default=1.0)
    p.add_argument("--fps", type=int, default=30, help="frame rate the scene will be built at")
    p.set_defaults(fn=voices)

    p = sub.add_parser("compose", help="timing.json + clip to a HyperFrames project (index.html) with captions and cards")
    p.add_argument("timing")
    p.add_argument("--clip", required=True)
    p.add_argument("--out", required=True, help="HyperFrames project folder")
    p.add_argument("--style", choices=["subtitle", "punch", "story"], default="subtitle")
    p.add_argument("--title")
    p.set_defaults(fn=compose)

    p = sub.add_parser("polyhaven", help="CC0 HDRIs, textures and models")
    p.add_argument("action", choices=["list", "get"])
    p.add_argument("id", nargs="?")
    p.add_argument("--type", choices=["hdris", "textures", "models"], default="hdris")
    p.add_argument("--category")
    p.add_argument("--query")
    p.add_argument("--limit", type=int, default=20)
    p.add_argument("--res", default="2k")
    p.add_argument("--format")
    p.add_argument("--out", default="assets")
    p.set_defaults(fn=polyhaven)

    a = ap.parse_args()
    if a.cmd == "polyhaven" and a.action == "get" and not a.id:
        die("polyhaven get needs an asset id (see polyhaven list)")
    if hasattr(signal, "SIGTERM"):  # a killed bh.py takes Blender with it instead of leaving it rendering
        signal.signal(signal.SIGTERM, lambda *_: sys.exit("bh: stopped"))
    try:
        a.fn(a)
    except KeyboardInterrupt:
        die("stopped")


if __name__ == "__main__":
    main()
