"""Approved FastShare lookup rules and their deterministic validator.

A rule names one more series title, for one catalog series and season, under
which FastShare uploads are named. It is data, never code: the episode
matcher stays the only authority over identity. Each rule carries example
files that must reproduce through the matcher, so an approval is evidence,
not trust. Proposals (``rules/proposals/``) come from the local lookup agent
and have no effect until a reviewed pull request promotes them here.

Templates (the matcher path every example must take):

* ``code``: "<alias> S01E05" or "<alias> 1x05";
* ``single_season``: "<alias> E05" or "<alias> 05", only for a catalog
  series with a single season. No season is ever assumed.
* a series numbering (``series_patterns.TEMPLATES``): ``season_episode``
  ("<alias> 2. serie 5. dil"), ``hundreds`` ("<alias> 205"), ``running``
  (one number across seasons, by the catalog layout) or ``fixed_season``
  (only the episode number, for the rule's season). The shape of the names
  is read from the examples; the rule applies to every name of that shape.
"""
from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from dataclasses import replace
from pathlib import Path

from .episodes import episode_match, normalize, runtime_acceptable, series_aliases
from .media.models import MatchTier
from .models import Episode
from . import series_patterns

RULES_PATH = 'rules/fastshare-lookup.json'
PROPOSALS_DIR = 'rules/proposals'
SCHEMA_VERSION = 1
NUMBERING_TEMPLATES = series_patterns.TEMPLATES
TEMPLATES = ('code', 'single_season') + NUMBERING_TEMPLATES
STATUSES = ('active', 'retired')
RULE_FIELDS = {'key', 'source', 'series_id', 'season', 'release_group', 'template', 'alias', 'examples',
               'evidence', 'status', 'catalog_title'}
EXAMPLE_FIELDS = {'identity', 'source_id', 'title', 'duration_sec'}
ALIAS_RE = re.compile(r"^[^\W\d_][\w .,'&:!?()-]{1,79}$")
SOURCE_ID_RE = re.compile(r'^fs-\d{1,12}$')
ACCEPTED = (MatchTier.STRONG, MatchTier.SOLID)


def word_subsequence(short: str, title: str) -> bool:
    words = iter(title.split())
    return bool(short) and all(word in words for word in short.split())


def median_runtime(rows) -> int | None:
    known = sorted(int(r['runtime_min']) for r in rows if r.get('runtime_min'))
    return known[len(known) // 2] if known else None


def rule_patterns(rule: dict, sizes: dict[int, int]) -> list:
    """The lookup_patterns a numbering rule attaches; empty for other rules."""
    if rule.get('template') not in NUMBERING_TEMPLATES or not sizes:
        return []
    aliases = [normalize(rule['alias'])]
    shapes = []
    for example in rule.get('examples', ()):
        reading = series_patterns.read_title(aliases, str(example.get('title') or ''))
        if reading and reading.shape not in shapes:
            shapes.append(reading.shape)
    season = int(rule['season']) if rule['template'] == 'fixed_season' else 0
    layout = [[int(k), int(v)] for k, v in sorted(sizes.items())]
    return [[shape, rule['template'], season, layout] for shape in shapes]


def rule_key(series_id, season, release_group) -> str:
    return f'fastshare:{int(series_id)}:{int(season)}:{release_group}'


class LookupRules:
    def __init__(self, rules=(), rejected=(), sizes=None):
        self.rules = [r for r in rules if r.get('status') == 'active']
        self.rejected = list(rejected)
        self.sizes = sizes or {}
        self.by_series = defaultdict(list)
        for rule in self.rules:
            self.by_series[int(rule['series_id'])].append(rule)

    @classmethod
    def load(cls, root, catalog=None) -> 'LookupRules':
        """Approved rules; with a catalog, only those that still validate.

        The catalog grows: a rule approved earlier is dropped (and reported)
        once a new series makes its alias ambiguous.
        """
        path = Path(root) / RULES_PATH
        if not path.exists():
            return cls()
        payload = json.loads(path.read_text())
        if payload.get('schema_version') != SCHEMA_VERSION:
            raise ValueError('Unsupported FastShare lookup rules')
        rules = [r for r in payload.get('rules', []) if r.get('status') == 'active']
        if catalog is None:
            return cls(rules)
        valid = [r for r in rules if not validate_rule(r, catalog, rules)]
        wanted = {int(r['series_id']) for r in valid if r['template'] in NUMBERING_TEMPLATES}
        sizes = {sid: series_patterns.layout_of([m for m in catalog if m['series_id'] == sid]) for sid in wanted}
        return cls(valid, rejected=[r.get('key') for r in rules if r not in valid], sizes=sizes)

    @staticmethod
    def _digest(rules) -> str:
        canonical = json.dumps(sorted((r['key'], r['alias'], r['template']) for r in rules), ensure_ascii=False)
        return hashlib.sha256(canonical.encode()).hexdigest()[:12]

    @property
    def revision(self) -> str:
        return self._digest(self.rules)

    def series_revision(self, series_id) -> str | None:
        rules = self.by_series.get(int(series_id))
        return self._digest(rules) if rules else None

    def decorate(self, metadata: dict) -> dict:
        # A series numbering covers every season; the other templates their own.
        rules = [r for r in self.by_series.get(int(metadata['series_id']), ())
                 if int(r['season']) == int(metadata['season'])
                 or r['template'] in NUMBERING_TEMPLATES and r['template'] != 'fixed_season']
        if not rules:
            return metadata
        aliases = list(metadata.get('lookup_aliases') or ())
        aliases += [r['alias'] for r in rules if r['alias'] not in aliases]
        sizes = self.sizes.get(int(metadata['series_id']), {})
        patterns = [list(p) for p in metadata.get('lookup_patterns') or ()]
        for rule in rules:
            patterns += [p for p in rule_patterns(rule, sizes) if p not in patterns]
        decorated = dict(metadata, lookup_aliases=aliases,
                         lookup_rules_revision=self.series_revision(metadata['series_id']))
        if patterns:
            decorated['lookup_patterns'] = patterns
        return decorated


def catalog_layout(catalog) -> list[dict]:
    from .replenish import with_catalog_layout
    return with_catalog_layout(list(catalog))


def validate_rule(rule: dict, catalog, rules=()) -> list[str]:
    """Every reason the rule must not be approved; empty when it is safe.

    ``catalog`` is the whole backlog catalog; ``rules`` the other active rules.
    """
    errors = []
    if set(rule) != RULE_FIELDS:
        return ['rule fields differ from the schema']
    if rule['source'] != 'fastshare' or rule['template'] not in TEMPLATES or rule['status'] not in STATUSES:
        errors.append('unknown source, template or status')
    alias = rule['alias']
    if not isinstance(alias, str) or not ALIAS_RE.match(alias) or not normalize(alias):
        return errors + ['alias is not a plain series title']
    if not isinstance(rule['series_id'], int) or not isinstance(rule['season'], int):
        return errors + ['series and season must be catalog numbers']
    if rule['key'] != rule_key(rule['series_id'], rule['season'], rule['release_group']):
        errors.append('rule key does not name its series, season and release group')
    layout = catalog_layout(catalog)
    series = [m for m in layout if m['series_id'] == rule['series_id']]
    season = [m for m in series if m['season'] == rule['season']]
    if not season:
        return errors + ['series season is not in the catalog']
    if rule['template'] == 'single_season' and season[0]['season_count'] != 1:
        errors.append('a season-free number is only safe for a single-season series')
    sizes = series_patterns.layout_of(series)
    patterns = rule_patterns(rule, sizes)
    if rule['template'] in NUMBERING_TEMPLATES and len(patterns) != 1:
        errors.append('numbering examples must share one name shape under the alias')
    if rule['template'] in NUMBERING_TEMPLATES and len({e.get('identity') for e in rule['examples']}) < 2:
        errors.append('a numbering needs examples of at least two episodes')
    wanted = normalize(alias)
    own = [normalize(t) for t in (season[0]['series_title'], season[0].get('series_original_title')) if t]
    if not any(word_subsequence(wanted, title) for title in own):
        # A shortened catalog title only. A different name ("Zazracna planeta
        # Zivot na Zemi" for Planet Earth) names a different series.
        errors.append('alias is not a shortened form of a catalog title of the series')
    titles = {m['series_id']: m for m in layout}
    for series_id, other in titles.items():
        if series_id == rule['series_id']:
            continue
        names = {normalize(a) for a in series_aliases(Episode.from_dict(other))}
        if wanted in names or any(f'{name} '.startswith(f'{wanted} ') for name in names):
            errors.append(f'alias names or starts another catalog series ({series_id})')
            break
    for other in rules:
        if (other.get('key') != rule['key'] and other.get('status') == 'active'
                and int(other['series_id']) != rule['series_id'] and normalize(other['alias']) == wanted):
            errors.append(f'alias already approved for series {other["series_id"]}')
    examples = rule['examples']
    if not isinstance(examples, list) or not 1 <= len(examples) <= 20:
        return errors + ['one to twenty examples are required']
    episodes = {Episode.from_dict(m).identity: Episode.from_dict(dict(m, lookup_aliases=[alias],
                                                                     lookup_patterns=patterns)) for m in series}
    owners = {}
    for example in examples:
        if set(example) != EXAMPLE_FIELDS or not SOURCE_ID_RE.match(str(example['source_id'])):
            errors.append('example fields differ from the schema')
            continue
        if example['source_id'] in owners:
            errors.append(f'{example["source_id"]} would fill two episodes')
            continue
        owners[example['source_id']] = example['identity']
        episode = episodes.get(example['identity'])
        whole_series = rule['template'] in NUMBERING_TEMPLATES and rule['template'] != 'fixed_season'
        if episode is None or (episode.season != rule['season'] and not whole_series):
            errors.append(f'{example["identity"]} is not an episode of this series season')
            continue
        tier, evidence = episode_match(episode, example['title'])
        if tier not in ACCEPTED:
            errors.append(f'{example["source_id"]} does not match {episode.code} under the alias')
            continue
        if (rule['template'] != 'code') != bool(evidence.get('numbering_alias')):
            errors.append(f'{example["source_id"]} does not take the {rule["template"]} template')
        expected = episode.runtime_min or median_runtime(season)
        if not expected or not example['duration_sec']:
            errors.append(f'{example["source_id"]} has no runtime to compare')
        elif not runtime_acceptable(replace(episode, runtime_min=expected), example['duration_sec']):
            errors.append(f'{example["source_id"]} runtime does not fit {episode.code}')
        others = [i for i, e in episodes.items()
                  if i != example['identity'] and episode_match(e, example['title'])[0] in ACCEPTED]
        if others:
            errors.append(f'{example["source_id"]} also matches {others[0]}')
    if len(set(owners.values())) != len(owners):
        errors.append('two examples claim the same episode')
    return errors


def load_rules_file(root) -> dict:
    path = Path(root) / RULES_PATH
    return json.loads(path.read_text()) if path.exists() else dict(schema_version=SCHEMA_VERSION, rules=[])


def promote(root, proposal_path) -> dict:
    """Move a validated proposal into the approved rules (for a reviewed PR)."""
    from .replenish import load_jsonl
    root = Path(root)
    proposal = json.loads(Path(proposal_path).read_text())
    rule = {k: proposal[k] for k in RULE_FIELDS if k != 'status'} | {'status': 'active'}
    payload = load_rules_file(root)
    others = [r for r in payload['rules'] if r['key'] != rule['key']]
    errors = validate_rule(rule, load_jsonl(root / 'backlog/series-episodes.jsonl.gz'), others)
    if errors:
        raise ValueError('; '.join(errors))
    payload['rules'] = sorted(others + [rule], key=lambda r: r['key'])
    path = root / RULES_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=1, sort_keys=True) + '\n', encoding='utf-8')
    return rule


def main():
    import argparse
    parser = argparse.ArgumentParser(description='Validate or promote FastShare lookup rules')
    parser.add_argument('command', choices=('check', 'promote'))
    parser.add_argument('proposal', nargs='?')
    parser.add_argument('--root', default='.')
    args = parser.parse_args()
    if args.command == 'promote':
        rule = promote(args.root, args.proposal)
        print(f'promoted {rule["key"]}')
        return
    from .replenish import load_jsonl
    catalog = load_jsonl(Path(args.root) / 'backlog/series-episodes.jsonl.gz')
    rules = load_rules_file(args.root)['rules']
    failed = 0
    for rule in rules:
        errors = validate_rule(rule, catalog, rules) if rule['status'] == 'active' else []
        failed += bool(errors)
        print(rule['key'], 'ok' if not errors else '; '.join(errors))
    raise SystemExit(1 if failed else 0)


if __name__ == '__main__':
    main()
