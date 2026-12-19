################################################################################
#
#  Current Conditions - Oxford, MS
#
#  Pulls current weather conditions from the National Weather Service (NOAA)
#  for Oxford, MS and displays a one-line summary.
#
#   - Initialization parameters:
#
#       refresh     Minutes to wait between fetches (default=60)
#       contact     Contact for the NWS User-Agent: your email or website
#                   (default = this project's GitHub page)
#
################################################################################

import datetime as dt
import json
import urllib.request
from segment_parent import SegmentParent

INTRO = 'Current Conditions in Oxford, MS from NOAA'

LAT = 34.3665
LON = -89.5192

GREEN = '\033[32m'
CYAN  = '\033[36m'

# The NWS API requires a User-Agent naming the app and a contact. Set your
# own with `contact = '...'` on this segment's line in config.toml.
DEFAULT_CONTACT = 'https://github.com/LawtonBarnes/channel18'


class Segment(SegmentParent):

    def __init__(self, display, init):
        super().__init__(display, init, default_refresh=60, default_intro=INTRO)
        contact = init.get('contact', DEFAULT_CONTACT)
        self.headers = {'User-Agent': f'(channel38, {contact})'}

    def refresh_data(self):
        self.data = {'fetched_on': dt.datetime.now(),
                     'temp': None,
                     'forecast': '',
                     'pop': None}
        try:
            # Step 1: look up the gridpoint forecast URL for this lat/lon
            points_url = f'https://api.weather.gov/points/{LAT},{LON}'
            req = urllib.request.Request(points_url, headers=self.headers)
            with urllib.request.urlopen(req, timeout=10) as r:
                points_data = json.loads(r.read())
            forecast_hourly_url = points_data['properties']['forecastHourly']

            # Step 2: pull the current hourly forecast period
            req = urllib.request.Request(forecast_hourly_url, headers=self.headers)
            with urllib.request.urlopen(req, timeout=10) as r:
                forecast_data = json.loads(r.read())
            period = forecast_data['properties']['periods'][0]

            self.data['temp'] = period.get('temperature')
            self.data['forecast'] = self.d.clean_chars(period.get('shortForecast', ''))
            pop = period.get('probabilityOfPrecipitation', {}).get('value')
            self.data['pop'] = pop
        except Exception as e:
            self.data['temp'] = None

    def show(self, fmt):
        if self.data_is_stale():
            self.d.set_color(GREEN)
            self.d.print_update_msg('Getting Current Conditions')
            self.refresh_data()
            self.d.newline()
            self.d.newline()
            self.d.newline()

        self.d.print_header('Current Conditions')
        self.d.set_color('\033[37m')

        if self.data['temp'] is None:
            self.d.print('Current conditions unavailable.')
            return

        msg = f"Oxford {self.data['temp']} Deg {self.data['forecast']}"
        if self.data['pop'] is not None:
            msg += f" {self.data['pop']} Pct Chance of Rain"
        self.d.print(msg)