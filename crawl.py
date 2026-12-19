################################################################################
#
#   CHANNEL 18 -- crawl.py
#
#   Feeds the green crawl with Ole Miss results from the last 7 days, all
#   sports, e.g.
#
#       DEC 12  MEN'S BASKETBALL VS ULM  W 85-58
#
#   (result in yellow). Reuses the rebel_results segment's fetch/parse.
#   Fetching happens on its own thread every REFRESH_MINUTES, so the
#   render thread -- which asks for the next item -- never waits on the
#   network.
#
################################################################################

import re
import threading
import time

WHITE = (255, 255, 255)
YELLOW = (255, 255, 0)

REFRESH_MINUTES = 30
RETRY_MINUTES = 2        # after a failed or empty fetch
EMPTY_TEXT = 'NO OLE MISS RESULTS IN THE LAST 7 DAYS'
SCORE_RE = re.compile(r'^[WLT] \d+-\d+')


class RebelCrawl:

    def __init__(self, display):
        from segments.rebel_results import Segment
        self._seg = Segment(display, {})
        self._items = []          # list of [(ch, rgb), ...]
        self._i = 0
        self._lock = threading.Lock()
        self._fetched = False
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        while True:
            ok = self._fetch()
            time.sleep(60 * (REFRESH_MINUTES if ok else RETRY_MINUTES))

    def _fetch(self):
        try:
            self._seg.refresh_data()
            results = self._seg.data['results']
        except Exception:
            results = []
        items = [self._format(r) for r in results]
        with self._lock:
            if items or not self._items:
                self._items = items
            self._fetched = True
        return bool(items)

    @staticmethod
    def _format(r):
        header = r['header']
        # Promo text rides along on some opponents
        # ("SC State - Wear Your Best Christmas Sweater").
        header = header.split(' - ')[0].strip().upper()
        score = next((l for l in r['lines'] if SCORE_RE.match(l)), '')
        out = [(c, WHITE) for c in f"{r['date']:%b %d}".upper() + '  ' + header]
        if score:
            out += [(c, WHITE) for c in '  '] + [(c, YELLOW) for c in score.upper()]
        return out

    def next_item(self):
        """Called by the render thread when the crawl queue runs dry.
        Never blocks on the network."""
        with self._lock:
            if not self._fetched:
                return None
            if not self._items:
                return [(c, WHITE) for c in EMPTY_TEXT]
            item = self._items[self._i % len(self._items)]
            self._i += 1
            return item
