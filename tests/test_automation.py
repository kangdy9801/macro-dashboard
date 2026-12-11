import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from scripts import update_schedule as sc
from scripts import update_calendar as uc
from scripts.validate_calendar import validate

KST = ZoneInfo('Asia/Seoul')
DATA = Path(__file__).resolve().parents[1] / 'data'


def make_calendar(*events):
    """테스트 전용 달력. 지표 정의(series)만 실제 파일에서 가져오고, 일정(events)은 직접 만듭니다.

    data/calendar.json 의 일정은 GitHub Actions가 매일 바꾸므로(예상치, 출처 표시 등)
    테스트가 그 내용에 기대면 데이터가 바뀔 때마다 테스트가 깨집니다.
    """
    series = json.loads((DATA / 'calendar.json').read_text(encoding='utf-8'))['series']
    cal = {'series': series, 'events': []}
    for sid, period, release_kst in events:
        cal['events'].append({
            'id': f'{sid}-{period}', 'series': sid, 'period': period, 'release_kst': release_kst,
            'values': [{'key': m['key'], 'forecast': None, 'actual': None, 'previous': None}
                       for m in series[sid]['metrics']],
        })
    return cal


class AutomationTests(unittest.TestCase):
    def setUp(self):
        self.now = dt.datetime(2026, 11, 9, 14, 0, tzinfo=KST)

    def test_bls_ics_dst(self):
        ics = '''BEGIN:VCALENDAR
BEGIN:VEVENT
SUMMARY:Consumer Price Index for January 2027
DTSTART;TZID=America/New_York:20270210T083000
END:VEVENT
BEGIN:VEVENT
SUMMARY:Employment Situation for February 2027
DTSTART:20270305T133000Z
END:VEVENT
END:VCALENDAR'''
        candidates = sc.get_ics_candidates('BLS', ics)
        self.assertEqual(candidates[0]['id'], 'us_cpi-2027-01')
        self.assertEqual(candidates[0]['release_kst'], '2027-02-10T22:30')
        self.assertEqual(candidates[1]['release_kst'], '2027-03-05T22:30')

    def test_bea_gdp_and_pce(self):
        ics = '''BEGIN:VCALENDAR
BEGIN:VEVENT
SUMMARY:Gross Domestic Product\\, 4th Quarter 2026 (Advance Estimate)
DTSTART:20270128T133000Z
END:VEVENT
BEGIN:VEVENT
SUMMARY:Personal Income and Outlays\\, December 2026
DTSTART:20270129T133000Z
END:VEVENT
END:VCALENDAR'''
        rows = sc.get_ics_candidates('BEA', ics)
        self.assertEqual([r['id'] for r in rows], ['us_gdp-2026-Q4a', 'us_pce-2026-12'])

    def test_create_is_idempotent_and_preserves_manual(self):
        cal = make_calendar(('us_cpi', '2026-10', '2026-11-13T22:30'))
        item = sc.candidate('us_cpi', '2027-01', None, dt.datetime(2027, 2, 10, 22, 30, tzinfo=KST), 'BLS', 'CPI')
        first = sc.reconcile(cal, [item], self.now)
        second = sc.reconcile(cal, [item], self.now)
        self.assertEqual(len(first), 1)
        self.assertEqual(second, [])
        self.assertEqual(cal['events'][-1]['values'][0]['forecast'], None)
        original = next(e for e in cal['events'] if e['id'] == 'us_cpi-2026-10')
        original['values'][0]['forecast'] = 9.5
        modified = sc.candidate('us_cpi', '2026-10', None, dt.datetime(2026, 11, 11, 22, 30, tzinfo=KST), 'BLS', 'CPI')
        sc.reconcile(cal, [modified], self.now)
        self.assertEqual(original['values'][0]['forecast'], 9.5)
        self.assertEqual(original['release_kst'], '2026-11-11T22:30')

    def test_forecast_preserves_manual_and_records_change(self):
        cal = make_calendar(('us_cpi', '2026-11', '2026-12-10T22:30'))
        future = cal['events'][0]
        future['values'][0]['forecast'] = 2.5  # manual (no forecast_source); do not overwrite
        future['values'][1]['forecast'] = 0.3
        future['values'][1]['forecast_source'] = 'Forex Factory'
        ff = [
            {'country': 'USD', 'title': 'CPI y/y', 'date': '2026-12-10T13:30:00+00:00', 'forecast': '8.8%'},
            {'country': 'USD', 'title': 'CPI m/m', 'date': '2026-12-10T13:30:00+00:00', 'forecast': '0.4%'}
        ]
        with tempfile.TemporaryDirectory() as d, patch.object(uc, 'get') as getter:
            getter.return_value.json.return_value = ff
            file = str(Path(d) / 'history.json')
            count = uc.fill_ff_forecasts(cal['events'], self.now, file)
            self.assertEqual(count, 1)
            self.assertEqual(future['values'][0]['forecast'], 2.5)
            self.assertEqual(future['values'][1]['forecast'], 0.4)
            self.assertEqual(json.loads(Path(file).read_text())[0]['previous_forecast'], 0.3)
            self.assertEqual(uc.fill_ff_forecasts(cal['events'], self.now, file), 0)

    def test_fomc_rate_from_fed_statement_when_fred_is_late(self):
        cal = make_calendar(('us_rate', '2026-12-10', '2026-12-10T04:00'))
        ev = cal['events'][0]
        html = ('<p>The Committee decided to raise the target range for the federal funds rate '
                'by 1/4 percentage point to 4&nbsp;to 4-1/4 percent, in support of its goals.</p>')
        with patch.object(uc, 'fred', return_value={'2026-12-09': 4.0}), patch.object(uc.requests, 'get') as getter:
            getter.return_value.status_code = 200
            getter.return_value.text = html
            self.assertEqual(uc.us_values('us_rate', ev), {'rate': 4.25})
            self.assertIn('monetary20261209a.htm', getter.call_args[0][0])
        # FRED에 값이 있으면 보도자료는 읽지 않음
        with patch.object(uc, 'fred', return_value={'2026-12-10': 4.25}), patch.object(uc.requests, 'get') as getter:
            self.assertEqual(uc.us_values('us_rate', ev), {'rate': 4.25})
            getter.assert_not_called()
        # 문자 코드·특수 하이픈·분수 문자로 쓰여 있어도 읽음
        self.assertEqual(uc.fed_rate_from_text('target range for the federal funds rate to 4&#160;to 4&#8209;1/4 percent'), 4.25)
        self.assertEqual(uc.fed_rate_from_text('target range for the federal funds rate at 3\u00be to 4\u00bc percent'), 4.25)
        self.assertEqual(uc.fed_rate_from_text('target range for the federal funds rate\n<br>at 0 to\n1/4 percent'), 0.25)
        self.assertEqual(uc.fed_rate_from_text('maintain the target range for the federal funds rate at 3-3/4 to 4 percent'), 4.0)

    def test_validate_existing_data_schema(self):
        # 이 테스트만은 일부러 실제 데이터 파일을 검사합니다.
        calendar = json.loads((DATA / 'calendar.json').read_text(encoding='utf-8'))
        errors, warnings = validate(calendar, self.now)
        self.assertEqual(errors, [])
        self.assertIsInstance(warnings, list)

    def test_fomc_calendar(self):
        html = '<h2>2026 FOMC Meetings</h2><p>December 8-9*</p><h2>2027 FOMC Meetings</h2><p>January 26-27 March 16-17*</p>'
        rows = sc.get_fomc_candidates(html)
        self.assertTrue(any(r['release_kst'].startswith('2027-01-28T04:00') for r in rows))


if __name__ == '__main__':
    unittest.main()
