# CHANNEL 18 (`channel18`)

> **Standalone:** runs on a single Raspberry Pi with an internet connection. Built around Ole Miss sports. For the weather segment, set your own NWS contact with `contact = '...'` on the `conditions` line in `config.toml` (it defaults to this repo's URL).

A community-bulletin-board cable channel for a Raspberry Pi + CRT, in the
style of a 1980s Texscan MSI SpectraGen 3 character generator: a red title
stripe, an olive date/time stripe with seconds, a blue page that types on
and scrolls up one pixel at a time, and a green crawl of Ole Miss results.
Sister channel to [CHANNEL 38](https://github.com/LawtonBarnes/channel38),
and fed by the same segments (Ole Miss / SEC news, schedules, rankings,
weather), adapted for the SpectraGen page.

![Framebuffer capture](./img/SCREEN_CH18.png)

## The page

| Stripe | Contents |
|---|---|
| Red | The segment's title, large type, up for the whole segment (19 characters max) |
| Olive | Date and time with seconds, always up |
| Blue | The segment, typed on at 50 characters/s; past 8 lines it scrolls up 1 px per field. Each segment starts a new page after a 15-frame pause |
| Green | Crawl: Ole Miss results from the last 7 days, items separated by ` ... `, each character typed on at the right edge as space opens up |

White text with yellow highlights, VCR OSD Mono at whole-pixel sizes with
a 1 px black outline and no anti-aliasing. No sound.

On a 16:9 screen the 4:3 page stays centered at the same proportions and
the colored stripes run out to the edges (never stretched).

## Architecture

Headless pygame (`SDL_VIDEODRIVER=dummy`) drawing straight into
`/dev/fb0`, remote/keyboard input via raw `evdev` -- same as the sibling
apps [BARS](https://github.com/LawtonBarnes/bars) and CHANNEL 38.

- `screen.py` -- the page. A render thread owns the framebuffer and
  updates once per interlaced field (synced to vsync), sending only what
  changed: typed glyphs, the crawl rows, a scroll done by moving
  framebuffer rows in place. That keeps the crawl at a constant
  120 px/s on a Pi 3B+ while the page types. `Display` keeps CHANNEL 38's
  segment API (`print`, `newline`, `print_header`, ...).
- `crawl.py` -- refreshes the Rebel Results data every 30 minutes on its
  own thread; the crawl never waits on the network.
- `segments/` -- one module per segment, listed in `config.toml`.
- HD framebuffers (e.g. 1920x1080) get an SD-shaped canvas (960x480 for
  16:9) scaled up nearest-neighbor.

`CH18_PROFILE=1` logs update timing to stderr every 10 s; `CH18_SAFE=1`
draws the action/title safe areas.

Needs `pygame`, `evdev`, `numpy`, `beautifulsoup4`, `requests` (system
packages, no venv) and Python 3.11+.

## Remote / keyboard

| Key | Action |
|---|---|
| `←` / `→` | Previous / next segment |
| `↑` / `↓` | Fast typing on / off |
| `Back` | ABOUT screen (Back again to return) |
| `Power` | Shut down / restart dialog |
| `Home` | Back to the app menu |
| `Q` / `Esc` | Quit |

## Running

```
/usr/local/bin/channel18        # launcher: binds to tty1 like the other apps
python3 channel18.py -f         # fast mode
```

## Credits

Segment code descends from [RetroFeed](https://github.com/JeffJetton/retrofeed)
by Jeff Jetton (MIT, see `LICENSE`) by way of CHANNEL 38. Font: VCR OSD
Mono by Riciery Leal.
