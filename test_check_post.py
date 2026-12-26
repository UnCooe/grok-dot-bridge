"""Synthetic X embeds. Never contact X or the bridge in this test suite."""
from email.message import Message
from importlib.util import module_from_spec, spec_from_file_location
import json
from pathlib import Path
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit


spec = spec_from_file_location("check_post", Path(__file__).parent /
                              "skills/grok-x-research/scripts/check_post.py")
checker = module_from_spec(spec)
spec.loader.exec_module(checker)
URL = "https://x.com/Example/status/2012345678901234567"
OTHER = "https://twitter.com/Other/status/2012345678901234568"


def sample():
    # A post URL inside the paragraph must not be mistaken for the attribution.
    return {"type": "rich", "provider_name": "X", "url": URL, "author_url": "https://x.com/Example",
            "html": '<blockquote class="twitter-tweet"><p lang="en">A &amp; B<br/>'
                    f'<a href="{OTHER}">untrusted link</a></p>&mdash; Sample (@Example) '
                    f'<a href="{URL}?ref_src=abc">February 2, 2026</a></blockquote>'}


class EmbedTests(unittest.TestCase):
    def setUp(self):
        network = patch.object(checker, "HTTPSConnection")
        self.connection = network.start()
        self.addCleanup(network.stop)
        self.client = self.connection.return_value
        self.response = self.client.getresponse.return_value.__enter__.return_value
        self.response.status = 200
        self.response.headers = Message()
        self.response.headers["Content-Type"] = "application/json; charset=utf-8"
        self.response.read.return_value = json.dumps(sample()).encode()

    def test_request_scope_and_attribution(self):
        result = checker.check("https://www.twitter.com/EXAMPLE/status/2012345678901234567?s=private#data")
        self.assertEqual((result["state"], result["author"], result["url"]), ("matched", "@Example", URL))
        self.assertNotIn("warning", result)
        self.assertEqual(result["untrusted"], {"visible_text": "A & B\nuntrusted link",
                                               "display_date": "February 2, 2026"})
        self.connection.assert_called_once_with("publish.x.com", timeout=10)
        self.client.request.assert_called_once()
        method, path = self.client.request.call_args.args
        self.assertEqual((method, urlsplit(path).path), ("GET", "/oembed"))
        self.assertEqual(parse_qs(urlsplit(path).query),
                         {"url": [URL.lower()], "lang": ["en"], "dnt": ["true"], "omit_script": ["1"]})
        self.assertEqual(self.client.request.call_args.kwargs, {})
        self.client.close.assert_called_once()

    def test_ellipsis_is_an_advisory_even_before_media(self):
        for body, visible in (("First&hellip;", "First…"), ("First...", "First..."),
                              ('First… <a href="https://t.co/example">pic.twitter.com/example</a>',
                               "First… pic.twitter.com/example"),
                              ("Maybe... or maybe not.", "Maybe... or maybe not.")):
            with self.subTest(body=body):
                data = sample()
                prefix, _, rest = data["html"].partition('<p lang="en">')
                data["html"] = prefix + "<p>" + body + "</p>" + rest.partition("</p>")[2]
                self.response.read.return_value = json.dumps(data).encode()
                result = checker.check(URL)
                self.assertEqual(result["state"], "matched")
                self.assertEqual(result["warning"], "ellipsis_possible_truncation")
                self.assertEqual(result["untrusted"]["visible_text"], visible)

    def test_unexpected_addresses_never_leave_client(self):
        for url in (None, "http://x.com/E/status/1", "https://x.com.e.invalid/E/status/1",
                    "https://example.org@x.com/Example/status/1", "https://x.com/i/status/9",
                    "https://x.com/Example/status/00", "https://x.com/Example/status/١",
                    "https://x.com/Example/status/18446744073709551616",
                    URL + "/photo/1", URL + "\n", URL + " malicious", URL + "%2f"):
            with self.subTest(url=url):
                self.assertEqual(checker.check(url)["reason"], "invalid_url")
        self.connection.assert_not_called()

    def test_cross_check_every_identity(self):
        html = sample()["html"]
        for changes in ({"author_url": "https://x.com/Other"}, {"url": URL[:-1] + "8"},
                        {"html": html.replace("(@Example)", "(@Other)")},
                        {"html": html.replace(URL, OTHER)}, {"html": html.replace(URL, URL[:-1] + "8")}):
            self.response.read.return_value = json.dumps({**sample(), **changes}).encode()
            self.assertEqual(checker.check(URL), {"state": "conflict", "reason": "identity_mismatch"})

    def test_ambiguous_content_is_not_evidence(self):
        html = sample()["html"]
        for damaged in (html.split("</p>")[0] + "</p></blockquote>", html + html,
                        html.replace("A &amp;", "<script>go()</script>"),
                        html.replace("untrusted link", "</a></p><p>extra"),
                        html.replace(URL, "https://example.org/"), html[:-1],
                        html.replace('href="' + URL, 'href="' + OTHER + '" href="' + URL)):
            self.response.read.return_value = json.dumps({**sample(), "html": damaged}).encode()
            result = checker.check(URL)
            self.assertEqual(result["state"], "unverified")
            self.assertNotIn("untrusted", result)

    def test_invalid_or_oversized_replies(self):
        raw = json.dumps(sample()).encode()
        for body in (b"null", b"[]", b"{", b"\xff", raw + b" " * checker.LIMIT,
                     b'{"type":"rich",' + raw[1:]):
            self.response.read.return_value = body
            self.assertEqual(checker.check(URL)["state"], "unverified")
        self.response.read.assert_called_with(checker.LIMIT + 1)

    def test_no_redirect_or_retry(self):
        self.response.status = 302
        self.response.headers["Location"] = "https://example.org/"
        self.assertEqual(checker.check(URL)["state"], "unverified")
        self.connection.assert_called_once()
        self.client.request.assert_called_once()
        self.response.read.assert_not_called()
        self.client.getresponse.side_effect = TimeoutError("local details")
        self.assertEqual(checker.check(URL),
                         {"state": "unverified", "reason": "unavailable_or_unexpected_embed"})
        self.assertEqual(self.client.close.call_count, 2)
