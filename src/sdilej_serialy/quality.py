"""Rank verified originals by language, resolution, then file size."""
from sdilej_serialy.media.models import LanguageTier, MatchTier
import re
from urllib.parse import urlsplit
from datetime import datetime

from sdilej_serialy.media.ranking import resolution_rank as sdk_resolution_rank

from .models import Episode
from .source_cache import stable_url

QUALITY_POLICY = 'original-media-v4'
SUBTITLE_POLICY = 'requested-english-original-czech-subtitles-v1'
SUBTITLE_SEASONS = frozenset({(581, 4)})
SLOVAK_POLICY = 'czech-preferred-slovak-fallback-v1'
AUTO_SUBTITLE_POLICY = 'verified-original-czech-subtitles-v2'
SUBTITLE_POLICIES = (SUBTITLE_POLICY, AUTO_SUBTITLE_POLICY)
# FastShare ranks Czech dubbing, then files marked with Czech subtitles, then
# any other language including an undetected one; the matched episode, its
# runtime and the usual media checks still apply.
ANY_LANGUAGE_POLICY = 'fastshare-ranked-language-v1'
ANY_LANGUAGE_RANKS = ('czech_subtitles', 'any_language')
NON_CZECH_POLICIES = (*SUBTITLE_POLICIES, SLOVAK_POLICY, ANY_LANGUAGE_POLICY)
CZECH_SUBTITLE_NAME = re.compile(r'(?<![a-z])(?:cz|cs|cesk\w*)[ ._-]*(?:tit|sub)|(?:tit|sub)\w*[ ._-]*(?:cz|cs)(?![a-z])',
                                 re.I)


def marked_czech_subtitles(candidate):
    """True when the file name announces Czech subtitles (a hint, not proof)."""
    return bool(CZECH_SUBTITLE_NAME.search(f'{candidate.filename or ""} {candidate.title or ""}'))


def any_language_eligible(row):
    """A ranked-language FastShare original: right episode, runtime and media."""
    selected, proof = row.get('selected', {}), row.get('language_selection', {})
    try:
        from .episodes import episode_match, runtime_acceptable
        from sdilej_serialy.media.models import Candidate
        episode = Episode.from_dict(row['episode'])
        candidate = Candidate.from_dict(selected)
        tier, _ = episode_match(episode, candidate.title)
        datetime.fromisoformat(proof['checked_at'])
        return (row.get('identity') == episode.identity and row.get('source_policy') == ANY_LANGUAGE_POLICY
                and tier in (MatchTier.STRONG, MatchTier.SOLID)
                and candidate.match_tier in (MatchTier.STRONG, MatchTier.SOLID)
                and runtime_acceptable(episode, candidate.duration_sec) and quality_acceptable(candidate)
                and str(candidate.source_id).startswith('fs-')
                and proof.get('policy') == ANY_LANGUAGE_POLICY and proof.get('rank') in ANY_LANGUAGE_RANKS
                and proof.get('source_id') == candidate.source_id)
    except (KeyError, TypeError, ValueError):
        return False


def slovak_eligible(row):
    """A Slovak fallback needs full Czech-absence evidence, never a name hint."""
    selected, proof = row.get('selected', {}), row.get('language_selection', {})
    try:
        from .episodes import episode_match, runtime_acceptable
        from sdilej_serialy.media.models import Candidate
        episode = Episode.from_dict(row['episode'])
        candidate = Candidate.from_dict(selected)
        tier, _ = episode_match(episode, candidate.title)
        checked = datetime.fromisoformat(proof['checked_at'])
        matching = (row.get('identity') == episode.identity
                    and tier in (MatchTier.STRONG, MatchTier.SOLID)
                    and runtime_acceptable(episode, candidate.duration_sec)
                    and checked.tzinfo is not None)
    except (KeyError, TypeError, ValueError):
        return False
    return (matching and row.get('source_policy') == SLOVAK_POLICY
            and selected.get('audio_language') == 'sk' and selected.get('language_tier') == 'slovak_audio'
            and (selected.get('language_probability') or 0) >= .65
            and selected.get('match_tier') in ('strong', 'solid')
            and all(isinstance(selected.get(k), (int, float)) and selected[k] > 0
                    for k in ('width', 'height', 'duration_sec', 'size_bytes'))
            and stable_url(selected.get('url', ''))
            and urlsplit(selected['url']).path.split('/')[1:2] == [selected.get('source_id')]
            and proof.get('policy') == SLOVAK_POLICY and proof.get('czech_search_complete') is True
            and proof.get('czech_found') is False and proof.get('checked_source_count', 0) > 0
            and proof.get('source_id') == selected.get('source_id')
            and proof.get('source_url') == selected.get('url')
            and proof.get('source_size_bytes') == selected.get('size_bytes')
            and re.fullmatch('[a-f0-9]{64}', proof.get('checked_sources_sha256', '')) is not None)


def audio_policy_fields(candidate):
    selection = getattr(candidate, '_language_selection', {})
    if selection.get('policy') == ANY_LANGUAGE_POLICY:
        return dict(source_policy=ANY_LANGUAGE_POLICY, language_selection=selection)
    return (dict(source_policy=SLOVAK_POLICY, language_selection=selection)
            if candidate.language_tier == LanguageTier.SLOVAK_AUDIO else {})


def resolution_rank(width, height=0):
    # Preserve the 4K tier for small encoder crops, including 3832-wide frames.
    if width >= 3800 or height >= 2120:
        return 5
    return sdk_resolution_rank(width, height)


def resolution_label(width, height=0):
    return {5: '4K', 4: '1440p', 3: '1080p', 2: '720p'}.get(resolution_rank(width, height), 'SD')


def subtitle_request(metadata):
    return (metadata.get('source_policy', SUBTITLE_POLICY) == SUBTITLE_POLICY
            and (metadata.get('series_id'), metadata.get('season')) in SUBTITLE_SEASONS)


def subtitled_eligible(row):
    metadata, selected, subtitles = row.get('episode', {}), row.get('selected', {}), row.get('subtitles', {})
    try:
        from .episodes import episode_match, runtime_acceptable
        from sdilej_serialy.media.models import Candidate
        episode = Episode.from_dict(metadata)
        candidate = Candidate.from_dict(selected)
        identity_matches = row.get('identity') == episode.identity
        tier, _ = episode_match(episode, candidate.title)
        matching_episode = tier in (MatchTier.STRONG, MatchTier.SOLID) and runtime_acceptable(episode, candidate.duration_sec)
    except (KeyError, TypeError, ValueError):
        return False
    return (row.get('source_policy') == SUBTITLE_POLICY
            and (metadata.get('series_id'), metadata.get('season')) in SUBTITLE_SEASONS
            and identity_matches and matching_episode and selected.get('language_tier') == 'foreign_audio'
            and selected.get('audio_language') == 'en' and (selected.get('language_probability') or 0) >= .65
            and selected.get('match_tier') in ('strong', 'solid')
            and all(isinstance(selected.get(k), (int, float)) and selected[k] > 0
                    for k in ('width', 'height', 'size_bytes', 'duration_sec'))
            and stable_url(selected.get('url', ''))
            and urlsplit(selected['url']).path.split('/')[1:2] == [selected.get('source_id')]
            and subtitles.get('language') == 'cs'
            and subtitles.get('source_id') == selected.get('source_id')
            and subtitles.get('source_url') == selected.get('url')
            and subtitles.get('source_size_bytes') == selected.get('size_bytes')
            and subtitles.get('full') is True and subtitles.get('cue_count', 0) >= 20
            and subtitles.get('end_ms', 0) >= selected['duration_sec'] * 500
            and re.fullmatch('[a-f0-9]{64}', subtitles.get('sha256', '')) is not None)


def above_sd(row):
    selected = row.get('selected', {})
    return resolution_rank(selected.get('width', 0), selected.get('height', 0)) > 1


def upload_eligible(row):
    if row.get('quality_policy') != QUALITY_POLICY:
        return False
    if row.get('source_policy') == SLOVAK_POLICY:
        return slovak_eligible(row)
    if row.get('source_policy') == ANY_LANGUAGE_POLICY:
        return any_language_eligible(row)
    if row.get('source_policy') == AUTO_SUBTITLE_POLICY:
        return fallback_eligible(row)
    if row.get('source_policy'):
        return subtitled_eligible(row)
    return row.get('selected', {}).get('language_tier') == 'czech_audio'


def current_upload_eligible(row):
    """Historical Slovak receipts remain valid; new transfers require Czech access."""
    return row.get('source_policy') != SLOVAK_POLICY and upload_eligible(row)


def fallback_eligible(row):
    from .episodes import episode_match, runtime_acceptable
    from .media.models import Candidate
    try:
        episode = Episode.from_dict(row['episode'])
        selected = row['selected']
        candidate = Candidate.from_dict(selected)
        subtitles, proof = row['subtitles'], row['language_selection']
        tier, _ = episode_match(episode, candidate.title)
        checked = datetime.fromisoformat(proof['checked_at'])
        if (row.get('identity') != episode.identity or tier not in (MatchTier.SOLID, MatchTier.STRONG)
                or candidate.match_tier not in (MatchTier.SOLID, MatchTier.STRONG)
                or candidate.audio_language in (None, '', 'cs')
                or candidate.language_tier not in (LanguageTier.FOREIGN_AUDIO, LanguageTier.SLOVAK_AUDIO)
                or (episode.original_language and candidate.audio_language != episode.original_language)
                or (candidate.language_probability or 0) < .65 or not quality_acceptable(candidate)
                or not runtime_acceptable(episode, candidate.duration_sec)
                or not stable_url(candidate.url)
                or urlsplit(candidate.url).path.split('/')[1:2] != [candidate.source_id]
                or checked.tzinfo is None or proof.get('identity') != episode.identity
                or proof.get('policy') != 'complete-czech-search-v1'
                or proof.get('czech_search_complete') is not True or proof.get('czech_found') is not False
                or proof.get('checked_source_count', 0) < 1
                or not re.fullmatch('[a-f0-9]{64}', proof.get('checked_sources_sha256', ''))
                or subtitles.get('language') != 'cs' or subtitles.get('full') is not True
                or subtitles.get('source_id') != candidate.source_id
                or subtitles.get('source_url') != candidate.url
                or subtitles.get('source_size_bytes') != candidate.size_bytes):
            return False
        if subtitles.get('method') == 'burned_in_ocr_verified':
            return (subtitles.get('visual_policy') == 'burned-in-czech-v1'
                    and subtitles.get('visual_status') == 'czech_burned_in_verified'
                    and subtitles.get('visual_language') == 'cs'
                    and subtitles.get('visual_language_confidence', 0) >= .9
                    and subtitles.get('visual_text_samples', 0) >= 3
                    and subtitles.get('visual_distinct_lines', 0) >= 3
                    and len(subtitles.get('visual_frame_sha256', [])) == 6
                    and all(re.fullmatch('[a-f0-9]{64}', h) for h in subtitles['visual_frame_sha256'])
                    and len(set(subtitles['visual_frame_sha256'])) >= 3)
        return (subtitles.get('cue_count', 0) >= 20
                and subtitles.get('end_ms', 0) >= candidate.duration_sec * 500
                and re.fullmatch('[a-f0-9]{64}', subtitles.get('sha256', '')) is not None)
    except (KeyError, ValueError, TypeError):
        return False


def quality_acceptable(candidate):
    # A fixed bitrate floor penalizes animation and efficient encodes, and
    # contradicts the requested smallest-file preference within a resolution.
    return (candidate.width > 0 and candidate.height > 0
            and bool(candidate.duration_sec and candidate.duration_sec > 0)
            and bool(candidate.size_bytes and candidate.size_bytes > 0))


def rank_candidates(candidates):
    accepted = [c for c in candidates if c.match_tier in (MatchTier.STRONG, MatchTier.SOLID)
                and c.language_tier != LanguageTier.UNKNOWN and c.width > 0 and quality_acceptable(c)]
    return sorted(accepted, key=lambda c: (int(c.language_tier),
                  -resolution_rank(c.width, c.height), c.size_bytes or 0, c.source_id))
