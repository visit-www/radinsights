"""ensure_tracked_links: every RadInsights link in a post gets utm tags once."""
import re

_SRC = open(__file__.replace('tests/test_growth_utm.py', 'growth_posts.py')).read()
_NS = {'re': re}
exec(_SRC[_SRC.index('def slugify'):_SRC.index('_PATH_RE')], _NS)
exec(_SRC[_SRC.index('_SITE_LINK_RE'):_SRC.index('def assemble_post')], _NS)
tag = _NS['ensure_tracked_links']
UTM = 'utm_source=linkedin&utm_medium=social&utm_campaign=c'


def test_plain_link_tagged():
    assert tag('Read https://www.radinsights.xyz/articles/x', 'linkedin', 'c') == \
        f'Read https://www.radinsights.xyz/articles/x?{UTM}'


def test_bare_domain_and_trailing_dot():
    assert tag('Try www.radinsights.xyz.', 'linkedin', 'c') == f'Try https://www.radinsights.xyz/?{UTM}.'


def test_existing_query_and_fragment():
    assert tag('radinsights.xyz/a?x=1#top', 'linkedin', 'c') == f'https://radinsights.xyz/a?x=1&{UTM}#top'


def test_already_tagged_untouched():
    t = 'https://www.radinsights.xyz/?utm_source=x&utm_campaign=a'
    assert tag(t, 'linkedin', 'c') == t


def test_email_and_other_sites_untouched():
    t = 'mail hello@radinsights.xyz or https://example.com/a'
    assert tag(t, 'linkedin', 'c') == t


def test_idempotent():
    once = tag('see https://www.radinsights.xyz/pricing)', 'x', 'c')
    assert tag(once, 'x', 'c') == once
