"""Shared data types."""
import hashlib
import re
from dataclasses import asdict, dataclass
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

TRACKING = re.compile(r"^(utm_|gh_src|gh_jid|ref$|source$|src$|lever-source|ashby_jid)", re.I)


def canonical_url(url):
    """Strip tracking parameters / fragments so the same posting never looks like two jobs."""
    if not url:
        return ""
    parts = urlparse(url.strip())
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if not TRACKING.match(k)]
    path = parts.path.rstrip("/") or "/"
    return urlunparse((parts.scheme.lower(), parts.netloc.lower(), path, "", urlencode(query), ""))


@dataclass
class Job:
    source: str
    company: str
    job_id: str
    url: str
    title: str
    location: str = ""
    remote: object = None            # True / False / None (unknown)
    workplace_type: str = None       # "remote" | "hybrid" | "onsite" when the source provides it
    description: str = None          # plain text; None = not fetched yet
    department: str = None
    employment_type: str = None      # e.g. "Intern", "FullTime"

    @property
    def key(self):
        return canonical_url(self.url)

    def fingerprint(self):
        """Changes when the posting's title / location / arrangement changes, invalidating cached decisions."""
        raw = "|".join([self.title or "", self.location or "", str(self.workplace_type), str(self.remote), str(self.employment_type)])
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]

    def brief(self):
        data = asdict(self)
        data.pop("description", None)
        return data
