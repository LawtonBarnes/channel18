################################################################################
#
#  Ole Miss Football Full Season Schedule
#
#  Parses the Ole Miss football schedule from Google Calendar ICS feed
#
#   - Initialization parameters:
#
#       refresh     Minutes to wait between fetches (default=360)
#
#   - Format parameters:  none
#
################################################################################

import datetime as dt
import re
import urllib.request
from segment_parent import SegmentParent

INTRO = 'Ole Miss Football Schedule from olemisssports.com'
ICS_URL = 'https://calendar.google.com/calendar/ical/qg6rtkdc9sb10t9arcesecj48k6jhtoi%40import.calendar.google.com/public/basic.ics'

RED    = '\033[31m'
WHITE  = '\033[37m'
BLUE   = '\033[34m'
CYAN   = '\033[36m'
GREEN  = '\033[32m'
YELLOW = '\033[33m'
OPP_W  = 14   # CH18: 6 date + 1 + 14 + 1 + 10 right column = 32 columns

# Shortened so these opponents don't run into the 7-char truncation in
# format_line() below.
OPPONENT_ALIASES = {
    'Mississippi State': 'MSU',
    'Florida': 'FLA',
    'Oklahoma': 'OKLA',
    'Vanderbilt': 'VANDY',
    'Missouri': 'MIZZOU',
}

class Segment(SegmentParent):

    def __init__(self, display, init):
        super().__init__(display, init, default_refresh=360, default_intro=INTRO)

    def parse_date_and_time(self, line):
        val = line.split(':', 1)[1] if ':' in line else ''
        if ';' in line:
            val = line.split(':', 1)[1]
        val = val.strip()
        if 'T' in val:
            d = dt.datetime.strptime(val, '%Y%m%dT%H%M%SZ').replace(tzinfo=dt.timezone.utc).astimezone()
            return d.date(), d.strftime('%H:%M')
        else:
            return dt.datetime.strptime(val, '%Y%m%d').date(), None

    def parse_ics(self, text):
        games = []
        events = text.split('BEGIN:VEVENT')
        for event in events[1:]:
            game = {}
            for line in event.splitlines():
                line = line.strip()
                if line.startswith('DTSTART'):
                    try:
                        date, time = self.parse_date_and_time(line)
                        game['date'] = date
                        game['time'] = time
                    except:
                        pass
                elif line.startswith('SUMMARY:'):
                    game['summary'] = line[8:].strip()
                elif line.startswith('LOCATION:'):
                    game['location'] = line[9:].replace('\\,', ',').strip()
                elif line.startswith('DESCRIPTION:'):
                    game['description'] = line[12:].strip()
            if 'date' in game and 'summary' in game:
                games.append(game)
        games.sort(key=lambda g: g['date'])
        return games

    def parse_game(self, game):
        summary = game['summary']
        summary = re.sub(r'^\[[^\]]*\]\s*', '', summary)
        summary = summary.replace('Ole Miss Football ', '')
        if summary.startswith('vs '):
            home_away = 'home'
            opponent = summary[3:]
        elif summary.startswith('at '):
            home_away = 'away'
            opponent = summary[3:]
        else:
            home_away = 'home'
            opponent = summary
        if '-' in opponent:
            opponent = opponent.split('-')[0].strip()
        # CH18: drop notes like "(Homecoming)" that ride along on the name
        opponent = re.sub(r'\s*\(.*?\)', '', opponent).strip()
        opponent = OPPONENT_ALIASES.get(opponent, opponent)
        tv = ''
        wear = ''
        result = ''
        desc = game.get('description', '')
        desc_parts = desc.split('\\n')
        if len(desc_parts) > 1 and re.match(r'^[WL]\s+\d+-\d+$', desc_parts[1].strip()):
            result = desc_parts[1].strip()
        if 'TV:' in desc:
            tv_part = desc.split('TV:')[1]
            tv = tv_part.split('\\n')[0].strip()
        full_summary = game['summary']
        if 'Wear ' in full_summary:
            wear_part = full_summary.split('Wear ')[1]
            wear = wear_part.split('-')[0].strip()
        elif 'Stripe Out' in full_summary:
            wear = 'Stripe Out'
        return {
            'date': game['date'],
            'time': game.get('time'),
            'opponent': opponent,
            'home_away': home_away,
            'location': game.get('location', ''),
            'tv': tv,
            'wear': wear,
            'result': result
        }

    def refresh_data(self):
        self.data = {'fetched_on': dt.datetime.now(),
                     'games': []}
        try:
            req = urllib.request.Request(ICS_URL, headers={'User-Agent': 'Mozilla/5.0'})
            with urllib.request.urlopen(req, timeout=10) as r:
                text = r.read().decode('utf-8')
            raw_games = self.parse_ics(text)
            self.data['games'] = [self.parse_game(g) for g in raw_games]
        except Exception as e:
            pass

    def format_line(self, game):
        # Date: MMM DD = 6 chars
        date_str = game['date'].strftime('%b %d').upper()

        # Opponent: @ prefix if away, padded/truncated to 7 chars (was 8 --
        # shortened by 1 to give the right column room for an 11:00 kickoff,
        # which is 1 char wider than any single-digit hour).
        if game['home_away'] == 'away':
            opp = ('@ ' + game['opponent'])[:OPP_W]
        else:
            opp = game['opponent'][:OPP_W]
        opp = opp.ljust(OPP_W)

        # Right column: final score once the game is complete, else time + TV.
        # Results line up: W/L in one column, then the score centered on
        # its hyphen (a space pads single digits), e.g. "W 52-17",
        # "W 31-3 ", "L  7-42".
        if game['result']:
            wl, score = game['result'].split(None, 1)
            a, b = score.split('-')
            return date_str, opp, (wl, f' {a:>2}-{b:<2}')   # '   ' + 7 = 10 cols
        else:
            if game['time']:
                h, m = game['time'].split(':')
                h = int(h)
                if h >= 12:
                    h -= 12
                if h == 0:
                    h = 12
                time_str = f'{h}:{m}'
                tv = game['tv'][:4] if game['tv'] else 'TBA'
                tv_col = f'{time_str} {tv}'
            else:
                tv_col = game['tv'][:4] if game['tv'] else 'TBA'
        tv_col = tv_col[:10].rjust(10)

        return date_str, opp, tv_col

    def show(self, fmt):
        if self.data_is_stale():
            self.d.set_color(GREEN)
            self.d.print_update_msg('Getting Ole Miss Schedule')
            self.refresh_data()
            self.d.newline()
            self.d.newline()
            self.d.newline()

        today = dt.date.today()
        self.d.print_header('Ole Miss Schedule')

        if not self.data['games']:
            self.d.print('Schedule unavailable.')
            return

        # Find next game wear info
        upcoming = [g for g in self.data['games'] if g['date'] >= today]
        next_wear = upcoming[0]['wear'] if upcoming else ''

        # Print each game
        for game in self.data['games']:
            date_str, opp, tv_col = self.format_line(game)
            self.d.set_color(YELLOW)
            self.d.print(date_str + ' ', end='')
            self.d.set_color(WHITE)
            self.d.print(opp + ' ', end='')
            if isinstance(tv_col, tuple):
                wl, score = tv_col
                self.d.print('   ', end='')
                self.d.set_color(YELLOW if wl == 'W' else WHITE)
                self.d.print(wl, end='')
                self.d.set_color(WHITE)
                self.d.print(score)
            else:
                self.d.print(tv_col)
            self.d.wait_beats(1)

        # Next game wear line
        self.d.newline()
        if next_wear:
            wear_lower = next_wear.lower()
            if next_wear == 'Stripe Out':
                words  = ['NEXT', 'GAME', 'STRIPE', 'OUT']
                colors = [WHITE,  WHITE,  YELLOW,   YELLOW]
                padding = (self.d.width - len('NEXT GAME STRIPE OUT')) // 2
                self.d.print(' ' * padding, end='')
                for i, (word, color) in enumerate(zip(words, colors)):
                    self.d.set_color(color)
                    if i < len(words) - 1:
                        self.d.print(word + ' ', end='')
                    else:
                        self.d.print(word)
            else:
                wear_color = YELLOW
                wear_text = f'NEXT GAME: WEAR {next_wear.upper()}'
                padding = (self.d.width - len(wear_text)) // 2
                self.d.set_color(wear_color)
                self.d.print(' ' * padding + wear_text)

