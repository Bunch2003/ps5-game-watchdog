"""Make the template for an event by drawing boxes on a frame of your game.

Live:        python make_template.py kill
             A preview opens. Press SPACE to freeze when the popup is on screen
             (S saves the frame to snapshots/ for later, Q quits).
From image:  python make_template.py kill --image snapshots/frame_123.png
Per game:    python make_template.py kill --game Fortnite
             (the event then only runs while PSN says you're playing Fortnite)

Then:
  1. Draw a box around the part of the popup that ALWAYS looks the same
     (an icon or a fixed word, not a player name). Press ENTER.
  2. Draw the wider area where the popup can appear and press ENTER,
     or just press ENTER to use an area around your first box.
The template is saved to templates/<event>.png and config.json is updated.
"""
import argparse
import json
import time
from pathlib import Path

import cv2

from watchdog import HERE, load_config, make_source, normalize


def grab_live(cfg, width):
    source = make_source(cfg)
    snap_dir = HERE / "snapshots"
    print("Waiting for video... SPACE = freeze, S = save snapshot, Q = quit")
    while True:
        frame = source.read()
        if frame is None:
            time.sleep(0.5)
            continue
        frame = normalize(frame, width)
        preview = cv2.resize(frame, (frame.shape[1] // 2, frame.shape[0] // 2))
        cv2.imshow("preview (SPACE freeze / S save / Q quit)", preview)
        key = cv2.waitKey(30) & 0xFF
        if key == ord(" "):
            cv2.destroyAllWindows()
            return frame
        if key == ord("s"):
            snap_dir.mkdir(exist_ok=True)
            path = snap_dir / f"frame_{int(time.time())}.png"
            cv2.imwrite(str(path), frame)
            print("saved", path)
        if key == ord("q"):
            cv2.destroyAllWindows()
            return None


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("event", help="event name, e.g. kill")
    ap.add_argument("--image", help="use a saved frame instead of the live video")
    ap.add_argument("--config", default=str(HERE / "config.json"))
    ap.add_argument("--game", help="only watch for this event while playing this game, e.g. Fortnite")
    args = ap.parse_args()

    cfg = load_config(args.config)
    width = int(cfg.get("frame_width", 1280))

    if args.image:
        frame = cv2.imread(args.image)
        if frame is None:
            raise SystemExit(f"Couldn't open {args.image}")
        frame = normalize(frame, width)
    else:
        frame = grab_live(cfg, width)
        if frame is None:
            return

    tx, ty, tw, th = cv2.selectROI("1) Box the part that always looks the same, then ENTER", frame, False)
    cv2.destroyAllWindows()
    if tw == 0 or th == 0:
        raise SystemExit("No box drawn, nothing saved.")

    sx, sy, sw, sh = cv2.selectROI("2) Box the area it can appear in, or just ENTER", frame, False)
    cv2.destroyAllWindows()
    H, W = frame.shape[:2]
    if sw == 0 or sh == 0:  # default: the template box plus room to move around
        sx, sy = max(0, tx - tw // 2), max(0, ty - th)
        sw, sh = min(W - sx, tw * 2), min(H - sy, th * 3)

    templates = HERE / "templates"
    templates.mkdir(exist_ok=True)
    tpl_rel = f"templates/{args.event}.png"
    cv2.imwrite(str(HERE / tpl_rel), frame[ty:ty + th, tx:tx + tw])

    roi = [round(sx / W, 4), round(sy / H, 4), round(sw / W, 4), round(sh / H, 4)]
    events = cfg.setdefault("events", [])
    ev = next((e for e in events if e["name"] == args.event), None)
    if ev is None:
        ev = {"name": args.event, "threshold": 0.8, "cooldown_s": 3, "urls": [], "method": "GET"}
        events.append(ev)
    ev["template"], ev["roi"] = tpl_rel, roi
    if args.game:
        ev["games"] = [args.game]
    with open(args.config, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)
    print(f"Saved {tpl_rel} and updated config.json (roi {roi}).")


if __name__ == "__main__":
    main()
