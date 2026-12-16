import pytest

from sdilej_serialy import replenish
from sdilej_serialy.episodes import AudioDeferred, EpisodeSourceProvider
from sdilej_serialy.media.models import LanguageTier
from test_episodes import candidate, episode, provider_with


class CountingDetector:
    seconds = 30
    calls = 0

    def detect(self, url):
        type(self).calls += 1
        return 'cs', .99


def test_fast_lane_never_samples_audio_and_parks_the_episode(monkeypatch):
    CountingDetector.calls = 0
    hd = candidate('hd', height=1080, size_bytes=100, language=LanguageTier.FOREIGN_AUDIO)
    provider = provider_with(monkeypatch, [hd], lambda ep, c: c)
    provider.detector = CountingDetector()
    monkeypatch.undo()
    monkeypatch.setattr(provider, 'search', lambda _e: [hd])
    monkeypatch.setattr(provider, '_inspect', lambda _e, c: c)
    provider.audio_cache_only = True
    assert provider.discover(episode()) is None
    assert provider.last_outcome == 'audio_deferred'
    assert CountingDetector.calls == 0


def test_audio_deferred_is_raised_by_verification_without_a_cached_verdict():
    provider = EpisodeSourceProvider(__import__('requests').Session(), detector=CountingDetector(), request_gap_seconds=0)
    provider.audio_cache_only = True
    with pytest.raises(AudioDeferred):
        provider._verify_language(episode(), candidate('x', height=1080, size_bytes=1,
                                                       language=LanguageTier.FOREIGN_AUDIO))
    provider.audio_cache_only = False
    assert provider.audio_cache_only is False


def test_slow_lane_takes_only_parked_episodes_oldest_first():
    def meta(n):
        return dict(episode().to_dict(), episode=n)
    a, b, c = meta(1), meta(2), meta(3)
    records = {
        replenish.Episode.from_dict(a).identity: dict(reason='audio_deferred', at='2026-12-16T02:00:00+00:00'),
        replenish.Episode.from_dict(b).identity: dict(reason='no_matches', at='2026-12-16T01:00:00+00:00'),
        replenish.Episode.from_dict(c).identity: dict(reason='audio_deferred', at='2026-12-16T01:30:00+00:00'),
    }
    assert list(replenish.slow_lane_order([a, b, c], records)) == [c, a]


def test_only_the_slow_lane_may_sample_audio(monkeypatch):
    class Provider:
        fast_slow_lanes = True
        audio_cache_only = None
    seen = []

    def fake_discover(task_provider, task):
        seen.append(task_provider.audio_cache_only)
        raise RuntimeError('stop')
    provider = Provider()
    meta = episode().to_dict()
    for lane in (None, replenish.SLOW_LANE):
        try:
            replenish.inspect_preparation(provider, (dict(meta, _lane=lane) if lane else meta, None, {}, []))
        except Exception:
            pass
        seen.append(provider.audio_cache_only)
    assert seen == [True, False]


def test_fast_slow_lanes_stay_off_for_fastshare_until_they_beat_the_single_pass():
    from sdilej_serialy.fastshare_source import FastShareEpisodeProvider
    assert FastShareEpisodeProvider.fast_slow_lanes is False


def test_episodes_parked_for_audio_are_retried_when_the_lanes_are_off():
    from datetime import UTC, datetime
    record = dict(reason='audio_deferred', retry_after='2999-01-01T00:00:00+00:00')
    assert replenish.preparation_retry_due(record, datetime.now(UTC))
