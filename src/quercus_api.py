"""Small checked Canvas HTTP helpers. Mutating requests are never retried."""

from urllib.parse import urljoin, urlparse

import requests

TIMEOUT = (10, 60)


def request(method, url, **kwargs):
    response = requests.request(method, url, timeout=TIMEOUT, **kwargs)
    response.raise_for_status()
    return response


def get_pages(url, headers):
    records = []
    seen = set()
    origin = urlparse(url)
    params = {"per_page": 100}
    while url:
        parsed = urlparse(url)
        if (parsed.scheme, parsed.netloc) != (origin.scheme, origin.netloc):
            raise ValueError("Refusing a cross-origin API pagination link.")
        if url in seen:
            raise ValueError("API returned a repeated pagination link.")
        seen.add(url)
        response = request("GET", url, headers=headers, params=params)
        page = response.json()
        if not isinstance(page, list):
            raise ValueError("Expected a list in the paginated API response.")
        records.extend(page)
        next_url = response.links.get("next", {}).get("url")
        url = urljoin(url, next_url) if next_url else None
        params = None
    return records
