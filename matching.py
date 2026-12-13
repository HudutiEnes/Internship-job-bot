"""Job matching: three INDEPENDENT checks (role relevance, experience level, location eligibility).

Each check looks at the job title AND the full description (when available) and returns a Verdict
with a status, a machine-readable reason code and a human-readable explanation:

    pass     the job is acceptable on this dimension
    fail     the job is clearly unacceptable on this dimension
    review   it might be fine but a human should look (never silently dropped)
    unknown  the answer depends on the description, which has not been fetched yet

`evaluate_job` runs all three checks, then combines them into exactly ONE outcome per job, so the
diagnostic counts always add up. Edit the keyword lists and rules below to tune the bot.
"""

import html
import re
import unicodedata
from dataclasses import dataclass, field

RULES_VERSION = 2  # bump when rules change so cached decisions are re-evaluated

PASS, FAIL, REVIEW, UNKNOWN = "pass", "fail", "review", "unknown"
ELIGIBLE, INELIGIBLE, MANUAL_REVIEW = "ELIGIBLE", "INELIGIBLE", "MANUAL_REVIEW"

# Final outcomes (one per job)
ACCEPTED = "accepted"
MANUAL = "manual_review"
REJECTED_ROLE = "rejected_role"
REJECTED_LEVEL = "rejected_level"
REJECTED_LOCATION = "rejected_location"
DEFERRED = "deferred"          # needs the job description, which was not fetched this run
INVALID = "invalid_job"        # fetched but unusable (no URL), assigned by the runner
ALREADY_SEEN = "already_seen"  # assigned by the runner, not by evaluate_job
OUTCOMES = (ALREADY_SEEN, REJECTED_LOCATION, REJECTED_LEVEL, REJECTED_ROLE, ACCEPTED, MANUAL, DEFERRED, INVALID)

GLOBAL_REMOTE_IS_ELIGIBLE = True  # "work from anywhere" counts as explicitly allowing Kosovo / North Macedonia


@dataclass
class Verdict:
    status: str
    code: str
    reason: str
    score: float = 0.0
    evidence: list = field(default_factory=list)


@dataclass
class Evaluation:
    role: Verdict
    level: Verdict
    location: Verdict
    outcome: str
    primary_code: str
    primary_reason: str
    failed_stages: list
    needs_description: bool
    priority: float

    def summary(self):
        return {
            "outcome": self.outcome, "primary_code": self.primary_code, "primary_reason": self.primary_reason,
            "failed_stages": self.failed_stages, "needs_description": self.needs_description,
            "role": [self.role.status, self.role.code, self.role.reason],
            "level": [self.level.status, self.level.code, self.level.reason],
            "location": [self.location.status, self.location.code, self.location.reason],
        }


# ---------------------------------------------------------------- text helpers
def clean_text(value):
    """HTML (possibly entity-escaped, as Greenhouse sends it) -> plain text."""
    if not value:
        return ""
    text = html.unescape(str(value))
    text = re.sub(r"(?is)<(script|style).*?>.*?</\1>", " ", text)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


CYRILLIC = {"скопје": "skopje", "скопје": "skopje", "тетово": "tetovo", "приштина": "prishtina",
            "косово": "kosovo", "македонија": "macedonia"}


def normalize(value):
    """Lowercase, strip accents, transliterate the few Cyrillic place names we care about."""
    text = (value or "").lower()
    for source, target in CYRILLIC.items():
        text = text.replace(source, target)
    text = unicodedata.normalize("NFKD", text)
    return "".join(c for c in text if not unicodedata.combining(c))


def word_regex(*alternatives):
    return re.compile(r"(?<![a-z0-9])(?:" + "|".join(alternatives) + r")(?![a-z0-9])")


# ---------------------------------------------------------------- 1. role relevance
# (pattern, weight): the strongest title match decides. Weights: 3 = clearly on target.
TITLE_TERMS = [
    (r"dev ?ops|devsecops", 3), (r"site reliability|\bsre\b|reliability engineer", 3),
    (r"cloud", 3), (r"infrastructure|\binfra\b", 3), (r"platform (engineer|developer)", 3),
    (r"back[- ]?end", 3), (r"software (engineer|developer|development)|\bswe\b|\bsde\b", 3),
    (r"full[- ]?stack", 3), (r"systems? (engineer|administrator|admin)|sysadmin", 3),
    (r"release engineer|build engineer|automation engineer|tooling engineer", 3),
    (r"network (engineer|administrator)", 2.5), (r"security engineer|application security", 2),
    (r"front[- ]?end|mobile|android|ios|web (developer|engineer)", 2), (r"\b(developer|programmer)\b", 2),
    (r"data engineer|machine learning engineer|ml engineer", 2),
    (r"\bit (support|technician|specialist|administrator)\b|help ?desk", 1.5),
    (r"\bengineer(ing)?\b", 1.5), (r"technical|technology|\bplatform\b", 1),
]
# Titles of clearly non-technical jobs. Ignored if the title also names a core technical role.
HARD_EXCLUDE = re.compile(
    r"\b(sales|account (executive|manager|director)|business development|marketing|recruit(er|ing|ment)|"
    r"talent|human resources|hr (business|generalist|partner)|people (partner|operations|ops)|finance|financial|"
    r"accountant|accounting|legal|counsel|paralegal|designer|copywriter|content (writer|creator|strategist)|"
    r"social media|community manager|customer (success|support|service)|support (agent|specialist|engineer)|"
    r"technical support|office manager|executive assistant|supply chain|procurement|payroll|tax|audit|"
    r"compliance|public relations|brand|seo|ppc|paid (search|social)|programmatic|events?|partnerships?|"
    r"advertis(?:ing|er)|ads?|scientist|researcher|analyst|product manager|project manager|program manager|solutions? (consultant|architect)|"
    r"pre-?sales|merchandis|buyer|nurse|driver|warehouse)\b",
    re.I,
)
CORE_TECH_OVERRIDE = re.compile(
    r"devops|\bsre\b|site reliability|back[- ]?end|software (engineer|developer)|cloud engineer|"
    r"infrastructure engineer|platform engineer|systems? engineer|full[- ]?stack", re.I)
ENTRY_WORDS_IN_TITLE = re.compile(
    r"\b(intern(ship)?s?|trainee|junior|jr\.?|graduate|entry[- ]level|working student|werkstudent|student|"
    r"apprentice(ship)?|early career|new grad|campus|co-?op|placement)\b", re.I)

DESC_TERMS = [r"devops", r"kubernetes|\bk8s\b", r"docker|container", r"terraform|infrastructure as code|\biac\b",
              r"ansible|puppet|chef\b", r"ci/?cd|continuous (integration|delivery|deployment)|jenkins|github actions|gitlab ci",
              r"\baws\b|amazon web services", r"\bazure\b", r"\bgcp\b|google cloud", r"linux|unix", r"\bbash\b|shell script",
              r"\bpython\b", r"golang", r"\bjava\b", r"c#|\.net\b", r"node\.?js", r"typescript|javascript", r"\brust\b",
              r"microservice", r"\brest(ful)?\b|\bapis?\b", r"\bsql\b|postgres|mysql|database", r"prometheus|grafana|observability|monitoring",
              r"networking|tcp/?ip|\bdns\b", r"\bcloud\b", r"software (development|engineering)|programming|coding",
              r"\bgit\b", r"distributed systems|scalab"]
DESC_TERMS = [re.compile(p, re.I) for p in DESC_TERMS]
DESC_CAP = 8


def description_tech_score(description):
    if not description:
        return 0, []
    hits = [p.pattern.split("|")[0] for p in DESC_TERMS if p.search(description)]
    return min(len(hits), DESC_CAP), hits


def evaluate_role(title, description=None):
    title_l = (title or "").lower()
    excluded = HARD_EXCLUDE.search(title_l)
    if excluded and CORE_TECH_OVERRIDE.search(title_l):
        excluded = None  # e.g. "Software Engineer, Sales Platform" is still a software job
    if excluded:
        return Verdict(FAIL, "ROLE_EXCLUDED_TITLE", f"non-technical title ({excluded.group(0)!r})", evidence=[excluded.group(0)])

    title_score, matched = 0.0, ""
    for pattern, weight in TITLE_TERMS:
        found = re.search(pattern, title_l)
        if found and weight > title_score:
            title_score, matched = weight, found.group(0)
    if title_score >= 3:
        return Verdict(PASS, "ROLE_TITLE_MATCH", f"title names a target role ({matched!r})", title_score, [matched])

    has_description = bool(description and len(description) >= 150)
    desc_score, hits = description_tech_score(description) if has_description else (0, [])
    if has_description:
        if title_score >= 1.5 and desc_score >= 2:
            return Verdict(PASS, "ROLE_DESCRIPTION_MATCH", f"generic engineering title ({matched!r}) with technical description",
                           title_score + desc_score / 2, hits[:6])
        if title_score >= 1 and desc_score >= 3:
            return Verdict(PASS, "ROLE_DESCRIPTION_MATCH", f"technical description ({desc_score} target skills)", title_score + desc_score / 2, hits[:6])
        if title_score == 0 and desc_score >= 5:
            return Verdict(PASS, "ROLE_DESCRIPTION_ONLY", f"title has no keyword but the description is strongly technical ({desc_score} skills)",
                           desc_score / 2, hits[:6])
        return Verdict(FAIL, "ROLE_NO_TECH_SIGNAL", f"description has little technical content ({desc_score} target skills)", desc_score / 2)

    # No usable description. None = not fetched yet (can be fetched); "" or very short = the source has none.
    plausible = title_score >= 1.5 or ENTRY_WORDS_IN_TITLE.search(title_l)
    if plausible and description is None:
        return Verdict(UNKNOWN, "ROLE_NEEDS_DESCRIPTION", "generic or entry-level title: description needed", title_score)
    if plausible:
        return Verdict(REVIEW, "ROLE_UNVERIFIED", "generic or entry-level title and no description available to confirm the role", title_score)
    return Verdict(FAIL, "ROLE_TITLE_ONLY", "no technical keyword in the title and no entry-level marker (description not read)", 0.0)


# ---------------------------------------------------------------- 2. experience level
SENIOR_TITLE = re.compile(
    r"\b(senior|sr\.?|staff|principal|lead|head of|director|vp|vice president|manager|chief|architect|"
    r"distinguished|fellow|expert|iii|iv|ii)\b", re.I)
ENTRY_TITLE = re.compile(
    r"\b(intern(ship)?s?|trainee|junior|jr\.?|graduate|entry[- ]level|working student|werkstudent|student|"
    r"apprentice(ship)?|early career|new grad|campus|co-?op|placement|associate|engineer i|developer i)\b", re.I)
INTERN_STYLE = re.compile(r"\b(intern(ship)?s?|trainee|working student|werkstudent|student|apprentice(ship)?|co-?op|placement)\b", re.I)
ENTRY_DESCRIPTION = re.compile(
    r"no (prior |previous )?(work |professional |industry )?experience (is )?(required|necessary|needed)|"
    r"recent graduates?|new graduates?|currently (enrolled|studying|pursuing)|final[- ]year|graduating|"
    r"university students?|early[- ]career|entry[- ]level|will train you|learn on the job", re.I)
SUBSTANTIAL = re.compile(r"extensive (professional )?experience|substantial (professional )?experience|"
                         r"significant (professional )?experience|proven track record", re.I)
NUMBER_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10}
YEARS_PATTERN = re.compile(
    r"(?<![\w.])(\d{1,2}|one|two|three|four|five|six|seven|eight|nine|ten)\s*(?:\+|plus)?"
    r"(?:\s*(?:-|–|to)\s*(\d{1,2}))?\s*\+?\s*(?:years?|yrs?)\b", re.I)


def years_required(description):
    """Largest 'minimum years of experience' stated in the text, or None. Ranges use their lower bound."""
    best, evidence = None, ""
    for found in YEARS_PATTERN.finditer(description or ""):
        window = description[max(0, found.start() - 70): found.end() + 90].lower()
        if "experience" not in window and "exp." not in window:
            continue  # "founded 10 years ago", "5 years of age"...
        if re.search(r"graduat|degree|alumni", window[:75]):
            continue  # "graduated within the last 2 years"
        raw = found.group(1).lower()
        value = NUMBER_WORDS.get(raw) or (int(raw) if raw.isdigit() else None)
        if value is not None and (best is None or value > best):
            best, evidence = value, found.group(0).strip()
    return best, evidence


def evaluate_level(title, description=None, employment_type=None):
    title_l = (title or "").lower()
    senior = SENIOR_TITLE.search(title_l)
    entry_title = ENTRY_TITLE.search(title_l)
    intern_like = bool(INTERN_STYLE.search(title_l)) or "intern" in (employment_type or "").lower()

    if senior and not intern_like:
        return Verdict(FAIL, "LEVEL_SENIOR_TITLE", f"senior-level title ({senior.group(0)!r})", evidence=[senior.group(0)])
    if intern_like:
        return Verdict(PASS, "LEVEL_INTERN", "internship / student position", 3.0)

    years, years_text = years_required(description) if description else (None, "")
    if years is not None and years >= 3:
        return Verdict(FAIL, "LEVEL_YEARS_REQUIRED", f"requires {years}+ years of experience ({years_text!r})", evidence=[years_text])
    if description and SUBSTANTIAL.search(description) and not entry_title:
        found = SUBSTANTIAL.search(description).group(0)
        return Verdict(FAIL, "LEVEL_SUBSTANTIAL_EXPERIENCE", f"asks for {found!r}", evidence=[found])
    if entry_title:
        note = f" (description asks for {years} years, borderline)" if years == 2 else ""
        return Verdict(PASS, "LEVEL_ENTRY_TITLE", f"entry-level marker in title ({entry_title.group(0)!r}){note}", 2.0)
    if description and ENTRY_DESCRIPTION.search(description):
        return Verdict(PASS, "LEVEL_ENTRY_DESCRIPTION", f"description welcomes beginners ({ENTRY_DESCRIPTION.search(description).group(0)!r})", 1.5)
    if description is None:
        return Verdict(UNKNOWN, "LEVEL_NEEDS_DESCRIPTION", "no level marker in the title: description needed")
    if years is not None and years <= 2:
        return Verdict(PASS if years <= 1 else REVIEW, "LEVEL_LOW_YEARS", f"asks for {years} year(s) of experience", 1.0)
    return Verdict(REVIEW, "LEVEL_UNSPECIFIED", "no seniority stated in title or description: check the level yourself", 0.5)


# ---------------------------------------------------------------- 3. location eligibility
TETOVO = word_regex("tetovo", "tetova")
SKOPJE = word_regex("skopje", "skopie")
PRISHTINA = word_regex("prishtina", "pristina", "prishtine", "pristine", "prishtine")
COUNTRY_KS_MK = word_regex("kosovo", "kosova", "north macedonia", "n\\.? ?macedonia", "macedonia", "rnm")
BALKANS = word_regex("western balkans", "balkans?")
REMOTE_WORD = re.compile(r"remote|work from home|home[- ]?based|wfh|distributed|work from anywhere|anywhere")
HYBRID_WORD = re.compile(r"hybrid")
ONSITE_WORD = re.compile(r"on[- ]?site|in[- ]office|office[- ]based|in[- ]person|on location")
GLOBAL_WORD = word_regex("worldwide", "anywhere in the world", "anywhere", "global(ly)?", "work from anywhere", "any country")
EUROPE_WORD = word_regex("europe(an)?", "emea", "cet", "eastern europe", "central europe")
EU_ONLY_WORD = word_regex("eu", "european union", "eea", "eu/eea")
OTHER_PLACES = word_regex(
    "us", "usa", "u\\.s\\.a?\\.?", "united states", "canada", "mexico", "brazil", "argentina", "colombia", "chile", "peru",
    "uk", "united kingdom", "england", "scotland", "wales", "ireland", "germany", "france", "spain", "italy", "portugal",
    "netherlands", "belgium", "switzerland", "austria", "poland", "czech(ia| republic)?", "romania", "bulgaria",
    "hungary", "greece", "croatia", "serbia", "slovenia", "slovakia", "lithuania", "latvia", "estonia", "finland",
    "sweden", "norway", "denmark", "iceland", "ukraine", "turkey", "israel", "uae", "united arab emirates", "dubai",
    "india", "singapore", "japan", "korea", "china", "hong kong", "taiwan", "australia", "new zealand",
    "south africa", "nigeria", "kenya", "egypt", "berlin", "london", "paris", "madrid", "barcelona", "amsterdam",
    "dublin", "munich", "vienna", "zurich", "warsaw", "bucharest", "lisbon", "new york", "san francisco", "seattle",
    "austin", "boston", "chicago", "toronto", "vancouver", "sydney", "bangalore", "tel aviv",
    "americas", "north america", "latin america", "latam", "apac",
    "asia( pacific)?", "africa", "middle east", "pst", "est", "pacific time", "eastern time")

# Restrictions found in descriptions (applied to remote jobs whose region is not already settled)
RESTRICTION_PATTERNS = [
    re.compile(r"(?:must|should|need to|have to)\s+(?:be\s+)?(?:located|based|reside|resident|live|living|work)\s+(?:in|within|from)\s+(?:the\s+)?([a-z][a-z ,/&.'-]{1,70})"),
    re.compile(r"\b(?:us|u\.s\.|usa|united states|uk|canada|german|eu|european)[- ]based\b"),
    re.compile(r"(?:authori[sz]ed|eligible|legally (?:entitled|able)|right)\s+to\s+work\s+in\s+(?:the\s+)?([a-z][a-z ,/&.'-]{1,50})"),
    re.compile(r"(?:us|u\.s\.|american|united states)\s+(?:citizens?|citizenship)|security clearance|clearance required"),
    re.compile(r"(?:open|available|hiring)\s+(?:only\s+)?to\s+(?:candidates|applicants|residents)\s+(?:in|from|located in)\s+(?:the\s+)?([a-z][a-z ,/&.'-]{1,50})"),
]
SENTENCE_END = re.compile(r"[.;\n]")
GLOBAL_DESCRIPTION = re.compile(
    r"work(?:ing)? from anywhere|anywhere in the world|hire (?:talent |people |candidates |engineers )?(?:from )?"
    r"(?:anywhere|worldwide|globally|around the world)|remote (?:anywhere|worldwide|globally)|worldwide|any country|"
    r"globally distributed|fully distributed")
NEGATION = re.compile(r"(?:\bnot\b|\bno\b|outside|exclud\w*|except|unable|cannot|can't)[^.]{0,30}$")


def describe_restriction(description):
    """Return ('allow'|'restrict'|None, evidence) for geographic wording in a description."""
    if not description:
        return None, ""
    text = normalize(description)
    for pattern in (COUNTRY_KS_MK, BALKANS):
        for found in pattern.finditer(text):
            if not NEGATION.search(text[max(0, found.start() - 40): found.start()]):
                return "allow", found.group(0)
    restriction = _description_restriction(text)
    if restriction:
        return "restrict", restriction
    global_found = GLOBAL_DESCRIPTION.search(text)
    if global_found:
        return "global", global_found.group(0)
    return None, ""


def _description_restriction(text):
    for pattern in RESTRICTION_PATTERNS:
        for found in pattern.finditer(text):
            phrase = SENTENCE_END.split(found.group(0))[0]
            if OTHER_PLACES.search(phrase) or EU_ONLY_WORD.search(phrase) or EUROPE_WORD.search(phrase) or "citizen" in phrase or "clearance" in phrase:
                return phrase.strip()
    return None


def detect_arrangement(text, workplace_type=None, remote_flag=None):
    text = normalize(text)
    wt = normalize(workplace_type or "")
    for source in (wt, text):
        if not source:
            continue
        if HYBRID_WORD.search(source):
            return "hybrid"
        if ONSITE_WORD.search(source) or source in ("onsite", "on-site"):
            return "onsite"
        if REMOTE_WORD.search(source):
            return "remote"
    if remote_flag is True:
        return "remote"
    return None


def evaluate_remote(segment, description):
    """Fully remote job in a location that is not Tetovo/Skopje/Prishtina."""
    verdict, evidence = describe_restriction(description)
    if COUNTRY_KS_MK.search(segment) or BALKANS.search(segment):
        return Verdict(PASS, "LOC_REMOTE_KS_MK", "remote and explicitly includes Kosovo / North Macedonia", evidence=[segment])
    if verdict == "allow":
        return Verdict(PASS, "LOC_REMOTE_EXPLICIT_ALLOW", f"remote; description explicitly allows Kosovo / North Macedonia ({evidence!r})", evidence=[evidence])

    europe = EUROPE_WORD.search(segment)
    eu_only = None if europe else EU_ONLY_WORD.search(segment)
    other = OTHER_PLACES.search(segment)
    global_label = GLOBAL_WORD.search(segment)

    if other and not europe and not global_label:
        return Verdict(FAIL, "LOC_REMOTE_RESTRICTED", f"remote but limited to {other.group(0)!r}", evidence=[other.group(0)])
    if eu_only and not global_label:
        return Verdict(FAIL, "LOC_REMOTE_EU_ONLY", "remote but limited to the EU/EEA; Kosovo and North Macedonia are not EU members",
                       evidence=[eu_only.group(0)])
    if verdict == "restrict":
        return Verdict(FAIL, "LOC_REMOTE_DESCRIPTION_RESTRICTED", f"description restricts where you may work ({evidence!r})", evidence=[evidence])
    if global_label and GLOBAL_REMOTE_IS_ELIGIBLE:
        return Verdict(PASS, "LOC_REMOTE_GLOBAL", f"remote from anywhere ({global_label.group(0)!r})", evidence=[global_label.group(0)])
    if verdict == "global" and GLOBAL_REMOTE_IS_ELIGIBLE:
        return Verdict(PASS, "LOC_REMOTE_GLOBAL_DESCRIPTION", f"description says the role is open worldwide ({evidence!r})", evidence=[evidence])
    if description is None:
        label = "Europe/EMEA remote" if europe else "remote with no region stated"
        return Verdict(UNKNOWN, "LOC_NEEDS_DESCRIPTION", f"{label}: description needed to check geographic restrictions")
    if europe:
        return Verdict(REVIEW, "LOC_EUROPE_REMOTE_UNVERIFIED", "Europe/EMEA remote; no restriction found in the description, verify before applying")
    return Verdict(REVIEW, "LOC_REMOTE_REGION_UNSTATED", "remote, but neither the title nor the description says which countries are allowed")


def evaluate_segment(segment, arrangement_hint, description, remote_flag):
    s = normalize(segment)
    arrangement = detect_arrangement(s) or arrangement_hint
    if TETOVO.search(s):
        return Verdict(PASS, "LOC_TETOVO", f"Tetovo: {arrangement or 'any arrangement'} accepted", evidence=[segment])
    if SKOPJE.search(s) or PRISHTINA.search(s):
        city = "Skopje" if SKOPJE.search(s) else "Prishtina"
        if arrangement in ("hybrid", "remote"):
            return Verdict(PASS, "LOC_HYBRID_LOCAL", f"{city}: {arrangement} accepted", evidence=[segment])
        if arrangement == "onsite":
            return Verdict(FAIL, "LOC_LOCAL_ONSITE", f"{city}: fully on-site is not accepted", evidence=[segment])
        return Verdict(REVIEW, "LOC_LOCAL_ARRANGEMENT_UNKNOWN", f"{city}: on-site vs hybrid is not stated, check the posting", evidence=[segment])
    if arrangement == "remote":
        return evaluate_remote(s, description)
    if arrangement in ("hybrid", "onsite"):
        return Verdict(FAIL, "LOC_ONSITE_OTHER", f"{arrangement} role at an inaccessible location ({segment.strip()!r})", evidence=[segment])
    if COUNTRY_KS_MK.search(s):
        return Verdict(REVIEW, "LOC_KS_MK_ARRANGEMENT_UNKNOWN", f"in Kosovo / North Macedonia but arrangement and city unclear ({segment.strip()!r})")
    if s.strip():
        return Verdict(FAIL, "LOC_NO_REMOTE_INDICATED", f"office location {segment.strip()!r} and no remote option indicated", evidence=[segment])
    return Verdict(REVIEW, "LOC_UNKNOWN", "no location information")


def evaluate_location(location, remote_flag=None, workplace_type=None, description=None, title=None):
    """Return a Verdict whose status maps to ELIGIBLE (pass) / INELIGIBLE (fail) / MANUAL_REVIEW (review)."""
    location = location or ""
    segments = [p for p in re.split(r"\s*(?:;|\||•|\n|\bor\b)\s*", location) if p.strip()] or [""]
    hint = detect_arrangement(" ".join(filter(None, [workplace_type, title if title and REMOTE_WORD.search(normalize(title)) else ""])),
                              None, remote_flag)
    results = [evaluate_segment(seg, hint, description, remote_flag) for seg in segments]
    rank = {PASS: 0, UNKNOWN: 1, REVIEW: 2, FAIL: 3}
    best = min(results, key=lambda v: rank[v.status])
    if best.status == FAIL and len(results) > 1:
        best = Verdict(FAIL, best.code, best.reason + f" (all {len(results)} listed locations checked)", evidence=best.evidence)
    return best


def location_label(verdict):
    return {PASS: ELIGIBLE, FAIL: INELIGIBLE}.get(verdict.status, MANUAL_REVIEW)


# ---------------------------------------------------------------- combining the three checks
def evaluate_job(job):
    """Run the three independent checks and reduce them to exactly one outcome."""
    description = job.description  # None = not fetched yet, "" = the source has no description
    role = evaluate_role(job.title, description)
    level = evaluate_level(job.title, description, job.employment_type)
    location = evaluate_location(job.location, job.remote, job.workplace_type, description, job.title)

    stages = [("role", role), ("level", level), ("location", location)]
    failed = [name for name, verdict in stages if verdict.status == FAIL]
    outcome_for = {"role": REJECTED_ROLE, "level": REJECTED_LEVEL, "location": REJECTED_LOCATION}
    needs_description = any(v.status == UNKNOWN for _, v in stages)
    priority = role.score + level.score + (1.0 if location.status == PASS else 0.0)

    if failed:  # first failing stage in role -> level -> location order is the single attributed reason
        first = failed[0]
        verdict = dict(stages)[first]
        return Evaluation(role, level, location, outcome_for[first], verdict.code, verdict.reason, failed, False, priority)
    if needs_description:
        waiting = next(v for _, v in stages if v.status == UNKNOWN)
        return Evaluation(role, level, location, DEFERRED, waiting.code, waiting.reason, [], True, priority)
    uncertain = [(n, v) for n, v in stages if v.status == REVIEW]
    if uncertain:
        name, verdict = uncertain[0]
        reasons = "; ".join(f"{n}: {v.reason}" for n, v in uncertain)
        return Evaluation(role, level, location, MANUAL, verdict.code, reasons, [], False, priority - 1.0)
    return Evaluation(role, level, location, ACCEPTED, "ALL_PASS", "relevant role, suitable level, eligible location", [], False, priority)
