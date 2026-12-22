#!/usr/bin/env python3
################################################################################
#
#   CHANNEL 18 -- community bulletin board in the style of a Texscan MSI
#   SpectraGen 3 character generator. Sister channel to CHANNEL 38.
#
#   pygame (headless) -> /dev/fb0, evdev remote input. See screen.py for
#   the page layout and the render thread.
#
################################################################################

import argparse
import fcntl
import importlib
import os
import selectors
import signal
import subprocess
import sys
import textwrap
import time
import tomllib
from pathlib import Path

import evdev
from evdev import ecodes

os.environ.setdefault("SDL_VIDEODRIVER", "dummy")

import pygame  # noqa: E402

from crawl import RebelCrawl  # noqa: E402
from screen import (Display, GoHomeRequested, QuitRequested, RestartRequested,  # noqa: E402
                    Screen, SegmentSkip, ShutdownRequested, make_ui_font, WHITE, YELLOW, BLACK)

VERSION = '1.0'
EXIT_GOTO_HOME = 42

BASE_DIR = Path(__file__).resolve().parent
# Absolute: STRINGS launches apps with CWD=/ (see CH38's history).
CONFIG_PATH = BASE_DIR / 'config.toml'
SPLASH_SECONDS = 4.0
ABOUT_PLAYLIST_WRAP = 36    # ABOUT screen's playlist column, in characters
FRAME_W, FRAME_H = 720, 480

KDSETMODE = 0x4B3A
KD_TEXT = 0x00
KD_GRAPHICS = 0x01


def splitter_screen():
    """SPLITTER: on a Pi 5's second HDMI port, STRINGS sets SPLITTER_SCREEN
    to a JSON (path/width/height/bpp/stride) describing the shared-memory
    screen to draw into instead of /dev/fb0. None otherwise."""
    path = os.environ.get("SPLITTER_SCREEN")
    if not path:
        return None
    import json
    return json.loads(Path(path).read_text())


class FrameBuffer:
    """Direct writer for /dev/fb0 (copy of CH38's, plus write_rows() so
    the render thread can push just the bands that changed)."""

    def __init__(self, dev="/dev/fb0"):
        import mmap
        import numpy as np

        self._np = np
        split = splitter_screen()
        if split:
            dev = split["path"]
            self.width, self.height, self.bpp = split["width"], split["height"], split["bpp"]
        else:
            sys_dir = Path("/sys/class/graphics") / Path(dev).name
            self.width, self.height = (int(x) for x in (sys_dir / "virtual_size").read_text().split(","))
            self.bpp = int((sys_dir / "bits_per_pixel").read_text())
        self.stride = split["stride"] if split else int((sys_dir / "stride").read_text())
        self.bypp = self.bpp // 8
        size = self.stride * self.height
        self.fd = os.open(dev, os.O_RDWR)
        self.mm = mmap.mmap(self.fd, size, mmap.MAP_SHARED, mmap.PROT_WRITE | mmap.PROT_READ)
        if self.bpp not in (16, 32):
            raise RuntimeError(f"Unsupported framebuffer depth: {self.bpp}bpp")

        # SD framebuffers (composite 720x480, SPLITTER screens) are drawn
        # 1:1. HD ones (HIDEF 1920x1080, QUAD 1024x768) have square
        # pixels: the app draws on an SD-pixel canvas 480 rows tall and as
        # wide as the screen's shape needs (960 for 16:9, 720 for 4:3),
        # scaled up nearest-neighbor -- the same 2x / 2.25x the pillarboxed
        # SD apps use on HIDEF, so the page looks the same, with CH18's
        # stripes running out to the edges. Never stretched.
        self.fb_w, self.fb_h = self.width, self.height
        self.row_bytes = self.fb_w * self.bypp
        self.scaled = self.fb_h > 576
        if self.scaled:
            self.height = FRAME_H
            self.width = round(FRAME_H * self.fb_w / self.fb_h * 9 / 8)
            self._ymap = (np.arange(self.fb_h) * self.height) // self.fb_h
            self._xmap = (np.arange(self.fb_w) * self.width) // self.fb_w
        self.can_move_rows = not self.scaled

    def _fb_rows(self, y0, y1):
        """Canvas rows y0..y1 -> framebuffer rows (and the canvas row
        each one shows)."""
        np = self._np
        if not self.scaled:
            return y0, y1, None
        f0, f1 = np.searchsorted(self._ymap, [y0, y1])
        return int(f0), int(f1), self._ymap[f0:f1]

    def _pack(self, arr):
        """(rows, cols, RGB) -> (rows, cols) of framebuffer pixel words."""
        np = self._np
        if self.bpp == 16:
            r = arr[:, :, 0].astype(np.uint16) >> 3
            g = arr[:, :, 1].astype(np.uint16) >> 2
            b = arr[:, :, 2].astype(np.uint16) >> 3
            return ((r << 11) | (g << 5) | b).astype("<u2")
        r = arr[:, :, 0].astype(np.uint32)
        g = arr[:, :, 1].astype(np.uint32)
        b = arr[:, :, 2].astype(np.uint32)
        return ((r << 16) | (g << 8) | b).astype("<u4")

    def _put(self, f0, f1, raw):
        if self.stride == self.row_bytes:
            self.mm.seek(f0 * self.stride)
            self.mm.write(raw)
        else:
            for i, y in enumerate(range(f0, f1)):
                self.mm.seek(y * self.stride)
                self.mm.write(raw[i * self.row_bytes:(i + 1) * self.row_bytes])

    def write_rows(self, surface, y0, y1):
        y0, y1 = max(0, y0), min(self.height, y1)
        if y1 <= y0:
            return
        f0, f1, rows = self._fb_rows(y0, y1)
        if f1 <= f0:
            return
        arr = pygame.surfarray.pixels3d(surface).transpose(1, 0, 2)[y0:y1]
        words = self._pack(arr)
        del arr
        if rows is not None:
            # pack at canvas size, then scale up (much cheaper than
            # scaling the RGB first)
            words = words[rows - y0][:, self._xmap]
        self._put(f0, f1, words.tobytes())

    def fill_rows(self, y0, y1, rgb):
        """Fill whole rows with one color, straight into memory."""
        np = self._np
        y0, y1 = max(0, y0), min(self.height, y1)
        if y1 <= y0:
            return
        f0, f1, _ = self._fb_rows(y0, y1)
        r, g, b = rgb
        if self.bpp == 16:
            px = np.array([((r >> 3) << 11) | ((g >> 2) << 5) | (b >> 3)], dtype='<u2').tobytes()
        else:
            px = bytes((b, g, r, 0))
        row = px * self.fb_w + bytes(self.stride - self.row_bytes)
        self.mm.seek(f0 * self.stride)
        self.mm.write(row * (f1 - f0))

    def move_rows(self, src_y, dst_y, n):
        """Move n framebuffer rows from src_y to dst_y in place (scrolling
        without re-sending pixels). Unscaled framebuffers only."""
        if n > 0 and not self.scaled:
            self.mm.move(dst_y * self.stride, src_y * self.stride, n * self.stride)

    def write_surface(self, surface):
        self.write_rows(surface, 0, self.height)

    def close(self):
        self.mm.close()
        os.close(self.fd)


def find_keyboard_devices():
    devices = []
    only = os.environ.get("STRINGS_INPUT")
    for path in evdev.list_devices():
        dev = evdev.InputDevice(path)
        if only:
            if dev.name == only:
                try:
                    dev.grab()
                except OSError:
                    pass
                devices.append(dev)
            continue
        if dev.capabilities().get(ecodes.EV_KEY):
            devices.append(dev)
    if not devices:
        print("No keyboard input device found -- running headless/unattended.", file=sys.stderr)
    return devices


def show_splash(fb):
    """Placeholder splash: the channel name in large VCR type, version
    underneath, on black."""
    canvas = pygame.Surface((fb.width, fb.height))
    canvas.fill(BLACK)
    big = make_ui_font(BASE_DIR, 6, 60)
    small = make_ui_font(BASE_DIR, 3, 30)
    for text, f, color, y in (("CHANNEL 18", big, WHITE, fb.height // 2 - 60),
                              (f"VERSION {VERSION}", small, YELLOW, fb.height // 2 + 30)):
        x = (fb.width - f.width(text)) // 2
        f.draw(canvas, ((c, color) for c in text), x, y)
    fb.write_surface(canvas)
    time.sleep(SPLASH_SECONDS)


################################################################################
#   Segments + playlist (config.toml)
################################################################################

def load_config():
    with open(CONFIG_PATH, 'rb') as f:
        return tomllib.load(f)


def instantiate_segments(config, d):
    segments = {}
    for key, init in config['segments'].items():
        mod_name = init['module'].removesuffix('.py')
        module = importlib.import_module('segments.' + mod_name)
        segments[key] = module.Segment(d, init)
    return segments


def parse_seg_key_and_fmt(seg):
    if isinstance(seg, list):
        return seg[0], (seg[1] if len(seg) > 1 else {})
    return seg, {}


def about_rows(config):
    """ABOUT screen contents: typing speed, clock format, what the crawl
    carries, and the playlist (wrapped only between segment names)."""
    disp = config['display']
    rows = [
        ("SPEED", f"{disp.get('cps', 50)} CPS"),
        ("CLOCK", "24 HR" if disp.get('24hr_time', False) else "12 HR"),
        ("CRAWL", "REBEL RESULTS"),
    ]
    names = [parse_seg_key_and_fmt(seg)[0].upper().replace('_', ' ') for seg in config['playlist']['order']]
    for i, line in enumerate(textwrap.wrap(', '.join(n.replace(' ', '\u00a0') for n in names),
                                           ABOUT_PLAYLIST_WRAP)):
        rows.append(("PLAYLIST" if i == 0 else "", line.replace('\u00a0', ' ')))
    return rows


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('-f', '--fast', action='store_true')
    args = parser.parse_args()

    quit_flag = [False]
    def handle_signal(signum, frame):
        quit_flag[0] = True
    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    # The render thread shares Python's GIL with segments that fetch and
    # parse feeds; a short switch interval keeps it from waiting behind
    # their pure-Python work (default 5 ms -> missed 1/60 s crawl steps).
    sys.setswitchinterval(0.0005)

    pygame.display.init()
    pygame.font.init()
    pygame.display.set_mode((FRAME_W, FRAME_H))

    fb = FrameBuffer()
    selector = selectors.DefaultSelector()
    for dev in find_keyboard_devices():
        selector.register(dev, selectors.EVENT_READ)

    tty_fd = None
    console_graphics_mode = False
    try:
        tty_fd = os.open("/dev/tty", os.O_RDWR)
        fcntl.ioctl(tty_fd, KDSETMODE, KD_GRAPHICS)
        console_graphics_mode = True
    except OSError as exc:
        print(f"Console graphics mode not available: {exc}", file=sys.stderr)

    exit_code = 0
    power_action = None
    screen = None
    try:
        show_splash(fb)
        config = load_config()
        settings = dict(config['display'])
        if args.fast:
            settings.update(cps=1000, beat_seconds=0.1)
        screen = Screen(fb, BASE_DIR)
        d = Display(settings, screen, selector, quit_flag)
        d.set_about(f"CHANNEL 18 {VERSION}", about_rows(config))
        screen.crawl_source = RebelCrawl(d).next_item
        screen.start()
        segments = instantiate_segments(config, d)
        order = config['playlist']['order']
        page_hold = config['playlist'].get('page_hold', 5)

        # Index-based so the remote's Left/Right can step through the
        # playlist both ways (Python's % wraps negative indexes).
        i = 0
        while True:
            seg_key, seg_fmt = parse_seg_key_and_fmt(order[i % len(order)])
            d.start_segment()
            try:
                try:
                    segments[seg_key].show(seg_fmt)
                except Exception as exc:     # one broken segment mustn't stop the channel
                    print(f"Segment {seg_key!r} failed: {exc!r}", file=sys.stderr)
                d.end_page()
                d.sleep(page_hold)
            except SegmentSkip as skip:
                i += skip.delta
                continue
            i += 1
    except (QuitRequested, KeyboardInterrupt):
        pass
    except GoHomeRequested:
        exit_code = EXIT_GOTO_HOME
    except ShutdownRequested:
        power_action = "-h"
    except RestartRequested:
        power_action = "-r"
    finally:
        if screen:
            screen.stop()
        if console_graphics_mode:
            fcntl.ioctl(tty_fd, KDSETMODE, KD_TEXT)
            os.write(tty_fd, b"\033[2J\033[H")
        if tty_fd is not None:
            os.close(tty_fd)
        fb.close()
        pygame.quit()
    if power_action:
        subprocess.run(["sudo", "shutdown", power_action, "now"])
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
