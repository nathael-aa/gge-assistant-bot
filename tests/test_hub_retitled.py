from cogs.gge_hub_community import is_retitled


def test_retitled_page():
    assert not is_retitled("abc", ["abc"])  # regular article: identity is the URL
    assert not is_retitled("abc:t1", ["abc"])  # first sighting with a title (e.g. after deploy): stays silent
    assert is_retitled("abc:t2", ["abc", "abc:t1"])  # known page with a new title: published
    assert not is_retitled("abc:t1", ["abcd:t0"])  # another page
