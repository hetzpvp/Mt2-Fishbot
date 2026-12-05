"""
Cuts the emoticon references of assets/fishing/classic_emotes/ out of a
record_emotes.py recording (not a test):

    .venv/bin/python tools/realclient/build_emote_refs.py <recording dir>

For each emoticon (e<N>_z1.0_*.png) the bubble is found as the white disc
above the character, and a few frames of the shown icon (after the pop-in
animation) are saved, the disc's square crop at 32 px, as e<NN>_<k>.png.
11 is the fishing bite; the others are what must not count as one.
"""

import glob
import os
import sys

import cv2
import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "src"))

from bite_bubble import locate_disc, EMOTE_REF_SIZE  # noqa: E402

OUT = os.path.join(ROOT, "assets", "fishing", "classic_emotes")
PICK = (4, 7, 10, 13)           # frame numbers: the icon shown fully, before it fades (~0.3-0.9 s in)


def main():
    src = sys.argv[1]
    os.makedirs(OUT, exist_ok=True)
    for old in glob.glob(os.path.join(OUT, "e*.png")):
        os.remove(old)
    # The character stands still for the whole recording: the bubble is in
    # the same place for every emoticon. Found where the disc shows clearly
    # (a big heart or the cloud cover most of it), used for all.
    found = []
    for path in sorted(glob.glob(os.path.join(src, "e*_z1.0_*.png"))):
        if int(os.path.basename(path).rsplit("_", 1)[1][:2]) not in PICK:
            continue
        img = cv2.imread(path)
        h, w = img.shape[:2]
        disc = locate_disc(img, w // 2, int(h * 0.7), 30)
        if disc is not None:
            found.append(disc)
    cx, cy, d = (float(np.median([f[i] for f in found])) for i in range(3))
    cx, cy = int(round(cx)), int(round(cy))
    print(f"bubble at ({cx},{cy}), {d:.1f} px across (from {len(found)} frames)")
    for n in range(0, 12):
        frames = sorted(glob.glob(os.path.join(src, f"e{n:02d}_z1.0_*.png")))
        saved = 0
        for i in PICK:
            if i >= len(frames):
                continue
            img = cv2.imread(frames[i])
            crop = _square(img, cx, cy, d)
            if crop is None:
                continue
            cv2.imwrite(os.path.join(OUT, f"e{n:02d}_{saved}.png"),
                        cv2.resize(crop, (EMOTE_REF_SIZE, EMOTE_REF_SIZE), interpolation=cv2.INTER_AREA))
            saved += 1
        print(f"e{n}: {saved} references")


def _square(img, cx, cy, d):
    r = int(round(d / 2))
    x0, y0, x1, y1 = cx - r, cy - r, cx + r, cy + r
    if x0 < 0 or y0 < 0 or x1 > img.shape[1] or y1 > img.shape[0]:
        return None
    return img[y0:y1, x0:x1]


if __name__ == "__main__":
    main()
