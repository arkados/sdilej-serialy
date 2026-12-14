from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from sdilej_serialy import series_probe
from sdilej_serialy.search_health import SearchUnavailable

NOW = datetime(2026, 12, 14, 12, tzinfo=UTC)


def row(series_id, title, original, language='en', season=1, episode=1):
    return dict(series_id=series_id, series_title=title, series_original_title=original,
                season=season, episode=episode, episode_id=series_id * 100 + episode,
                original_language=language)


class Provider:
    def __init__(self, names):
        self.names, self.queries = names, []

    def _api_search(self, term, page):
        self.queries.append((term, page))
        if self.names is None:
            raise SearchUnavailable('quiet window')
        return [SimpleNamespace(title=t) for t in self.names.get(term, ())], 1, {}


TRABANT = row(2239, 'Trabantem Jižní Amerikou', 'Trabantem Jižní Amerikou', 'cs')
DEXTER = row(609, 'Dexter', 'Dexter')
FOREIGN = row(77, 'Ztracený svět', 'Lost World')


def test_czech_files_are_recognized_by_label_or_translated_title():
    assert series_probe.czech_file(DEXTER, 'Dexter S02E07 CZ dabing.mkv')
    assert series_probe.czech_file(FOREIGN, 'Ztraceny svet 05.avi')
    assert series_probe.czech_file(FOREIGN, 'Lost World S01E05 720p.mkv') is False
    assert series_probe.czech_file(FOREIGN, 'Ztraceny svet S01E05 CZ titulky.mkv') is False
    assert series_probe.czech_file(DEXTER, 'Dexterova laborator S01E01 CZ.avi') is None


def test_schedule_prioritizes_czech_and_defers_foreign_series_without_czech_files():
    provider = Provider({'dexter': ['Dexter S01E01 CZ dabing.mkv'],
                         'ztraceny svet': [], 'lost world': ['Lost World S01E01 ENG.mkv'],
                         'trabantem jizni amerikou': []})
    records = {}
    czech, deferred = series_probe.schedule(provider, records, [DEXTER, FOREIGN, TRABANT], NOW)
    assert czech == {609}
    # Domestic series are never deferred by a missing search result.
    assert deferred == {77}
    assert records['77']['matched'] == 1 and records['77']['czech'] == 0
    # Fresh records are reused without another search.
    provider.queries.clear()
    assert series_probe.schedule(provider, records, [DEXTER, FOREIGN], NOW + timedelta(days=1)) == ({609}, {77})
    assert provider.queries == []
    # The deferral expires and the series is searched again.
    series_probe.schedule(provider, records, [FOREIGN], NOW + timedelta(days=8))
    assert provider.queries == [('ztraceny svet', 1), ('lost world', 1)]


def test_proven_series_are_not_deferred_and_budget_bounds_searches():
    provider = Provider({})
    records = {}
    czech, deferred = series_probe.schedule(provider, records, [DEXTER, FOREIGN], NOW,
                                            budget=1, proven={609})
    assert (czech, deferred) == (set(), set())
    assert list(records) == ['609']


def test_unavailable_search_stops_probing_without_failing():
    records = {}
    assert series_probe.schedule(Provider(None), records, [DEXTER], NOW) == (set(), set())
    assert records == {}


def test_series_files_must_name_an_episode_of_the_series():
    bluey = row(5, 'Blue', 'Bluey')
    assert series_probe.czech_file(bluey, 'Blue Bluey S03E49 - Cedule  HD CZ dabing.mkv')
    # A short title inside an unrelated name is no file of the series.
    assert series_probe.czech_file(bluey, 'Bianca Blue Ddx.mp4') is None
    assert series_probe.czech_file(bluey, '155 Anna Blue.mp4') is None
    assert series_probe.czech_file(bluey, 'Blue Velvet (1986) CZ dabing.avi') is None
    war = row(3851, 'Druhá světová válka v barvě', 'World War II in HD Colour')
    assert series_probe.czech_file(war, '3.Druhá světová válka v barvě.avi')
    assert series_probe.czech_file(war, 'Druhá světová válka v barvě - díl 2 - Blesková válka.mkv')
