#!/usr/bin/env python3
"""SonicVolt episode builder.

Reads shotlist.json plus the clip and voice files it points to and renders one
finished MP4: every clip's own audio is dropped, each voice line is placed at
its time, the clips are joined in shot order with a short fade, and the mix is
normalised for publishing.

Usage:
    python3 scripts/build_episode.py                    # shotlist.json -> episode.mp4
    python3 scripts/build_episode.py --strict           # fail if any clip is missing
    python3 scripts/build_episode.py --out cut.mp4
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile


def run(cmd):
    p = subprocess.run(cmd, capture_output=True, text=True)
    if p.returncode != 0:
        sys.stderr.write("command failed: %s\n%s\n" % (" ".join(cmd), (p.stderr or "")[-4000:]))
        raise SystemExit(1)
    return p


def duration_of(path):
    """Clip length in seconds, with ffprobe or, when the runner lacks ffprobe, ffmpeg's banner."""
    try:
        p = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],
            capture_output=True, text=True)
        if p.returncode == 0:
            try:
                return float(p.stdout.strip())
            except ValueError:
                pass
    except OSError:
        pass  # ffprobe not installed on this machine
    q = subprocess.run(["ffmpeg", "-hide_banner", "-i", path], capture_output=True, text=True)
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", q.stderr or "")
    if m:
        return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--shotlist", default="shotlist.json")
    ap.add_argument("--out", default="episode.mp4")
    ap.add_argument("--strict", action="store_true", help="stop when a clip listed in the shotlist is missing")
    ap.add_argument("--keep-temp", action="store_true")
    args = ap.parse_args()

    with open(args.shotlist, encoding="utf-8") as fh:
        spec = json.load(fh)

    fps = int(spec.get("fps", 24))
    width = int(spec.get("width", 1280))
    height = int(spec.get("height", 720))
    fade = float(spec.get("transition", {}).get("seconds", 0.12))
    shots = spec.get("shots", [])
    if not shots:
        raise SystemExit("shotlist has no shots")

    included, missing = [], []
    for shot in shots:
        clip = shot.get("clip")
        if clip and os.path.exists(clip):
            included.append(shot)
        else:
            missing.append((shot.get("id"), clip))

    if missing:
        print("warning: %d shot(s) skipped, clip file not found:" % len(missing))
        for sid, clip in missing:
            print("  shot %s -> %s" % (sid, clip))
        if args.strict:
            raise SystemExit("strict mode: missing clip files")
    if not included:
        raise SystemExit("nothing to build: none of the clips in the shotlist exist")

    tmp = tempfile.mkdtemp(prefix="sv-episode-")
    try:
        # 1. Normalise every clip to the same size/fps, trim to its length, mute it, add fades.
        parts = []
        for idx, shot in enumerate(included):
            dur = float(shot["duration"])
            src = shot["clip"]
            src_dur = duration_of(src) or dur
            pad = max(0.0, dur - src_dur) + 0.05
            vf = (
                "scale=%d:%d:force_original_aspect_ratio=decrease,"
                "pad=%d:%d:(ow-iw)/2:(oh-ih)/2:color=black,setsar=1,"
                "fps=%d,tpad=stop_mode=clone:stop_duration=%.3f,"
                "trim=duration=%.3f,setpts=PTS-STARTPTS" % (width, height, width, height, fps, pad, dur)
            )
            if fade > 0:
                vf += ",fade=t=in:st=0:d=%.3f" % fade
                if dur > 2 * fade:
                    vf += ",fade=t=out:st=%.3f:d=%.3f" % (dur - fade, fade)
            out = os.path.join(tmp, "part%03d.mp4" % idx)
            run(["ffmpeg", "-y", "-v", "error", "-i", src, "-an", "-vf", vf, "-t", "%.3f" % dur,
                 "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
                 "-r", str(fps), out])
            parts.append(out)

        # 2. Join them in shot order.
        concat_list = os.path.join(tmp, "concat.txt")
        with open(concat_list, "w") as fh:
            for part in parts:
                fh.write("file '%s'\n" % part)
        video = os.path.join(tmp, "video.mp4")
        run(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", concat_list,
             "-c", "copy", video])

        total = sum(float(shot["duration"]) for shot in included)

        # 3. Build the voice track on the global timeline.
        placed, offset = [], 0.0
        for shot in included:
            for line in shot.get("lines", []):
                path = line.get("file")
                if not path or not os.path.exists(path):
                    print("warning: shot %s voice file missing: %s" % (shot.get("id"), path))
                    continue
                placed.append((path, offset + float(line.get("at", 0.0)), line.get("text", "")))
            offset += float(shot["duration"])

        audio = os.path.join(tmp, "mix.wav")
        if placed:
            cmd = ["ffmpeg", "-y", "-v", "error"]
            for path, _, _ in placed:
                cmd += ["-i", path]
            chain = []
            for i, (_, at, _) in enumerate(placed):
                chain.append("[%d:a]aresample=48000,adelay=%d:all=1[a%d]" % (i, int(round(at * 1000)), i))
            chain.append("%samix=inputs=%d:normalize=0:dropout_transition=0[mixed]"
                         % ("".join("[a%d]" % i for i in range(len(placed))), len(placed)))
            chain.append("[mixed]apad,atrim=0:%.3f,loudnorm=I=-16:TP=-1.5:LRA=11[aout]" % total)
            cmd += ["-filter_complex", ";".join(chain), "-map", "[aout]", "-ac", "2", "-ar", "48000", audio]
            run(cmd)
        else:
            run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
                 "-t", "%.3f" % total, audio])

        # 4. Mux.
        run(["ffmpeg", "-y", "-v", "error", "-i", video, "-i", audio,
             "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
             "-shortest", "-movflags", "+faststart", args.out])

        print("built %s: %.2f s, %d/%d shots, %d voice line(s)"
              % (args.out, total, len(included), len(shots), len(placed)))
        if missing:
            print("skipped shots: %s" % ", ".join(str(m[0]) for m in missing))
    finally:
        if args.keep_temp:
            print("temp kept at %s" % tmp)
        else:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
