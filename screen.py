################################################################################
#
#   CHANNEL 18 -- screen.py
#
#   Texscan MSI SpectraGen 3 style community bulletin board page:
#
#     red stripe         TITLE  (one large line, cut at 19 characters)
#     olive stripe       DATE / TIME (body size, always up, with seconds)
#     blue stripe        BODY   (8 lines, types on, smooth 1 px scroll)
#     green stripe       CRAWL  (2 px per field, next char types on)
#
#   Font: Pixel Operator Mono at whole-pixel heights (see SCALE_*).
#
#   Two halves:
#     Screen   -- background render thread. Owns the framebuffer and
#                 redraws only the bands that changed, twice per 480i frame.
#     Display  -- the segment-facing API (print/newline/set_color/...),
#                 same method names CH38's segments already call. Runs in
#                 the main thread and only edits Screen's state under its
#                 lock, so the clock and crawl keep moving while a
#                 segment types, pauses or waits on the network.
#
#   The layout is a 720x480 4:3 page. On a wider framebuffer the page is
#   centered (never stretched) and only the colored stripes run out to
#   the edges.
#
################################################################################

import fcntl
import re
import struct
import threading
import time
import datetime as dt

import pygame
from evdev import ecodes

# --- Page layout (720x480 4:3 page) -------------------------------------
# Pixel-placed by the user in Photoshop, 2026-12-18
# (Desktop/CH18/CH18_layout2_screenshot.png is the reference). Text area
# x 72..648 = SMPTE title safe (80%) width.
PAGE_W, PAGE_H = 720, 480
ROW_PITCH = 30
COLS = 32
LEFT = 72                        # text area x: 72 .. 648 (32 cols x 18 px)
RIGHT = LEFT + COLS * 18

TITLE_TOP = 41                   # top of the 60 px title cell  (caps y 50..84)
CLOCK_TOP = 91                   # date/time draw y             (caps y 103..123)
BODY_TOP = 147                   # top of body row 1's cell     (caps from y 148)
CRAWL_TOP = 390                  # top of the 60 px crawl cell  (caps y 399..426)

TITLE_BAND = (0, 95)             # red    (y0, y1)
CLOCK_BAND = (95, 132)           # olive
BODY_BAND = (132, 395)           # blue
CRAWL_BAND = (395, 480)          # green
BODY_HEADROOM = 15               # scrolling body text clipped at y 132+15 = 147
CRAWL_WRITE = (395, 440)         # rows the crawl's glyphs can touch (caps 399..426)
BODY_ROWS = 8

RED = (128, 0, 0)
OLIVE = (128, 128, 0)
BLUE = (0, 0, 128)
GREEN = (0, 128, 0)
WHITE = (255, 255, 255)
YELLOW = (255, 255, 0)
BLACK = (0, 0, 0)

# Page text: Pixel Operator Mono (trial 2026-12-22, user: closer to the
# Texscan MSI font than VCR OSD). A 5x9-cap pixel font on an 8 px advance,
# 1600 units/em at 100 units per pixel, so freetype size 16*k gives k
# screen rows per font pixel (whole, so interlace stays clean). Pitches
# keep the 1.0 layout's grid; the horizontal size is solved to fit the
# pitch (crawl lands on exactly 3x; body/clock 2.25x, title 3.75x).
# Dialogs, ABOUT and the splash stay on VCR OSD Mono (UI_FONT_FILE).
FONT_FILE = 'PixelOperatorMono.ttf'
FONT_PX = 16        # freetype size for 1 screen row per font pixel
UI_FONT_FILE = 'VCR_OSD_MONO_1.001.ttf'
SCALE_TITLE = 4     # caps 36 px tall, pitch 30
SCALE_CRAWL = 3     # caps 27 px, pitch 24
SCALE_BODY = 2      # caps 18 px, pitch 18 (the 32-column grid)
SCALE_CLOCK = 2     # date/time: body size
PITCH_TITLE = 30
PITCH_CRAWL = 24
PITCH_BODY = 18
PITCH_CLOCK = 18

# Segments speak ANSI SGR codes. CH18 is white text with yellow as the
# one highlight color: yellow (33) is yellow, every other code is white.
# Each segment picks its highlights explicitly (e.g. RSS headlines white,
# '-- source' attribution yellow).
_ANSI_RE = re.compile(r'\033\[(\d+)m')
def ansi_to_rgb(code):
    return YELLOW if code == 33 else WHITE

FBIO_WAITFORVSYNC = 0x40044620
SCROLL_PX_PER_FRAME = 1
CRAWL_PX_PER_FRAME = 2.5         # per field: 150 px/s on 480i (2 and 3 px
                                 # on alternate fields = 5 px every frame)
FIELD_SECONDS = 1001 / 60000     # one NTSC field (59.94 Hz)
CRAWL_GAP = ' ... '              # between crawl items (scores, topics)
PAGE_START_PAUSE = 0.5           # 15 frames on 480i
BLINK_SECONDS = 16 * 1001 / 30000  # blink attribute: 16 frames on, 16 off (CGA rate)


class QuitRequested(BaseException):
    pass

class GoHomeRequested(BaseException):
    pass

class SegmentSkip(BaseException):
    def __init__(self, delta):
        super().__init__(delta)
        self.delta = delta


class ShutdownRequested(BaseException):
    """YES in the Power-button dialog."""


class RestartRequested(BaseException):
    """RESTART in the Power-button dialog."""


################################################################################
#   ABOUT screen + Power dialog -- the fleet-wide layout, copied from CH38
#   (no-shared-library convention). BACK toggles ABOUT; Power opens the
#   NO / YES / RESTART dialog.
################################################################################

ORANGE = (0xFF, 0xA5, 0x00)
POWER_OPTIONS = ["NO", "YES", "RESTART"]
MOUSE_MOVE_THRESHOLD = 12        # air-mouse REL units per direction press
ABOUT_MARGIN_Y = 48
ABOUT_LINE_GAP = 8
ABOUT_COLUMN_GAP = 16
LOGO_X_STRETCH = 720 / 640       # square-pixel logo on 720x480's narrow pixels
LOGO_FILE = 'metalshop-logo.png'


def load_about_logo(base_dir):
    from pathlib import Path
    import sys
    try:
        img = pygame.image.load(str(Path(base_dir) / LOGO_FILE)).convert_alpha()
    except (pygame.error, OSError) as exc:
        print(f"Logo load failed: {exc}", file=sys.stderr)
        return None
    w, h = img.get_size()
    return pygame.transform.smoothscale(img, (round(w * LOGO_X_STRETCH), h))


def draw_about_screen(canvas, title_font, body_font, logo, title, rows):
    """`rows` is a list of (label, value) -- labels right-aligned in an
    orange column, values left-aligned in white beside them, the block
    centered between the title and the logo. An empty label continues
    the previous row's value column."""
    frame_w, frame_h = canvas.get_size()
    canvas.fill(BLACK)
    title_surf = title_font.render(title, True, ORANGE)
    canvas.blit(title_surf, ((frame_w - title_surf.get_width()) // 2, ABOUT_MARGIN_Y))
    top = ABOUT_MARGIN_Y + title_surf.get_height()
    bottom = frame_h - ABOUT_MARGIN_Y
    if logo is not None:
        bottom -= logo.get_height()
        canvas.blit(logo, ((frame_w - logo.get_width()) // 2, bottom))
    if not rows:
        return
    label_surfs = [body_font.render(label, True, ORANGE) if label else None for label, _ in rows]
    value_surfs = [body_font.render(str(value), True, WHITE) for _, value in rows]
    label_w = max((l.get_width() for l in label_surfs if l), default=0)
    value_w = max(v.get_width() for v in value_surfs)
    line_h = body_font.get_linesize() + ABOUT_LINE_GAP
    x0 = (frame_w - (label_w + ABOUT_COLUMN_GAP + value_w)) // 2
    y = top + (bottom - top - line_h * len(rows)) // 2
    for label_surf, value_surf in zip(label_surfs, value_surfs):
        if label_surf:
            canvas.blit(label_surf, (x0 + label_w - label_surf.get_width(), y))
        canvas.blit(value_surf, (x0 + label_w + ABOUT_COLUMN_GAP, y))
        y += line_h


def _rel_to_keycode(axis, accum):
    """Air-mouse movement -> the D-pad key keyboard mode would send."""
    if axis == "x":
        return ecodes.KEY_RIGHT if accum > 0 else ecodes.KEY_LEFT
    return ecodes.KEY_DOWN if accum > 0 else ecodes.KEY_UP


################################################################################
#   Glyphs
################################################################################

class GlyphFont:
    """Mono (no anti-aliasing), monospaced glyphs on a fixed pitch,
    faux-bolded, with a 1 px black outline. Cached per (char, color).

    size_y is the font's vertical size; the horizontal size is solved so
    one advance == pitch (pygame.freetype rasterizes non-square sizes
    directly -- no bitmap stretching). Glyphs sit in a cell `cell_h` tall
    with the cap height centered."""

    def __init__(self, path, size_y, pitch, bold_px, cell_h):
        import pygame.freetype
        if not pygame.freetype.get_init():
            pygame.freetype.init()
        ft = pygame.freetype.Font(str(path))
        ft.antialiased = False
        ft.origin = True
        ft.pad = False
        natural = ft.get_metrics('M', size=size_y)[0][4]
        self.size = (size_y * pitch / natural, size_y)
        self.ft = ft
        self.pitch = pitch
        self.bold = bold_px
        self.height = cell_h
        cap = ft.get_rect('H', size=self.size).height
        self.baseline = (cell_h + cap) // 2 - 1
        self.cache = {}

    def advance(self, ch):
        return self.pitch

    def width(self, text):
        return len(text) * self.pitch

    def glyph(self, ch, color):
        key = (ch, color)
        s = self.cache.get(key)
        if s is not None:
            return s
        w = self.pitch * 2 + self.bold
        h = self.height * 2
        g = pygame.Surface((w, h), pygame.SRCALPHA)
        m = pygame.Surface((w, h), pygame.SRCALPHA)
        for k in range(self.bold + 1):
            self.ft.render_to(g, (k, self.baseline), ch, color, size=self.size)
            self.ft.render_to(m, (k, self.baseline), ch, BLACK, size=self.size)
        s = pygame.Surface((w + 2, h + 2), pygame.SRCALPHA)
        for dx in (0, 1, 2):
            for dy in (0, 1, 2):
                if dx != 1 or dy != 1:
                    s.blit(m, (dx, dy))
        s.blit(g, (1, 1))
        self.cache[key] = s
        return s

    def draw(self, surf, text_colors, x, y):
        """text_colors: iterable of (char, rgb). Draws with the cell's
        top-left at (x, y); returns the x after the last char."""
        for ch, color in text_colors:
            if ch != ' ':
                surf.blit(self.glyph(ch, color), (x - 1, y - 1))
            x += self.advance(ch)
        return x


################################################################################
#   Screen -- render thread
################################################################################

def make_font(font_dir, k, pitch, cell_h):
    from pathlib import Path
    return GlyphFont(Path(font_dir) / FONT_FILE, FONT_PX * k, pitch, 0, cell_h)


def make_ui_font(font_dir, k, cell_h):
    """VCR OSD Mono (5x7 in a 6x9 cell, 200 units per pixel) at k screen
    px per font px -- the splash's look from 1.0."""
    from pathlib import Path
    return GlyphFont(Path(font_dir) / UI_FONT_FILE, 10.24 * k, 6 * k, 0, cell_h)


class Screen:

    def __init__(self, fb, font_dir, crawl_source=None):
        self.fb = fb
        self.font_dir = font_dir
        self.norm = make_font(font_dir, SCALE_BODY, PITCH_BODY, ROW_PITCH)
        self.large = make_font(font_dir, SCALE_TITLE, PITCH_TITLE, 2 * ROW_PITCH)
        self.crawl_font = make_font(font_dir, SCALE_CRAWL, PITCH_CRAWL, 2 * ROW_PITCH)
        self.clock_font = make_font(font_dir, SCALE_CLOCK, PITCH_CLOCK, 52)   # cell 52: CLOCK_TOP offsets were measured with it
        import os
        self.safe_overlay = os.environ.get('CH18_SAFE') == '1'
        self._profile = ({'start': time.monotonic(), 'last': None, 'gaps': [], 'durs': []}
                         if os.environ.get('CH18_PROFILE') == '1' else None)

        # Page sits centered on whatever the framebuffer is.
        self.x0 = max(0, (fb.width - PAGE_W) // 2)
        self.y0 = max(0, (fb.height - PAGE_H) // 2)
        self.canvas = pygame.Surface((fb.width, fb.height))

        self.lock = threading.Lock()
        self.dirty = {'title', 'clock', 'body', 'crawl', 'bg'}

        # Title: list of (text, font) lines
        self.title = []
        # Body: committed lines (each a list of (ch, rgb)) + the line
        # being typed. scroll = pixels the whole block has moved up.
        self.lines = []
        self.current = []
        self.scroll = 0
        self.scroll_target = 0
        self._line_cache = {}        # id(finished line) -> its drawn surface
        self._new_chars = []         # (line, index) typed since the last frame
        self._scroll_px = 0          # px scrolled since the last frame
        self._blink_lines = []       # finished lines that blink
        self._blink_on = True

        # Crawl: on-screen glyphs as [x, ch, rgb]; pending chars queued.
        self.crawl_items = []
        self.crawl_queue = []
        self.crawl_source = crawl_source   # callable -> list[(ch, rgb)] or None

        self._clock_text = None
        self._vsync_fd = None
        try:
            fcntl.ioctl(fb.fd, FBIO_WAITFORVSYNC, struct.pack('I', 0))
            self._vsync_fd = fb.fd
        except OSError:
            pass
        self.frame_period = 1 / 60
        self._running = False
        self._thread = None
        self.paused = False          # ABOUT / dialogs take the screen
        self._tick_lock = threading.Lock()

    # --- thread control ---------------------------------------------------
    def start(self):
        self._running = True
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self):
        self._running = False
        if self._thread:
            self._thread.join(timeout=1)

    def _wait_frame(self, last):
        if self._vsync_fd is not None:
            try:
                fcntl.ioctl(self._vsync_fd, FBIO_WAITFORVSYNC, struct.pack('I', 0))
                return time.monotonic()
            except OSError:
                self._vsync_fd = None
        # No usable vsync: a steady timer (returns the scheduled time, so
        # sleep overshoot doesn't add up into a slower crawl).
        nxt = last + self.frame_period
        now = time.monotonic()
        if nxt > now:
            time.sleep(nxt - now)
            return nxt
        return now

    def _run(self):
        # Measure the display's frame period. 480i composite reports
        # vsync once per *frame* (33 ms); to move 1 px per *field* like
        # the real character generator, update a second time half way
        # through the frame.
        # Median of several vsync intervals: a single sample can come back
        # early or late (it measured 16 ms on one launch, 33 on another),
        # and a wrong period used to double the crawl speed.
        last = time.monotonic()
        subframes = 1
        if self._vsync_fd is not None:
            stamps = [self._wait_frame(last)]
            for _ in range(8):
                stamps.append(self._wait_frame(stamps[-1]))
            gaps = sorted(b - a for a, b in zip(stamps, stamps[1:]))
            period = gaps[len(gaps) // 2]
            if period < 0.008:
                # The Pi 5's framebuffer answers the vsync wait without
                # waiting: pace with a timer at the field rate instead.
                self._vsync_fd = None
                self.frame_period = FIELD_SECONDS
            else:
                if period > 0.025:
                    subframes = 2
                self.frame_period = period
        # The crawl's speed is defined per video field, so its catch-up
        # counts fixed field slots rather than trusting the measurement.
        self._slot = FIELD_SECONDS
        while self._running:
            last = self._wait_frame(last)
            for k in range(subframes):
                if k:
                    time.sleep(max(0, last + self.frame_period * k / subframes - time.monotonic()))
                self._tick()

    def pause(self):
        """Hand the framebuffer to a modal screen (ABOUT, power dialog).
        Returns once no update is mid-write."""
        with self._tick_lock:
            self.paused = True

    def resume(self):
        with self._tick_lock:
            self.paused = False
            self.dirty.add('bg')

    def _tick(self):
        with self._tick_lock:
            if not self.paused:
                self._tick_unlocked()

    def _tick_unlocked(self):
        t0 = time.monotonic()
        # Field slots since the last update: normally 1. If an update ran
        # long and a slot was skipped, the crawl catches up so its speed
        # stays exactly constant.
        prev = getattr(self, '_last_tick', None)
        self._last_tick = t0
        slots = 1 if prev is None else min(3, max(1, round((t0 - prev) / self._slot)))
        self._slots = slots
        with self.lock:
            self._step()
            bands = self._render_dirty()
        for y0, y1 in bands:
            self.fb.write_rows(self.canvas, y0, y1)
        if self._profile is not None:
            self._profile_tick(t0, time.monotonic(), bands)

    def _profile_tick(self, t0, t1, bands):
        """CH18_PROFILE=1: every 10 s, log update durations and the gaps
        between updates to stderr (ideal gap = half a 480i frame)."""
        p = self._profile
        if p.get('last') is not None:
            p['gaps'].append(t0 - p['last'])
        p['last'] = t0
        p['durs'].append((t1 - t0, sum(b - a for a, b in bands)))
        p['slots'] = p.get('slots', 0) + self._slots
        if t1 - p['start'] >= 10:
            import sys
            gaps = sorted(p['gaps']); durs = p['durs']
            slot = self._slot
            late = sum(round(g / slot) - 1 for g in gaps if g > slot * 1.5)
            big = [d for d, rows in durs if rows > 150]
            small = [d for d, rows in durs if rows <= 150]
            ms = lambda v: f"{v * 1000:.1f}"
            print(f"[profile] ticks {len(durs)}  gaps med {ms(gaps[len(gaps)//2])} max {ms(gaps[-1])} ms"
                  f"  missed slots {late}  |  update ms: body-band {len(big)}x"
                  f" avg {ms(sum(big)/len(big)) if big else '-'} max {ms(max(big)) if big else '-'}"
                  f"  other avg {ms(sum(small)/len(small)) if small else '-'}"
                  f" max {ms(max(small)) if small else '-'}"
                  f"  |  frame {ms(self.frame_period)} slot {ms(self._slot)}"
                  f" crawl {p['slots'] * CRAWL_PX_PER_FRAME / (t1 - p['start']):.0f} px/s",
                  file=sys.stderr, flush=True)
            self._profile = {'start': t1, 'last': None, 'gaps': [], 'durs': []}

    # --- per-frame state --------------------------------------------------
    def _step(self):
        # clock
        now = dt.datetime.now()
        text = (now.strftime('%a %b %d %Y').upper(),
                f"{now.hour % 12 or 12}:{now:%M:%S} {'AM' if now.hour < 12 else 'PM'}")
        if text != self._clock_text:
            self._clock_text = text
            self.dirty.add('clock')
        # body scroll
        if self.scroll < self.scroll_target:
            step = min(SCROLL_PX_PER_FRAME, self.scroll_target - self.scroll)
            self.scroll += step
            self._scroll_px += step
            # drop lines that have fully left the band
            while self.scroll >= ROW_PITCH and self.lines:
                self._line_cache.pop(id(self.lines.pop(0)), None)
                self.scroll -= ROW_PITCH
                self.scroll_target -= ROW_PITCH
        # blinking lines
        if self._blink_lines:
            on = int(time.monotonic() / BLINK_SECONDS) % 2 == 0
            if on != self._blink_on:
                self._blink_on = on
                self._blink_dirty = True
        # crawl
        self._step_crawl()

    def _step_crawl(self):
        moved = False
        self._crawl_frac = getattr(self, '_crawl_frac', 0.0) + CRAWL_PX_PER_FRAME * getattr(self, '_slots', 1)
        dx = int(self._crawl_frac)
        self._crawl_frac -= dx
        for item in self.crawl_items:
            item[0] -= dx
            moved = True
        cf = self.crawl_font
        while self.crawl_items and self.crawl_items[0][0] + cf.advance(self.crawl_items[0][1]) <= LEFT:
            self.crawl_items.pop(0)
        # type on the next character once there is room for it at the
        # right edge of the text area
        if not self.crawl_queue and self.crawl_source is not None:
            more = self.crawl_source()
            if more:
                self.crawl_queue.extend(more)
                self.crawl_queue.extend((c, WHITE) for c in CRAWL_GAP)
        if self.crawl_queue:
            if self.crawl_items:
                last_x, last_ch, _ = self.crawl_items[-1]
                next_x = last_x + cf.advance(last_ch)
            else:
                next_x = RIGHT - cf.advance(self.crawl_queue[0][0])
            ch, color = self.crawl_queue[0]
            if next_x + cf.advance(ch) <= RIGHT:
                self.crawl_queue.pop(0)
                self.crawl_items.append([next_x, ch, color])
                moved = True
        if moved:
            self.dirty.add('crawl')

    # --- rendering --------------------------------------------------------
    def _band_rect(self, band):
        y0, y1 = band
        return pygame.Rect(0, self.y0 + y0, self.fb.width, y1 - y0)

    def _render_dirty(self):
        out = []
        if 'bg' in self.dirty:
            self.canvas.fill(BLACK)
            self.dirty |= {'title', 'clock', 'body', 'crawl'}
            self.dirty.discard('bg')
            # full-frame write once (covers any black margins)
            for name in ('title', 'clock', 'body', 'crawl'):
                getattr(self, '_draw_' + name)()
            self._draw_safe_overlay()
            self.dirty.clear()
            self._new_chars.clear()
            self._scroll_px = 0
            return [(0, self.fb.height)]
        if 'body' in self.dirty and not self.lines and not self.current and not self.safe_overlay:
            # New page: the body is plain blue -- fill the framebuffer rows
            # directly instead of converting 242 rows of canvas.
            self._draw_body()
            r = self._band_rect(BODY_BAND)
            self.fb.fill_rows(r.top, r.bottom, BLUE)
            self.dirty.discard('body')
            self._new_chars.clear()
            self._scroll_px = 0
        for name, band in (('title', TITLE_BAND), ('clock', CLOCK_BAND),
                           ('body', BODY_BAND)):
            if name in self.dirty:
                getattr(self, '_draw_' + name)()
                r = self._band_rect(band)
                out.append((r.top, r.bottom))
        if 'body' in self.dirty:
            self._new_chars.clear()
            self._scroll_px = 0
        else:
            out += self._body_incremental()
        if 'crawl' in self.dirty:
            self._draw_crawl()
            out.append((self.y0 + CRAWL_WRITE[0], self.y0 + CRAWL_WRITE[1]))
        if out:
            self._draw_safe_overlay()
        self.dirty.clear()
        return out

    # The body used to be redrawn and re-sent whole (242 rows, ~18 ms on a
    # Pi 3B+) every time a character typed or the page scrolled a pixel --
    # longer than a field, so the crawl dropped to ~half speed while text
    # typed. Now: typing draws just the new glyphs and sends just that
    # line's rows; scrolling moves the pixels already in the framebuffer up
    # (a memmove) and draws/sends only the newly exposed bottom row.
    def _body_clip(self):
        top = self.y0 + BODY_BAND[0] + BODY_HEADROOM
        return pygame.Rect(0, top, self.fb.width, self.y0 + BODY_BAND[1] - top)

    def _body_incremental(self):
        out = []
        clip = self._body_clip()
        if self._scroll_px and self._new_chars:
            # A line's last characters and the scroll it triggered landed
            # in the same frame: redraw the body once instead.
            self._draw_body()
            self._scroll_px = 0
            self._new_chars.clear()
            r = self._band_rect(BODY_BAND)
            return [(r.top, r.bottom)]
        if self._scroll_px:
            n = self._scroll_px
            self._scroll_px = 0
            self.canvas.set_clip(clip)
            self.canvas.scroll(0, -n)
            exposed = pygame.Rect(0, clip.bottom - n, clip.width, n)
            self.canvas.set_clip(exposed)
            self.canvas.fill(BLUE, exposed)
            self._blit_body_lines()
            self.canvas.set_clip(None)
            if self.safe_overlay or not getattr(self.fb, 'can_move_rows', False):
                # overlay lines don't scroll; a scaled fb (HIDEF) can't
                # move whole rows in place, so send the band instead
                out.append((clip.top, clip.bottom))
            else:
                self.fb.move_rows(clip.top + n, clip.top, clip.height - n)
                out.append((exposed.top, exposed.bottom))
        if self._new_chars:
            f = self.norm
            self.canvas.set_clip(clip)
            rows = set()
            for line, i in self._new_chars:
                # the line may have been committed since the char was typed
                if line is self.current:
                    row = len(self.lines)
                else:
                    row = next((k for k in range(len(self.lines) - 1, -1, -1)
                                if self.lines[k] is line), None)
                    if row is None:
                        continue
                y = self.y0 + BODY_TOP - self.scroll + row * ROW_PITCH
                ch, color = line[i]
                if ch != ' ':
                    self.canvas.blit(f.glyph(ch, color), (self.x0 + LEFT + i * f.pitch - 1, y - 1))
                rows.add(y)
            self.canvas.set_clip(None)
            self._new_chars.clear()
            for y in rows:
                r = pygame.Rect(0, y - 1, clip.width, ROW_PITCH + 2).clip(clip)
                if r.height:
                    out.append((r.top, r.bottom))
        if getattr(self, '_blink_dirty', False):
            self._blink_dirty = False
            out += self._redraw_blink_rows(clip)
        return out

    def _is_blink(self, line):
        return any(line is b for b in self._blink_lines)

    def _redraw_blink_rows(self, clip):
        """Blink: repaint just the blinking rows, text on or off."""
        out = []
        for k, line in enumerate(self.lines):
            if not self._is_blink(line):
                continue
            y = self.y0 + BODY_TOP - self.scroll + k * ROW_PITCH
            r = pygame.Rect(self.x0 + LEFT - 1, y, RIGHT - LEFT + 2, ROW_PITCH).clip(clip)
            if not r.height:
                continue
            self.canvas.set_clip(r)
            self.canvas.fill(BLUE, r)
            if self._blink_on:
                self.canvas.blit(self._line_surface(line), (self.x0 + LEFT - 1, y - 1))
            self.canvas.set_clip(None)
            out.append((r.top, r.bottom))
        return out

    def _line_surface(self, line):
        """A finished body line, drawn once and reused."""
        key = id(line)
        surf = self._line_cache.get(key)
        if surf is None:
            f = self.norm
            surf = pygame.Surface((COLS * f.pitch + f.pitch, ROW_PITCH + 2), pygame.SRCALPHA)
            f.draw(surf, line, 1, 1)
            self._line_cache[key] = surf
        return surf

    def _blit_body_lines(self):
        y = self.y0 + BODY_TOP - self.scroll
        for line in self.lines:
            if y >= self.y0 + BODY_BAND[1]:
                return y
            if y + ROW_PITCH > self.y0 + BODY_BAND[0] and (self._blink_on or not self._is_blink(line)):
                self.canvas.blit(self._line_surface(line), (self.x0 + LEFT - 1, y - 1))
            y += ROW_PITCH
        if self.current and y < self.y0 + BODY_BAND[1]:
            self.norm.draw(self.canvas, self.current, self.x0 + LEFT, y)
        return y

    def _draw_safe_overlay(self):
        """Dev aid (CH18_SAFE=1): SMPTE safe areas on the 4:3 page --
        action safe 90% (cyan), title safe 80% (magenta). 2 px lines so
        each 480i field gets one line."""
        if not self.safe_overlay:
            return
        for pct, color in ((0.90, (0, 255, 255)), (0.80, (255, 0, 255))):
            w, h = round(PAGE_W * pct), round(PAGE_H * pct)
            rect = pygame.Rect(self.x0 + (PAGE_W - w) // 2, self.y0 + (PAGE_H - h) // 2, w, h)
            pygame.draw.rect(self.canvas, color, rect, 2)

    def _band(self, band, color):
        r = self._band_rect(band)
        self.canvas.set_clip(r)
        self.canvas.fill(color, r)
        return r

    def _draw_title(self):
        self._band(TITLE_BAND, RED)
        for text, f in self.title:
            y = TITLE_TOP + (2 * ROW_PITCH - f.height) // 2
            x = self.x0 + (PAGE_W - f.width(text)) // 2
            f.draw(self.canvas, ((c, WHITE) for c in text), x, self.y0 + y)
        self.canvas.set_clip(None)

    def _draw_clock(self):
        self._band(CLOCK_BAND, OLIVE)
        if self._clock_text:
            date_s, time_s = self._clock_text
            f = self.clock_font
            y = self.y0 + CLOCK_TOP
            f.draw(self.canvas, ((c, YELLOW) for c in date_s), self.x0 + LEFT, y)
            f.draw(self.canvas, ((c, YELLOW) for c in time_s), self.x0 + RIGHT - f.width(time_s), y)
        self.canvas.set_clip(None)

    def _draw_body(self):
        r = self._band(BODY_BAND, BLUE)
        # Scrolling text is cut off BODY_HEADROOM px below the olive stripe,
        # so it never touches it and the blue headroom stays clear.
        self.canvas.set_clip(self._body_clip())
        self._blit_body_lines()
        self.canvas.set_clip(None)

    def _draw_crawl(self):
        r = self._band(CRAWL_BAND, GREEN)
        f = self.crawl_font
        y = self.y0 + CRAWL_TOP + (2 * ROW_PITCH - f.height) // 2
        # clip to the 4:3 text area so characters type on / leave at its edges
        self.canvas.set_clip(pygame.Rect(self.x0 + LEFT - 1, r.top, RIGHT - LEFT + 2, r.height))
        for x, ch, color in self.crawl_items:
            if ch != ' ':
                self.canvas.blit(f.glyph(ch, color), (self.x0 + x - 1, y - 1))
        self.canvas.set_clip(None)

    # --- state edits (called from Display, main thread) -------------------
    def set_title(self, text):
        """Always one large line, cut to what fits (19 characters)."""
        text = text.strip().upper()
        fits = (RIGHT - LEFT) // self.large.pitch
        with self.lock:
            self.title = [(text[:fits].rstrip(), self.large)]
            self.dirty.add('title')

    def clear_body(self):
        with self.lock:
            self.lines = []
            self.current = []
            self._line_cache.clear()
            self._blink_lines = []
            self.scroll = self.scroll_target = 0
            self.dirty.add('body')

    def type_char(self, ch, color):
        with self.lock:
            self.current.append((ch, color))
            self._new_chars.append((self.current, len(self.current) - 1))

    def commit_line(self):
        """Ends the line being typed. Returns True if the block has to
        scroll up to make room for the next line."""
        with self.lock:
            self.lines.append(self.current)
            self.current = []
            # rows in use if the next line starts now
            in_use = len(self.lines) + 1 - self.scroll_target // ROW_PITCH
            if in_use > BODY_ROWS:
                self.scroll_target += ROW_PITCH
                return True
            return False

    def blink_last_line(self):
        """The line just committed blinks from now until the page clears."""
        with self.lock:
            if self.lines:
                self._blink_lines.append(self.lines[-1])

    def scrolling(self):
        with self.lock:
            return self.scroll < self.scroll_target

    def redraw_all(self):
        with self.lock:
            self.dirty.add('bg')


################################################################################
#   Display -- segment-facing API (CH38-compatible method names)
################################################################################

class Display:

    def __init__(self, settings, screen, selector, quit_flag):
        self.s = screen
        self._selector = selector
        self._quit_flag = quit_flag
        self._normal_cps = settings.get('cps', 50)
        self._normal_beat = settings.get('beat_seconds', 1)
        self._fast = False
        self._color = WHITE
        self._page_pause = False
        self._blank_pending = False
        self._force_uppercase = settings.get('force_uppercase', True)
        self._prefer_24 = settings.get('24hr_time', False)
        self._rel_accum = {"x": 0, "y": 0}
        from pathlib import Path
        font_path = str(Path(screen.font_dir) / UI_FONT_FILE)
        self._dialog_title_font = pygame.font.Font(font_path, 36)
        self._dialog_option_font = pygame.font.Font(font_path, 32)
        self._about_body_font = pygame.font.Font(font_path, 22)
        self._about_logo = load_about_logo(screen.font_dir)
        self._about_title = ""
        self._about_rows = []
        self._power_selection = 0

    def set_about(self, title, rows):
        self._about_title = title
        self._about_rows = rows

    # --- properties segments read -----------------------------------------
    @property
    def width(self):
        return COLS

    @property
    def height(self):
        return BODY_ROWS

    @property
    def cps(self):
        return 1000 if self._fast else self._normal_cps

    @property
    def print_delay(self):
        return 1 / self.cps

    @property
    def beat_delay(self):
        return 0.1 if self._fast else self._normal_beat

    @property
    def force_uppercase(self):
        return self._force_uppercase

    @property
    def verbose_updates(self):
        return False

    @property
    def prefer_24hr_time(self):
        return self._prefer_24

    # --- input --------------------------------------------------------------
    def _check_quit(self):
        if self._quit_flag[0]:
            raise QuitRequested()
        if self._selector is None:
            return
        for key, _ in self._selector.select(timeout=0):
            for event in key.fileobj.read():
                if event.type == ecodes.EV_KEY and event.value == 1:
                    self._handle_keycode(event.code)
                elif event.type == ecodes.EV_REL and event.code == ecodes.REL_Y:
                    # air-mouse Up/Down = fast mode, like the D-pad
                    self._rel_accum["y"] += event.value
                    if abs(self._rel_accum["y"]) >= MOUSE_MOVE_THRESHOLD:
                        self._handle_keycode(_rel_to_keycode("y", self._rel_accum["y"]))
                        self._rel_accum["y"] = 0

    def _handle_keycode(self, code):
        if code in (ecodes.KEY_HOMEPAGE, ecodes.KEY_HOME):
            raise GoHomeRequested()
        if code in (ecodes.KEY_Q, ecodes.KEY_ESC, ecodes.KEY_COMPOSE):
            raise QuitRequested()
        if code == ecodes.KEY_RIGHT:
            raise SegmentSkip(1)
        if code == ecodes.KEY_LEFT:
            raise SegmentSkip(-1)
        if code == ecodes.KEY_UP:
            self._fast = True
        if code == ecodes.KEY_DOWN:
            self._fast = False
        if code == ecodes.KEY_BACK:
            self._about_screen()
        if code == ecodes.KEY_POWER:
            self._power_dialog()

    # --- modal screens (block the typing segment; it resumes after) --------
    def _keys(self, timeout=1):
        """Key-down codes from the remote, air-mouse moves included."""
        out = []
        for key, _ in self._selector.select(timeout=timeout):
            for event in key.fileobj.read():
                if event.type == ecodes.EV_KEY and event.value == 1:
                    out.append(event.code)
                elif event.type == ecodes.EV_REL and event.code in (ecodes.REL_X, ecodes.REL_Y):
                    axis = "x" if event.code == ecodes.REL_X else "y"
                    self._rel_accum[axis] += event.value
                    if abs(self._rel_accum[axis]) >= MOUSE_MOVE_THRESHOLD:
                        out.append(_rel_to_keycode(axis, self._rel_accum[axis]))
                        self._rel_accum[axis] = 0
        return out

    def _draw_about(self):
        canvas = pygame.Surface((self.s.fb.width, self.s.fb.height))
        draw_about_screen(canvas, self._dialog_title_font, self._about_body_font,
                          self._about_logo, self._about_title, self._about_rows)
        self.s.fb.write_surface(canvas)

    def _about_screen(self):
        """BACK: ABOUT until BACK again. Home/Q/Esc/Menu still exit and
        Power still opens its dialog; other keys are ignored."""
        self.s.pause()
        try:
            self._draw_about()
            while True:
                if self._quit_flag[0]:
                    raise QuitRequested()
                for code in self._keys():
                    if code == ecodes.KEY_BACK:
                        return
                    if code in (ecodes.KEY_HOMEPAGE, ecodes.KEY_HOME):
                        raise GoHomeRequested()
                    if code in (ecodes.KEY_Q, ecodes.KEY_ESC, ecodes.KEY_COMPOSE):
                        raise QuitRequested()
                    if code == ecodes.KEY_POWER:
                        self._power_dialog(over_about=True)
                        self._draw_about()
        finally:
            self.s.resume()

    def _power_dialog(self, over_about=False):
        """Power: NO / YES / RESTART over the current screen."""
        self.s.pause()
        try:
            if over_about:
                backdrop = pygame.Surface((self.s.fb.width, self.s.fb.height))
                draw_about_screen(backdrop, self._dialog_title_font, self._about_body_font,
                                  self._about_logo, self._about_title, self._about_rows)
            else:
                with self.s.lock:
                    backdrop = self.s.canvas.copy()
            self._power_selection = 0
            self._draw_power(backdrop)
            while True:
                if self._quit_flag[0]:
                    raise QuitRequested()
                for code in self._keys():
                    if code in (ecodes.KEY_LEFT, ecodes.KEY_UP):
                        self._power_selection = (self._power_selection - 1) % len(POWER_OPTIONS)
                    elif code in (ecodes.KEY_RIGHT, ecodes.KEY_DOWN):
                        self._power_selection = (self._power_selection + 1) % len(POWER_OPTIONS)
                    elif code in (ecodes.KEY_ENTER, ecodes.KEY_KPENTER, ecodes.BTN_LEFT, ecodes.BTN_MOUSE):
                        choice = POWER_OPTIONS[self._power_selection]
                        if choice == "YES":
                            raise ShutdownRequested()
                        if choice == "RESTART":
                            raise RestartRequested()
                        return
                    elif code in (ecodes.KEY_ESC, ecodes.KEY_BACK, ecodes.KEY_POWER):
                        return
                    else:
                        continue
                    self._draw_power(backdrop)
        finally:
            if not over_about:
                self.s.resume()

    def _draw_power(self, backdrop):
        canvas = backdrop.copy()
        lines = ["ARE YOU SURE YOU WANT", "TO SHUT DOWN?"]
        line_surfs = [self._dialog_title_font.render(line, True, WHITE) for line in lines]
        option_surfs = [
            self._dialog_option_font.render(opt, True, BLACK if i == self._power_selection else ORANGE)
            for i, opt in enumerate(POWER_OPTIONS)
        ]
        pad_x, pad_y, gap = 40, 24, 40
        options_w = sum(o.get_width() for o in option_surfs) + gap * (len(option_surfs) - 1)
        content_w = max(max(l.get_width() for l in line_surfs), options_w)
        content_h = (sum(l.get_height() for l in line_surfs) + 10 * (len(line_surfs) - 1)
                     + 30 + option_surfs[0].get_height())
        box = pygame.Surface((content_w + pad_x * 2, content_h + pad_y * 2))
        box.fill(BLACK)
        pygame.draw.rect(box, ORANGE, box.get_rect(), 3)
        y = pad_y
        for surf in line_surfs:
            box.blit(surf, ((box.get_width() - surf.get_width()) // 2, y))
            y += surf.get_height() + 10
        y += 20
        x = (box.get_width() - options_w) // 2
        for i, surf in enumerate(option_surfs):
            if i == self._power_selection:
                pygame.draw.rect(box, ORANGE, pygame.Rect(x - 10, y - 6, surf.get_width() + 20, surf.get_height() + 12))
            box.blit(surf, (x, y))
            x += surf.get_width() + gap
        w, h = canvas.get_size()
        canvas.blit(box, ((w - box.get_width()) // 2, (h - box.get_height()) // 2))
        self.s.fb.write_surface(canvas)

    def sleep(self, seconds):
        """Sleep while still answering the remote."""
        end = time.monotonic() + seconds
        while True:
            self._check_quit()
            left = end - time.monotonic()
            if left <= 0:
                return
            time.sleep(min(left, 0.02))

    # --- page control (main loop) -------------------------------------------
    def start_segment(self):
        self.s.clear_body()
        self.s.set_title('')
        self._color = WHITE
        self._page_pause = True     # 15 frames of empty page before typing
        self._blank_pending = False

    def end_page(self):
        """A segment may finish with a line still open (end='')."""
        if self.s.current:
            self._end_line()

    # --- CH38 API -------------------------------------------------------------
    def wait_beats(self, n=1):
        self.sleep(max(1, n) * self.beat_delay)

    def set_color(self, code):
        m = _ANSI_RE.match(code)
        if m:
            self._color = ansi_to_rgb(int(m.group(1)))

    def skip_lines(self, n):
        """n blank rows, even at the top of a page (newline() holds
        those back) -- for vertically centering a short page."""
        if self.s.current:
            self._end_line()
        self._blank_pending = False
        for _ in range(n):
            self._end_line()

    def print(self, s='', end='\n', instant=False, blink=False):
        """Types s word by word, wrapping at 32 columns. end='' leaves
        the line open so the next print() continues it. blink=True: the
        finished line blinks on and off (one line, no wrapping)."""
        wrapped = False
        for token in re.findall(r'\S+|\s+', s):
            if token.isspace():
                if wrapped and not self.s.current:
                    continue            # no leading spaces after a wrap
                if len(self.s.current) + len(token) > COLS:
                    self._end_line()
                    wrapped = True
                    continue
                self._type(token, instant)
                continue
            while len(token) > COLS:    # longer than a whole line
                room = COLS - len(self.s.current)
                if room <= 0:
                    self._end_line()
                    room = COLS
                self._type(token[:room], instant)
                token = token[room:]
                self._end_line()
                wrapped = True
            if len(self.s.current) + len(token) > COLS:
                self._end_line()
                wrapped = True
            self._type(token, instant)
        if end != '':
            self._end_line()
            if blink:
                self.s.blink_last_line()

    def _type(self, text, instant):
        if self._page_pause:
            self._page_pause = False
            self.sleep(PAGE_START_PAUSE)
        if self._blank_pending:
            self._blank_pending = False
            if not self.s.current:
                self._end_line()        # commits the empty line
        for c in text:
            if self._force_uppercase:
                c = c.upper()
            self.s.type_char(c, self._color)
            if not instant:
                self.sleep(self.print_delay)

    def _end_line(self):
        if self.s.commit_line():
            while self.s.scrolling():
                self.sleep(0.01)

    def newline(self, delay=None, instant=False):
        """Ends an open line; on an empty line it asks for a blank line.
        Blank lines are held back until more text arrives, so a page never
        starts or ends with one and runs of them collapse to one -- every
        row counts on an 8-line page."""
        if self.s.current:
            self._end_line()
        elif self.s.lines:
            self._blank_pending = True
        if delay:
            self.sleep(delay)

    def print_header(self, s, left_marker=' ', right_marker=None):
        self.s.set_title(s)

    def print_update_msg(self, m):
        pass

    # --- helpers segments call (verbatim from CH38) --------------------------
    def fmt_time_text(self, d, use24=None):
        if use24 is None:
            use24 = self.prefer_24hr_time
        h = d.hour
        if use24:
            if h == 0:
                h = 12
            elif h > 12:
                h -= 12
        return str(h) + d.strftime(":%M%p")

    @classmethod
    def fmt_date_text(cls, d):
        date_text = d.strftime("%A, %B ") + str(d.day)
        if d.day in (1, 21, 31):
            date_text += 'st'
        elif d.day in (2, 22):
            date_text += 'nd'
        elif d.day in (3, 23):
            date_text += 'rd'
        else:
            date_text += 'th'
        return date_text

    @classmethod
    def clean_chars(cls, s):
        out = ''
        subs = {0x201C: '"', 0x201D: '"', 0x2018: "'", 0x2019: "'",
                0x2022: '*', 0x2026: '...', 0x00A9: '(c)', 0x00AE: '(R)',
                0x00D1: 'N', 0x00F1: 'n', 0x00E9: 'e', 0x00C9: 'E'}
        for c in s:
            u = ord(c)
            if u == 9:
                out += '    '
            elif 0x2013 <= u <= 0x2017:
                out += '-'
            elif u in subs:
                out += subs[u]
            elif 32 <= u <= 126:
                out += c
        return out.strip()
