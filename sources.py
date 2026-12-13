"""Job sources. Every source yields `Job` objects, with the full description when the API provides it.

Field names below follow the public APIs as documented/observed; the diagnostic report shows how many
jobs per source actually arrived with a description, so a wrong assumption is visible immediately.
"""
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import Callable, Optional

import requests

from matching import clean_text
from models import Job

HEADERS = {"User-Agent": "job-bot/2.0 (personal use)"}


def http_get(url, timeout=25):
    response = requests.get(url, headers=HEADERS, timeout=timeout)
    response.raise_for_status()
    return response


@dataclass
class Source:
    name: str
    fetch: Callable                       # () -> list[Job]
    gap: int = 0                          # minimum seconds between runs (politeness)
    describe: Optional[Callable] = None   # (Job) -> plain-text description; only for sources whose list lacks it


def workplace_from(value):
    text = (value or "").lower().replace("_", "").replace("-", "").replace(" ", "")
    if "hybrid" in text:
        return "hybrid"
    if "remote" in text:
        return "remote"
    if "onsite" in text or "inoffice" in text or "office" in text:
        return "onsite"
    return None


# ------------------------------------------------------------- Greenhouse
def greenhouse(slug, get=http_get):
    def fetch():
        jobs = []
        for item in get(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs").json()["jobs"]:
            departments = item.get("departments") or []
            jobs.append(Job(
                source=f"gh:{slug}", company=slug, job_id=str(item["id"]), url=item["absolute_url"], title=item["title"],
                location=(item.get("location") or {}).get("name", ""),
                department=departments[0].get("name") if departments else None))
        return jobs

    def describe(job):
        data = get(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs/{job.job_id}").json()
        return clean_text(data.get("content", ""))

    return Source(f"gh:{slug}", fetch, describe=describe)


# ------------------------------------------------------------- Lever
def lever(slug, get=http_get):
    def fetch():
        jobs = []
        for item in get(f"https://api.lever.co/v0/postings/{slug}?mode=json").json():
            categories = item.get("categories") or {}
            locations = categories.get("allLocations") or [categories.get("location", "")]
            parts = [item.get("descriptionPlain") or clean_text(item.get("description"))]
            for block in item.get("lists") or []:
                parts += [block.get("text", ""), clean_text(block.get("content", ""))]
            parts.append(item.get("additionalPlain") or clean_text(item.get("additional")))
            description = " ".join(p for p in parts if p).strip() or None
            workplace = workplace_from(item.get("workplaceType"))
            jobs.append(Job(
                source=f"lever:{slug}", company=slug, job_id=str(item["id"]), url=item["hostedUrl"], title=item["text"],
                location=", ".join(l for l in locations if l), remote=True if workplace == "remote" else None,
                workplace_type=workplace, description=description, department=categories.get("team"),
                employment_type=categories.get("commitment")))
        return jobs
    return Source(f"lever:{slug}", fetch)


# ------------------------------------------------------------- Ashby
def ashby(slug, get=http_get):
    def fetch():
        jobs = []
        for item in get(f"https://api.ashbyhq.com/posting-api/job-board/{slug}").json()["jobs"]:
            places = [item.get("location", "")] + [
                s.get("location", "") if isinstance(s, dict) else str(s) for s in item.get("secondaryLocations") or []]
            workplace = workplace_from(item.get("workplaceType"))
            if workplace is None and item.get("isRemote"):
                workplace = "remote"
            description = item.get("descriptionPlain") or clean_text(item.get("descriptionHtml")) or None
            jobs.append(Job(
                source=f"ashby:{slug}", company=slug, job_id=str(item["id"]), url=item["jobUrl"], title=item["title"],
                location=", ".join(p for p in places if p), remote=True if workplace == "remote" else None,
                workplace_type=workplace, description=description, department=item.get("department"),
                employment_type=item.get("employmentType")))
        return jobs
    return Source(f"ashby:{slug}", fetch)


# ------------------------------------------------------------- remote job boards
def weworkremotely(get=http_get):
    def fetch():
        root = ET.fromstring(get("https://weworkremotely.com/categories/remote-devops-sysadmin-jobs.rss").content)
        jobs = []
        for item in root.iter("item"):
            company, _, title = (item.findtext("title") or "").partition(": ")
            link = item.findtext("link") or ""
            jobs.append(Job(
                source="wwr", company=company or "unknown", job_id=item.findtext("guid") or link, url=link,
                title=title or company, location=item.findtext("region") or item.findtext("{*}region") or "Remote",
                remote=True, workplace_type="remote", description=clean_text(item.findtext("description")) or None))
        return jobs
    return Source("wwr", fetch, gap=3600)


def remotive(query, get=http_get):
    def fetch():
        jobs = []
        for item in get(f"https://remotive.com/api/remote-jobs?search={query}").json()["jobs"]:
            jobs.append(Job(
                source=f"remotive:{query}", company=item.get("company_name", ""), job_id=str(item["id"]), url=item["url"],
                title=item["title"], location=item.get("candidate_required_location", "") or "Remote",
                remote=True, workplace_type="remote", description=clean_text(item.get("description")) or None,
                employment_type=item.get("job_type")))
        return jobs
    return Source(f"remotive:{query}", fetch, gap=6 * 3600)  # Remotive asks for few calls per day


def build_sources(config, get=http_get):
    sources = [greenhouse(s, get) for s in config.get("greenhouse", [])]
    sources += [lever(s, get) for s in config.get("lever", [])]
    sources += [ashby(s, get) for s in config.get("ashby", [])]
    sources.append(weworkremotely(get))
    sources += [remotive(q, get) for q in config.get("remotive_queries", [])]
    return sources
