from src.robots import Robots

UA = "jobsearch-outreach-bot/0.1 (personal job search)"


def test_himalayas_page_param_disallowed_but_search_allowed():
    rb = Robots("User-Agent: *\nAllow: /\nDisallow: /jobs?page=\nDisallow: /jobs*&page=\n")
    assert rb.can_fetch(UA, "https://himalayas.app/jobs/api/search?q=python&country=TN&sort=recent")
    assert not rb.can_fetch(UA, "https://himalayas.app/jobs/api/search?q=python&page=2")
    assert not rb.can_fetch(UA, "https://himalayas.app/jobs?page=3")


def test_remotive_api_disallowed():
    rb = Robots("User-agent: *\nSitemap: https://remotive.com/sitemap.xml\nDisallow: /api/*\nDisallow: /jobs/*\n")
    assert not rb.can_fetch(UA, "https://remotive.com/api/remote-jobs?category=software-dev")
    assert rb.can_fetch(UA, "https://remotive.com/remote-jobs/software-dev")


def test_specific_agent_group_does_not_apply_to_us():
    rb = Robots("User-agent: *\nAllow: /\n\nUser-agent: GPTBot\nDisallow: /\n\nUser-agent: AwarioSmartBot\n"
                "User-agent: AwarioRssBot\nDisallow: /\n")
    assert rb.can_fetch(UA, "https://remoteok.com/api")
    assert not rb.can_fetch("GPTBot/1.0", "https://remoteok.com/api")
    assert not rb.can_fetch("AwarioRssBot", "https://remoteok.com/")


def test_empty_disallow_allows_all_and_longest_match_wins():
    assert Robots("User-agent: *\nDisallow:\n").can_fetch(UA, "https://x.com/anything")
    rb = Robots("User-agent: *\nDisallow: /a\nAllow: /a/b\n")
    assert rb.can_fetch(UA, "https://x.com/a/b/c")
    assert not rb.can_fetch(UA, "https://x.com/a/c")


def test_dollar_anchor_and_allow_wins_tie():
    rb = Robots("User-agent: *\nDisallow: /feed$\n")
    assert not rb.can_fetch(UA, "https://jobicy.com/feed")
    assert rb.can_fetch(UA, "https://jobicy.com/feed/rss")
    tie = Robots("User-agent: *\nDisallow: /x\nAllow: /x\n")
    assert tie.can_fetch(UA, "https://a.com/x")


def test_missing_or_error_robots():
    assert Robots(None, allow_all=True).can_fetch(UA, "https://a.com/")
    assert not Robots(None, disallow_all=True).can_fetch(UA, "https://a.com/")
