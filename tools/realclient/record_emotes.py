"""
Records every emoticon the game draws over a character (not a test):

    .venv/bin/python tools/realclient/record_emotes.py [classic|fish]

All emoticons share the classic bite's white speech bubble; only the icon
inside differs (11 = the fishing bite). One hidden client shows emoticon
0..12 in turn over its own head (testrig ui emoticon=N) at three camera
distances, and the upper middle of the window is captured every ~60 ms.
Frames go to ~/.local/share/fishbot-realclient/explore/<stamp>-emotes/
as e<N>_z<zoom>_<i>.png (250x300 crop, the bot's classic bite area).
"""

import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(HERE)), "src"))

from display import HiddenDisplay, assert_hidden  # noqa: E402
from rig import RigSession  # noqa: E402

EMOTES = list(range(0, 13))
ZOOMS = (1.0, 1.3, 0.7)


def main():
    instance = sys.argv[1] if len(sys.argv) > 1 else "classic"
    out = os.path.expanduser(f"~/.local/share/fishbot-realclient/explore/{time.strftime('%Y%m%d_%H%M%S')}-emotes-{instance}")
    os.makedirs(out, exist_ok=True)
    import cv2
    import numpy as np
    from platforms import x11
    with HiddenDisplay() as disp:
        disp.activate()
        rig = RigSession(instance, disp)
        sc = {"restart_on_crash": 0, "clients": [{"account": "admin", "ui": {"area_map": "closed"}}]}
        if instance == "fish":
            sc["server"] = {"fish_event": False}
        rig.up(sc)
        assert_hidden()
        c = rig.clients["admin"]
        rig.close_area_map("admin")
        zoom_now = 1.0
        for zoom in ZOOMS:
            rig.ui(["admin"], zoom=zoom / zoom_now)
            zoom_now = zoom
            time.sleep(2.0)
            for n in EMOTES:
                rig.ui(["admin"], emoticon=n)
                t0 = time.time()
                i = 0
                while time.time() - t0 < 2.5:
                    img = x11.render_window(c.window, 800, 600)
                    if img is not None:
                        bgr = np.ascontiguousarray(img[:300, 275:525, :3])
                        cv2.imwrite(os.path.join(out, f"e{n:02d}_z{zoom:.1f}_{i:02d}.png"), bgr)
                        i += 1
                    time.sleep(0.06)
                time.sleep(1.0)
        print("frames in", out)
        rig.finish()
        rig.close()


if __name__ == "__main__":
    main()
