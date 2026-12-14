import pytest
from sdilej_serialy.episodes import episode_match, runtime_acceptable
from sdilej_serialy.models import Episode
from sdilej_serialy.media.models import MatchTier


def planet(number=2):
    return Episode(1,5964,'Zázračná planeta II','Planet Earth II',1,number)


@pytest.mark.parametrize('title',[
    'Zázračná planeta II - 02 Pohoří.mkv',
    'Planet Earth S2E02 Pohoří (Zázračná planeta II 2016) 720p AC3 Cz.mkv',
    'Zázračná planeta 2-02 Pohoří (Planet Earth II 2016) 720p AC3 Cz.mkv',
])
def test_verified_planet_numbering_aliases(title):
    tier,evidence=episode_match(planet(),title)
    assert tier==MatchTier.STRONG
    assert evidence['numbering_alias']==title


@pytest.mark.parametrize('title',[
    'Zázračná planeta II - 05 Pláně.mkv',
    'Zázračná planeta II - 02 Džungle.mkv',
    'Zázračná planeta II - 02 03 Pohoří.mkv',
    'Planet Earth S2E02 Pohoří.mkv',
    'Planet Earth S2E02 Pohoří (Planet Earth II) S2E03.mkv',
    'Zázračná planeta - 2-02 Sněhová koule (Miracle Planet II 2005).mkv',
])
def test_aliases_do_not_accept_wrong_series_or_episodes(title):
    assert episode_match(planet(),title)[0]==MatchTier.REJECT


def test_bare_numbers_are_not_guessed_for_other_series():
    item=Episode(1,3,'Test','Test',1,2)
    assert episode_match(item,'Test - 02 Hory.mkv')[0]==MatchTier.REJECT


def test_sequel_alias_does_not_match_original_series():
    item=Episode(1,3,'Zázračná planeta','Planet Earth',1,2)
    assert episode_match(item,'Zázračná planeta II - 02 Pohoří.mkv')[0]==MatchTier.REJECT


def single_season(title, number, size, original=None, season_count=1):
    return Episode(1, 2239, title, original or title, 1, number,
                   season_count=season_count, season_size=size)


def ww2(number, **kwargs):
    return single_season('Druhá světová válka v barvě', number, 13,
                         'World War II in HD Colour', **kwargs)


def trabant(number, **kwargs):
    return single_season('Trabantem Jižní Amerikou', number, 12, **kwargs)


# Real FastShare names of single-season series: seasonless codes, bare
# numbers and "episode of total" forms.
@pytest.mark.parametrize('episode,title', [
    (trabant(6), 'Trabantem Jižní Amerikou E06 - Kam vyjede trabant.mp4'),
    (trabant(2), 'Trabantem Jizní Amerikou EP02 Válka o razítka (2014) 720p AC3 Cz.mkv'),
    (trabant(6), 'Trabantem.Jizni.Amerikou.2014.E06.Kam.vyjede.trabant.WEB-DL.720p.x264.CZ.mkv'),
    (trabant(12), 'Trabantem Jižní Amerikou 12.avi'),
    (trabant(6), 'Trabantem Jižní Amerikou-06 Kam vyjede trabant (2014) 720p AC3 Cz.mkv'),
    (trabant(7), 'Trabantem Jižní Amerikou 7.díl (2014) 720pHD.mp4'),
    (trabant(5), 'Trabantem Jižní Amerikou 05.díl (2014) 720pHD.mp4'),
    (trabant(6), 'Trabantem Jižní Amerikou S01E06-12 2014 CZ dab 1080p - Kam vyjede trabant.mp4'),
    (trabant(12), 'Trabantem Jižní Amerikou S01E12-12 2014 CZ dab 1080p - Až na konec světa.mp4'),
    (ww2(12), 'Druhá světová válka v barvě E12.mp4'),
    (ww2(2), 'Druhá světová válka v barvě - díl 2 - Blesková válka.mkv'),
    (ww2(10), 'Druhá-světová-válka-v-barvě_10.AVI'),
    (ww2(5), 'Druhá světová válka v barvě 05. Rudý úsvit.mp4'),
    (ww2(2), 'Druhá světová válka v barvě 02-Blesková válka.avi'),
    (ww2(12), 'Druhá světová válka v barvě - 12 Vitezstvi v Evrope (2009).avi'),
    (ww2(11), 'druha-svetova-valka-v-barve-11-ostrovni-valka.avi'),
    (ww2(3), '3.Druhá světová válka v barvě.avi'),
    # Shapes the user confirmed on FastShare (issue 1189).
    (ww2(1), 'Druha svetova valka v barve S01E01.mkv'),
    (ww2(6), 'Druhá světová válka v barvě E06.mp4'),
    (ww2(1), 'Druhá světová válka v barvě - díl 1 - Přicházející bouře.mkv'),
    (ww2(11), 'Druhá-světová-válka-v-barvě_11.AVI'),
    (ww2(1), '1 Druhá světová válka v barvě.avi'),
    (ww2(3), '3 Druhá světová válka v barvě.avi'),
    (ww2(4), '4 Druhá světová válka v barvě.avi'),
])
def test_single_season_release_numbering(episode, title):
    assert episode_match(episode, title)[0] == MatchTier.STRONG


@pytest.mark.parametrize('episode,title', [
    # Another episode, a number past the season or no number at all.
    (trabant(5), 'Trabantem Jižní Amerikou E06 - Kam vyjede trabant.mp4'),
    (trabant(5), 'Trabantem Jižní Amerikou S01E06-12 2014 CZ dab 1080p - Kam vyjede trabant.mp4'),
    (ww2(4), 'Druhá světová válka v barvě - Hitlerův výpad na východ .avi'),
    (ww2(4), '3 Druhá světová válka v barvě.avi'),
    (ww2(10), 'Druhá-světová-válka-v-barvě_11.AVI'),
    (ww2(2), 'Druha svetova valka v barve S01E01.mkv'),
    (trabant(1), 'Trabantem Jižní Amerikou (2014) Dokument DVB TV.mkv'),
    (trabant(12), 'Trabantem Jižní Amerikou 13.avi'),
    # A two-episode file is still not one episode.
    (trabant(6), 'Trabantem Jižní Amerikou E06 E07.mp4'),
    # Multi-season series keep requiring an explicit season.
    (trabant(6, season_count=2), 'Trabantem Jižní Amerikou E06 - Kam vyjede trabant.mp4'),
    (trabant(12, season_count=2), 'Trabantem Jižní Amerikou 12.avi'),
    # Without the catalog layout nothing is guessed.
    (Episode(1, 2239, 'Trabantem Jižní Amerikou', None, 1, 12), 'Trabantem Jižní Amerikou 12.avi'),
])
def test_single_season_numbering_rejects_other_episodes(episode, title):
    assert episode_match(episode, title)[0] not in (MatchTier.STRONG, MatchTier.SOLID)


def test_episode_of_total_needs_season_size():
    # A range "S01E06-08" is still two or more episodes, never episode 6.
    assert episode_match(trabant(6), 'Trabantem Jižní Amerikou S01E06-08.mkv')[0] not in (MatchTier.STRONG, MatchTier.SOLID)
    tier, evidence = episode_match(trabant(6, season_count=3),
                                   'Trabantem Jižní Amerikou S01E06-12 2014 CZ dab 1080p.mp4')
    assert tier == MatchTier.STRONG and evidence['episode_of_total'] == 12


def test_catalog_layout_records_seasons_and_sizes():
    from sdilej_serialy.replenish import with_catalog_layout
    rows = with_catalog_layout([dict(series_id=1, season=1, episode=n) for n in (1, 2, 3)]
                               + [dict(series_id=2, season=s, episode=1) for s in (1, 2)])
    assert [(r['season_count'], r['season_size']) for r in rows] == [(1, 3)] * 3 + [(2, 1)] * 2
    episode = Episode.from_dict(dict(rows[0], episode_id=1, series_title='X'))
    assert (episode.season_count, episode.season_size) == (1, 3)
    assert Episode.from_dict(episode.to_dict()) == episode


def test_single_season_runtime_separates_episode_from_film():
    from sdilej_serialy.episodes import runtime_acceptable
    # Druhá světová válka v barvě: 13 episodes of about 50 minutes. A bare
    # "3 Druhá světová válka v barvě" film-length upload is not an episode.
    episode = Episode(1, 3851, 'Druhá světová válka v barvě', 'World War II in HD Colour', 1, 3,
                      runtime_min=50, season_count=1, season_size=13)
    assert episode_match(episode, '3 Druhá světová válka v barvě.avi')[0] == MatchTier.STRONG
    assert runtime_acceptable(episode, 51 * 60)
    assert not runtime_acceptable(episode, 95 * 60)


def test_older_matcher_misses_of_single_season_series_are_retried_once():
    from datetime import UTC, datetime, timedelta
    from sdilej_serialy import replenish
    now = datetime(2026, 12, 14, 22, 30, tzinfo=UTC)
    # Production record of "Druhá světová válka v barvě" E02 from the old
    # matcher: 0 accepted names, a daily backoff until the next evening.
    miss = dict(status='deferred', reason='no_matches', preparation_revision=5,
                search_recovery_revision=2, consecutive_failures=1,
                at=(now - timedelta(hours=3)).isoformat(),
                retry_after=(now + timedelta(hours=21)).isoformat())
    single = dict(series_id=3851, season=1, episode=2, season_count=1, season_size=13)
    assert replenish.preparation_due(miss, single, None, now)
    # Revision 1 matched single-season names only: a multi-season miss waits
    # unless it was a FastShare search, which revision 2 repeats with the
    # seasonless queries and the season in words for every series.
    multi = dict(single, season_count=3)
    assert not replenish.preparation_due(miss, multi, None, now)
    fastshare_miss = dict(miss, search_evidence=[dict(path='/api/api_kodi.php', query_kind='api_search',
                                                      page=1, parsed_candidates=0, total_pages=1)])
    for revision in (0, 1):
        assert replenish.preparation_due(dict(fastshare_miss, matcher_revision=revision), multi, None, now)
    assert not replenish.preparation_due(dict(fastshare_miss, matcher_revision=2), multi, None, now)
    # Once searched with the current matcher, an empty result waits again.
    current = dict(miss, matcher_revision=replenish.MATCHER_REVISION)
    assert not replenish.preparation_due(current, single, None, now)
    # Other failures keep their own policies.
    assert not replenish.preparation_due(dict(miss, reason='verified_non_czech'), single, None, now)


# Every video file of the user's FastShare search for "druha svetova valka
# v barve" (https://fastshare.cloud/druha-svetova-valka-v-barve/s, 2026-12-14):
# episode, duration shown by FastShare and the file name (issue 1189).
WW2_FASTSHARE_SEARCH = [
    ( 1, '51:14', 'Druha svetova valka v barve S01E01.mkv'),
    (12, '51:20', 'Druhá světová válka v barvě E12.mp4'),
    (13, '51:17', 'Druhá světová válka v barvě E13.mp4'),
    ( 2, '51:18', 'Druhá světová válka v barvě - díl 2 - Blesková válka.mkv'),
    (10, '51:17', 'Druhá-světová-válka-v-barvě_10.AVI'),
    ( 8, '51:18', 'Druhá světová válka v barvě E08.mp4'),
    ( 9, '51:16', 'Druhá světová válka v barvě E09.mp4'),
    ( 7, '51:14', 'Druhá světová válka v barvě E07.mp4'),
    ( 6, '51:18', 'Druhá světová válka v barvě E06.mp4'),
    (11, '51:17', 'druha-svetova-valka-v-barve-11-ostrovni-valka.avi'),
    ( 3, '51:18', '3 Druhá světová válka v barvě.avi'),
    (11, '51:18', 'Druhá-světová-válka-v-barvě_11.AVI'),
    ( 1, '51:15', 'Druhá světová válka v barvě - díl 1 - Přicházející bouře.mkv'),
    ( 4, '51:17', '4 Druhá světová válka v barvě.avi'),
    ( 1, '51:15', '1 Druhá světová válka v barvě.avi'),
    ( 2, '51:17', '2 Druhá světová válka v barvě.avi'),
    ( 5, '51:18', '5 Druhá světová válka v barvě.avi'),
    ( 8, '51:18', 'Druhá-světová-válka-v-barvě_08.AVI'),
    ( 9, '51:17', 'Druhá-světová-válka-v-barvě_09.AVI'),
    ( 7, '51:14', 'Druhá-světová-válka-v-barvě_07.AVI'),
    ( 1, '51:15', 'Druhá světová válka v barvě E01.mp4'),
    ( 3, '51:18', 'Druhá světová válka v barvě E03.mp4'),
    ( 4, '51:17', 'Druhá světová válka v barvě E04.mp4'),
    (10, '51:17', 'Druhá světová válka v barvě E10.mp4'),
    ( 7, '51:17', 'Druha svetova valka v barve S01E07.mkv'),
    ( 6, '51:20', 'Druha svetova valka v barve S01E06.mkv'),
    (12, '51:23', 'Druhá světová válka v barvě s01e12.mkv'),
    ( 2, '51:16', 'Druhá světová válka v barvě E02.mp4'),
    ( 6, '51:17', 'druha-svetova-valka-v-barve-06-stredomori-a-severni-afrika.avi'),
    ( 2, '51:18', 'Druhá světová válka v barvě 02-Blesková válka.avi'),
    ( 2, '51:18', 'Druhá světová válka v barvě, 02of13 Blesková válka.flv'),
    ( 2, '51:19', 'Druhá světová válka v barvě 02 Blesková válka.mp4'),
]


@pytest.mark.parametrize('number, duration, title', WW2_FASTSHARE_SEARCH)
def test_user_search_names_of_world_war_ii_in_colour(number, duration, title):
    minutes, seconds = map(int, duration.split(':'))
    episode = Episode(1, 3851, 'Druhá světová válka v barvě', 'World War II in HD Colour', 1, number,
                      runtime_min=50, season_count=1, season_size=13)
    assert episode_match(episode, title)[0] == MatchTier.STRONG
    from sdilej_serialy.episodes import runtime_acceptable
    assert runtime_acceptable(episode, minutes * 60 + seconds)
    others = [other for other in range(1, 14) if other != number
              and episode_match(ww2(other), title)[0] != MatchTier.REJECT]
    assert others == []


@pytest.mark.parametrize('episode, title', [
    # The total must be the catalog's season length.
    (ww2(2), 'Druhá světová válka v barvě, 02of10 Blesková válka.flv'),
    (ww2(2), 'Druhá světová válka v barvě, 14of13 Blesková válka.flv'),
    # A longer series' "of" numbering stays unmatched.
    (single_season('Druhá světová válka v barvě', 2, 13, season_count=2),
     'Druhá světová válka v barvě, 02of13 Blesková válka.flv'),
])
def test_episode_of_season_total_needs_the_single_season_layout(episode, title):
    assert episode_match(episode, title)[0] == MatchTier.REJECT


def test_episode_of_season_total_in_czech():
    assert episode_match(ww2(2), 'Druhá světová válka v barvě 2 z 13.avi')[0] == MatchTier.STRONG


def northern_exposure(number=1):
    # Zapadakov: six seasons, the first one eight episodes of about 46 min.
    return Episode(1, 3911, 'Zapadákov', 'Northern Exposure', 1, number,
                   runtime_min=46, season_count=6, season_size=8)


@pytest.mark.parametrize('title', [
    'Zapadákov 01 (1x01) Aljašské stipendium',
    'Zapadákov 01 (1x01) Aljašské stipendium.avi',
    'Zapadakov 01 [1x01] Aljasske stipendium.mkv',
])
def test_running_index_that_repeats_the_bracketed_code(title):
    tier, evidence = episode_match(northern_exposure(), title)
    assert tier == MatchTier.STRONG
    assert evidence['redundant_index'] == 1
    assert runtime_acceptable(northern_exposure(), 46 * 60)


@pytest.mark.parametrize('episode,title', [
    # Another number before the code is a conflict, not a repeated index.
    (northern_exposure(1), 'Zapadákov 02 (1x01) Aljašské stipendium.avi'),
    (northern_exposure(2), 'Zapadákov 01 (1x01) Aljašské stipendium.avi'),
    (northern_exposure(2), 'Zapadákov 02 (1x01) Aljašské stipendium.avi'),
    # Only a bracketed code directly after "alias index" qualifies.
    (northern_exposure(1), 'Zapadákov 01 1x01 Aljašské stipendium.avi'),
    (northern_exposure(1), '01 Zapadákov (1x01) Aljašské stipendium.avi'),
    (northern_exposure(1), 'Zapadákov Alaska 01 (1x01).avi'),
    # A seasonless code needs a documented single-season layout.
    (northern_exposure(1), 'Zapadákov E01.avi'),
    (northern_exposure(1), 'Zapadákov 01-08.avi'),
])
def test_conflicting_or_unbracketed_index_is_rejected(episode, title):
    assert episode_match(episode, title)[0] == MatchTier.REJECT


def test_seasonless_code_without_season_length_is_rejected():
    item = Episode(1, 2239, 'Trabantem Jižní Amerikou', 'Trabantem Jižní Amerikou', 1, 6,
                   season_count=1, season_size=None)
    assert episode_match(item, 'Trabantem Jižní Amerikou E06.avi')[0] == MatchTier.REJECT


@pytest.mark.parametrize('episode,title', [
    # Sequel series and other titles sharing the episode number.
    (Episode(1, 195, 'Arabela', 'Arabela', 1, 14, season_count=1, season_size=26),
     'Arabela se vrací E14.avi'),
    (Episode(1, 195, 'Arabela', 'Arabela', 1, 14, season_count=1, season_size=26),
     'Arabela se vrací 14 (1x14).avi'),
    (Episode(1, 998, 'Zázračná planeta', 'Planet Earth', 1, 2, season_count=1, season_size=11),
     'Planeta Život 02 (1x02).avi'),
    (Episode(1, 998, 'Zázračná planeta', 'Planet Earth', 1, 2, season_count=1, season_size=11),
     'Planeta Život S01E02.avi'),
    (Episode(1, 998, 'Zázračná planeta', 'Planet Earth', 1, 2, season_count=1, season_size=11),
     'Afrika 02 (1x02).mkv'),
    (Episode(1, 7798, 'Jeden musí z kola ven', 'Tinker Tailor Soldier Spy', 1, 1,
             season_count=1, season_size=7), 'JAG 01 (1x01).avi'),
    # The 2011 film is no episode of the 1979 series.
    (Episode(1, 7798, 'Jeden musí z kola ven', 'Tinker Tailor Soldier Spy', 1, 1,
             season_count=1, season_size=7), 'Jeden musí z kola ven (2011).avi'),
    (Episode(1, 7798, 'Jeden musí z kola ven', 'Tinker Tailor Soldier Spy', 1, 1,
             season_count=1, season_size=7), 'Jeden musí z kola ven 2011 CZ dabing.avi'),
])
def test_other_series_and_films_stay_rejected(episode, title):
    assert episode_match(episode, title)[0] == MatchTier.REJECT


def test_heartland_episode_of_season_total_stays_strong():
    item = Episode(1, 1582, 'Ranč Heartland', 'Heartland', 1, 9, season_count=18, season_size=13)
    tier, evidence = episode_match(item, 'Ranč Heartland S01E09-13.avi')
    assert tier == MatchTier.STRONG
    assert evidence['episode_of_total'] == 13


# The user's FastShare search "arabela e14" (https://fastshare.cloud/arabela-e14/s,
# 2026-12-14) lists only the 1993 sequel "Arabela se vraci"; "arabela 04"
# shows how both series name their episodes (issue 1189).
ARABELA_FASTSHARE_SEARCH = [
    'Arabela se vrací - (1993) E14 CZ 1080p - Podvodný sňatek.mkv',
    'Arabela se vrací (1993) E14 CZ 1080p - Podvodný sňatek.mkv',
    'Arabela se vraci aneb Rumburak kralem Rise pohadek - Podvodný sňatek (E14).mkv',
]


def arabela(number, *, season_size=26):
    # The catalog lists 26 episodes of Arabela (TMDB 17784) in one season.
    return Episode(1, 195, 'Arabela', 'Arabela', 1, number, runtime_min=29, season_count=1,
                   season_size=season_size)


def arabela_returns(number, title=None):
    return Episode(1, 9761, 'Arabela se vrací aneb Rumburak králem Říše pohádek', None, 1, number,
                   title=title, runtime_min=30, season_count=1, season_size=25)


@pytest.mark.parametrize('name', ['Arabela e14', 'Arabela E14 CZ 1080p.mkv', 'Arabela 14.avi',
                                  'Arabela 14dil.mkv', 'Arabela dil14.mkv', 'Arabela - 14. díl.mp4'])
def test_episode_named_without_season_matches_its_single_season_episode(name):
    assert episode_match(arabela(14), name)[0] == MatchTier.STRONG
    assert episode_match(arabela(4), name)[0] == MatchTier.REJECT
    # An episode past the season's length is no episode of the series.
    assert episode_match(arabela(14, season_size=13), name)[0] == MatchTier.REJECT


@pytest.mark.parametrize('name', ARABELA_FASTSHARE_SEARCH)
def test_arabela_returns_files_match_the_sequel_and_never_arabela(name):
    assert episode_match(arabela_returns(14, 'Podvodný sňatek'), name)[0] == MatchTier.STRONG
    assert episode_match(arabela_returns(4, 'Arafon'), name)[0] == MatchTier.REJECT
    assert episode_match(arabela(14), name)[0] == MatchTier.REJECT


def test_running_numbers_of_the_1980_series_stay_with_it():
    for name in ('Arabela 04 - Jezevčík Karel Majer (1980) 1080p.mp4', 'Arabela 04 díl-CZ-Nicole.mp4',
                 'Arabela-•-04 -díl-•-Jezevčík-Karel-Majer.avi', 'ARABELA_04 _Jezevcik_pan_majer_1980_CZ.mp4',
                 'Arabela (1980) E04 BluRay 1080p - Jezevčík Karel Majer.mkv'):
        assert episode_match(arabela(4), name)[0] == MatchTier.STRONG, name
        assert episode_match(arabela_returns(4, 'Arafon'), name)[0] == MatchTier.REJECT, name
    for name in ('Arabela se vrací 04 - Arafon.avi', 'Arabela se vrací 04-1993 Arafon.mkv'):
        assert episode_match(arabela(4), name)[0] == MatchTier.REJECT, name
        assert episode_match(arabela_returns(4, 'Arafon'), name)[0] == MatchTier.STRONG, name


def test_multi_season_episode_without_season_code_needs_the_season_in_words():
    for name in ('Zapadákov 1. řada E05.avi', 'Zapadákov 1.serie 05.avi', 'Zapadakov Season 1 Episode 5.mkv'):
        assert episode_match(northern_exposure(5), name)[0] == MatchTier.STRONG, name
        assert episode_match(Episode(1, 3911, 'Zapadákov', 'Northern Exposure', 2, 5, runtime_min=46,
                                     season_count=6, season_size=8), name)[0] == MatchTier.REJECT, name
    for name in ('Zapadákov E05.avi', 'Zapadákov 05.avi', 'Zapadákov 2. řada E05.avi',
                 'Zapadákov 1. řada 2. řada E05.avi'):
        assert episode_match(northern_exposure(5), name)[0] == MatchTier.REJECT, name


def test_single_season_name_with_another_season_in_words_is_rejected():
    assert episode_match(arabela(4), 'Arabela 2. série 04.avi')[0] == MatchTier.REJECT
    assert episode_match(arabela(4), 'Arabela 1. série 04.avi')[0] == MatchTier.STRONG


def test_fastshare_search_path_is_the_api_endpoint():
    from urllib.parse import urlsplit
    from sdilej_serialy import replenish
    from sdilej_serialy.media import fastshare
    assert replenish.FASTSHARE_SEARCH_PATH == urlsplit(fastshare.API_URL).path


def test_production_arabela_miss_is_searched_again_after_the_fix():
    from datetime import UTC, datetime
    from sdilej_serialy import replenish
    # state/fastshare-preparation.json 195:1:14 on 2026-12-14 (two aliases,
    # code and title queries), deferred until the next evening.
    record = {'at': '2026-12-14T21:52:10.760933+00:00', 'status': 'deferred', 'preparation_revision': 5,
              'reason': 'no_matches', 'consecutive_failures': 1,
              'retry_after': '2026-12-15T21:52:23.363230+00:00',
              'search_evidence': [dict(path='/api/api_kodi.php', query_kind='api_search', page=1,
                                       parsed_candidates=1, total_pages=1)]}
    metadata = dict(series_id=195, season=1, episode=14, season_count=1, season_size=26)
    now = datetime(2026, 12, 14, 23, 0, tzinfo=UTC)
    assert replenish.preparation_due(record, metadata, None, now)
    assert not replenish.preparation_due(dict(record, matcher_revision=replenish.MATCHER_REVISION),
                                         metadata, None, now)
