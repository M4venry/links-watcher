import pytest

from links_watcher.normalize import clickable_url, normalize_hashtag, normalize_url

SAME_AS_ROOT = [
    "http://example.com",
    "https://example.com",
    "https://www.example.com",
    "www.example.com",
    "example.com",
    "example.com/",
    "https://EXAMPLE.com/",
    "https://example.com/#",
    "https://example.com/#section",
    "https://example.com?utm_source=x",
    "https://www.example.com/?a=1#b",
    "https://example.com:443/",
    "http://example.com:80",
    "https://example.com.",
    "https://m.example.com",
]


@pytest.mark.parametrize("url", SAME_AS_ROOT)
def test_site_root_variations_collapse(url):
    assert normalize_url(url) == "example.com"


SAME_AS_PATH = [
    "https://example.com/blog/post",
    "http://www.example.com/blog/post/",
    "example.com/blog/post#comments",
    "example.com/blog/post/#",
    "https://example.com/blog/post?ref=tg&utm=1",
    "https://example.com//blog//post",
    "https://example.com/blog/%70ost",  # %70 == 'p'
]


@pytest.mark.parametrize("url", SAME_AS_PATH)
def test_path_variations_collapse(url):
    assert normalize_url(url) == "example.com/blog/post"


def test_different_paths_are_different():
    assert normalize_url("example.com/a") != normalize_url("example.com/b")
    assert normalize_url("example.com/a") != normalize_url("example.com")


def test_path_case_is_kept():
    assert normalize_url("example.com/Video") != normalize_url("example.com/video")


def test_different_subdomain_is_different():
    assert normalize_url("blog.example.com") != normalize_url("example.com")


def test_non_default_port_kept():
    assert normalize_url("http://example.com:8080/x") == "example.com:8080/x"


@pytest.mark.parametrize(
    "url",
    [
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        "https://youtube.com/watch?v=dQw4w9WgXcQ&t=42s&list=PL1",
        "https://m.youtube.com/watch?feature=share&v=dQw4w9WgXcQ",
        "https://youtu.be/dQw4w9WgXcQ?si=abc",
        "https://www.youtube.com/shorts/dQw4w9WgXcQ",
        "https://www.youtube.com/embed/dQw4w9WgXcQ",
        "https://www.youtube-nocookie.com/embed/dQw4w9WgXcQ",
    ],
)
def test_youtube_family(url):
    assert normalize_url(url) == "youtube.com/watch?v=dQw4w9WgXcQ"


def test_youtube_different_videos_differ():
    assert normalize_url("youtube.com/watch?v=aaa") != normalize_url("youtube.com/watch?v=bbb")


def test_twitter_x_alias():
    assert normalize_url("https://twitter.com/u/status/1") == normalize_url("https://x.com/u/status/1?s=20")


def test_hn_items():
    assert normalize_url("https://news.ycombinator.com/item?id=1") != normalize_url(
        "https://news.ycombinator.com/item?id=2"
    )


@pytest.mark.parametrize("url", ["", "   ", "mailto:a@b.com", "tg://user?id=1", "ftp://example.com"])
def test_not_web_links(url):
    assert normalize_url(url) is None


def test_bare_host_with_port():
    assert normalize_url("localhost:8000/x") == "localhost:8000/x"


def test_unicode_host():
    assert normalize_url("https://bücher.de/x") == normalize_url("https://xn--bcher-kva.de/x/")


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("a.com/x", "https://a.com/x"),
        ("  www.a.com/x?ref=1  ", "https://www.a.com/x?ref=1"),
        ("//a.com/x", "https://a.com/x"),
        ("https://a.com/x", "https://a.com/x"),
        ("http://a.com/x", "http://a.com/x"),
        ("", ""),
    ],
)
def test_clickable_url(raw, expected):
    assert clickable_url(raw) == expected


def test_hashtags():
    assert normalize_hashtag("#Foo") == "#foo"
    assert normalize_hashtag("#foo@somebot") == "#foo"
    assert normalize_hashtag("#") is None
    assert normalize_hashtag("#قراءة") == "#قراءة"
