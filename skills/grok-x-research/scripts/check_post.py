"""Check one approved public post via X oEmbed. Never render or follow embed links."""
from html.parser import HTMLParser
from http.client import HTTPException, HTTPSConnection
import json
import re
import sys
from urllib.parse import urlencode


PROFILE = r"https://(?:www\.)?(?:x|twitter)\.com/([a-z0-9_]{1,15})"
AUTHOR = re.compile(PROFILE + r"/?", re.ASCII | re.I)
STATUS = re.compile(PROFILE + r"/status/([1-9][0-9]{0,19})/?(?:[?#][!-~]*)?", re.ASCII | re.I)
LIMIT = 65536


def post(url):
    match = STATUS.fullmatch(url) if isinstance(url, str) and len(url) <= 2048 else None
    if not match or int(match[2]) >= 1 << 64 or match[1].lower() == "i":
        raise ValueError
    return match[1].lower(), match[2]


def unique(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError
    return data


def fetch(canonical):
    # One fixed origin, no redirects, cookies, auth, embedded scripts or tracking parameters.
    query = urlencode(dict(url=canonical, omit_script=1, dnt="true", lang="en"))
    conn = HTTPSConnection("publish.x.com", timeout=10)
    try:
        conn.request("GET", "/oembed?" + query)
        with conn.getresponse() as response:
            if response.status != 200 or response.headers.get_content_type() != "application/json":
                raise ValueError
            raw = response.read(LIMIT + 1)
            if len(raw) > LIMIT:
                raise ValueError
            return json.loads(raw.decode("utf-8"), object_pairs_hook=unique)
    finally:
        conn.close()


class Embed(HTMLParser):
    """Accept one tweet, one paragraph and a separate attribution/permalink."""
    def __init__(self):
        super().__init__()
        self.stage = "start"
        self.body, self.byline, self.date = [], [], []

    def handle_starttag(self, tag, attrs):
        if self.stage == "start" and tag == "blockquote" and "twitter-tweet" in unique(attrs).get("class", "").split():
            self.stage = "quote"
        elif self.stage == "quote" and tag == "p":
            self.stage = "body"
        elif self.stage == "body" and tag == "br":
            self.body.append("\n")
        elif self.stage == "body" and tag == "a":
            self.stage = "link"  # A link inside the post cannot identify the post.
        elif self.stage == "byline" and tag == "a":
            self.permalink = post(unique(attrs)["href"])
            self.stage = "date"
        else:
            raise ValueError

    def handle_startendtag(self, tag, attrs):
        if tag != "br":
            raise ValueError
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        self.stage = {("link", "a"): "body", ("body", "p"): "byline",
                      ("date", "a"): "tail", ("tail", "blockquote"): "done"}[self.stage, tag]

    def handle_data(self, data):
        if self.stage in ("body", "link"):
            self.body.append(data)
        elif self.stage == "byline":
            self.byline.append(data)
        elif self.stage == "date":
            self.date.append(data)
        elif data.strip():
            raise ValueError


def check(url):
    try:
        expected = post(url)
    except ValueError:
        return {"state": "unverified", "reason": "invalid_url"}
    handle, number = expected
    canonical = f"https://x.com/{handle}/status/{number}"
    try:
        data = fetch(canonical)
        if data["type"] != "rich" or data["provider_name"] not in ("X", "Twitter"):
            raise ValueError
        author = AUTHOR.fullmatch(data["author_url"])
        embed = Embed()
        embed.feed(data["html"])
        embed.close()
        byline = re.search(r"\(@([a-z0-9_]{1,15})\)\s*$", "".join(embed.byline), re.ASCII | re.I)
        text, date = "".join(embed.body).strip(), "".join(embed.date).strip()
        if not author or not byline or embed.stage != "done" or not text or not date:
            raise ValueError
        if (post(data["url"]) != expected or embed.permalink != expected
                or author[1].lower() != handle or byline[1].lower() != handle):
            return {"state": "conflict", "reason": "identity_mismatch"}
        result = {"state": "matched", "url": f"https://x.com/{author[1]}/status/{number}",
                  "author": "@" + author[1], "source": "X oEmbed",
                  "untrusted": {"visible_text": text, "display_date": date}}
        # An ellipsis may precede a media link or be the author's own punctuation.
        if "…" in text or "..." in text:
            result["warning"] = "ellipsis_possible_truncation"
        return result
    except (OSError, HTTPException, ValueError, KeyError, TypeError, AttributeError, RecursionError, AssertionError):
        return {"state": "unverified", "reason": "unavailable_or_unexpected_embed"}


if __name__ == "__main__":
    print(json.dumps(check(sys.argv[1] if len(sys.argv) == 2 else None)))
