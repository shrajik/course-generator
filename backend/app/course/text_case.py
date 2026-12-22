"""Sentence case for short visual-content labels (flowcharts, infographics,
diagrams, SmartArt, axis/legend text) - client requirement: every label
should read "Capitalize only the first word (plus real proper nouns and
acronyms)", not Title Case or a raw, unformatted identifier, and the same
rule should apply everywhere rather than being special-cased per diagram
kind. This is the one shared layer every diagram/concept-visual pipeline
calls after it has its final spec (see app.services.diagram_label_casing),
so there is exactly one place that knows what "correct" casing looks like.

Deliberately scoped to short labels only - never a node's longer free-text
`detail`/`description` field, which is ordinary prose (often several
sentences, routinely naming people, products or other proper nouns this
module has no way to recognise) and is already expected to arrive correctly
cased from the model; flattening it the same way a two-word label is
flattened would be the "damage technical terms" failure mode this module
exists to avoid, not fix.
"""

from __future__ import annotations

import re

# Canonical casing for a single, space-free technical word or acronym,
# looked up by its lowercase form. Extend this, not the algorithm below, to
# teach it a new term - the whole point of centralising this is that no
# diagram kind ever needs its own capitalization rule.
KNOWN_CASINGS: dict[str, str] = {
    "iam": "IAM", "api": "API", "sql": "SQL", "aws": "AWS", "gcp": "GCP",
    "azure": "Azure", "github": "GitHub", "gitlab": "GitLab", "python": "Python",
    "javascript": "JavaScript", "typescript": "TypeScript", "devops": "DevOps",
    "html": "HTML", "css": "CSS", "json": "JSON", "yaml": "YAML", "xml": "XML",
    "http": "HTTP", "https": "HTTPS", "url": "URL", "uri": "URI", "ui": "UI",
    "ux": "UX", "db": "DB", "sdk": "SDK", "cli": "CLI", "cpu": "CPU", "gpu": "GPU",
    "ram": "RAM", "os": "OS", "ip": "IP", "tcp": "TCP", "udp": "UDP", "dns": "DNS",
    "vpn": "VPN", "saas": "SaaS", "paas": "PaaS", "iaas": "IaaS", "crud": "CRUD",
    "orm": "ORM", "jwt": "JWT", "oauth": "OAuth", "oauth2": "OAuth2", "saml": "SAML",
    "oidc": "OIDC", "mfa": "MFA", "sso": "SSO", "iot": "IoT", "ml": "ML", "ai": "AI",
    "nlp": "NLP", "llm": "LLM", "gpt": "GPT", "nodejs": "Node.js", "docker": "Docker",
    "kubernetes": "Kubernetes", "k8s": "K8s", "mysql": "MySQL", "postgresql": "PostgreSQL",
    "postgres": "Postgres", "mongodb": "MongoDB", "redis": "Redis", "nginx": "NGINX",
    "linux": "Linux", "macos": "macOS", "ios": "iOS", "android": "Android",
    "ec2": "EC2", "s3": "S3", "rds": "RDS", "vpc": "VPC", "arn": "ARN", "kms": "KMS",
    "acl": "ACL", "waf": "WAF", "cdn": "CDN", "alb": "ALB", "elb": "ELB", "iso": "ISO",
    "qa": "QA", "ci": "CI", "cd": "CD", "faq": "FAQ", "kpi": "KPI", "roi": "ROI",
    "seo": "SEO", "crm": "CRM", "erp": "ERP", "etl": "ETL", "csv": "CSV", "pdf": "PDF",
    # A handful of the cloud product/service names this app's own course
    # content most often names (AWS/Azure/GCP security and architecture
    # courses) - not exhaustive (no finite list can be), but enough that
    # the common ones don't get flattened to a lowercase common word.
    "lambda": "Lambda", "fargate": "Fargate", "cognito": "Cognito", "aurora": "Aurora",
    "redshift": "Redshift", "sagemaker": "SageMaker", "cloudfront": "CloudFront",
    "cloudwatch": "CloudWatch", "cloudformation": "CloudFormation", "dynamodb": "DynamoDB",
    "guardduty": "GuardDuty", "terraform": "Terraform", "jenkins": "Jenkins",
    "ansible": "Ansible", "okta": "Okta", "auth0": "Auth0", "stripe": "Stripe",
}

# Multi-word technical phrases - checked (case-insensitively, whole words
# only) before the single-word pass, so "rest api" -> "REST API" rather
# than "Rest API" (the single-word pass alone can't know "rest" is part of
# an acronym phrase; it would otherwise just capitalize it as an ordinary
# word).
_MULTI_WORD_CASINGS: dict[str, str] = {
    "rest api": "REST API",
    "ci/cd": "CI/CD",
    "node.js": "Node.js",
}

# A short, already-uppercase, alphabetic word is treated as an unrecognised
# acronym (AWS course content is full of these: VPC, ARN, KMS...) and left
# alone - UNLESS it's one of these common short English words, which are
# far more likely to be stray caps-lock than a real acronym.
_COMMON_SHORT_WORDS = frozenset({
    "the", "and", "for", "are", "but", "not", "all", "any", "can", "has",
    "had", "was", "will", "with", "from", "this", "that", "your", "you",
    "its", "out", "new", "who", "how", "why", "yes", "now",
})

_WORD_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z0-9.+#/'-]*")
_PUNCT = ".,;:!?()[]{}\"'"
_SENTENCE_BREAK_RE = re.compile(r"[.:;!?]")
# A compound identifier like "AdminPolicy"/"OldTeamPolicy": one run of
# letters/digits with no spaces of its own, but with an internal
# lower-to-upper transition - the signature of a programmatic name that was
# never meant to be read as-is.
_COMPOUND_SIGNAL_RE = re.compile(r"[a-z][A-Z]")
# Splits a PascalCase/camelCase run into words, keeping a run of capitals
# that is itself an acronym together (e.g. "XMLParser" -> ["XML", "Parser"]).
_PASCAL_SPLIT_RE = re.compile(r"[A-Z]+(?=[A-Z][a-z0-9])|[A-Z]?[a-z0-9]+|[A-Z]+")
# A standalone "vs" (not already "vs.") reads as an abbreviation needing its
# period, the one explicit non-casing correction the client asked for by
# example - narrow (word-boundary, case-insensitive, never touches "versus").
_VS_RE = re.compile(r"\bvs\b(?!\.)", re.IGNORECASE)


def _apply_known_phrases(text: str) -> str:
    for phrase, canonical in _MULTI_WORD_CASINGS.items():
        text = re.sub(re.escape(phrase), canonical, text, flags=re.IGNORECASE)
    return text


def _split_compound_identifier(word: str) -> str:
    """"DevOpsPolicy" -> "DevOps Policy": split on PascalCase boundaries,
    then re-merge any two adjacent pieces that spell a known compound term
    (so "Dev" + "Ops" becomes "DevOps" again, not two separate words)."""
    chunks = _PASCAL_SPLIT_RE.findall(word)
    if len(chunks) < 2:
        return word
    merged: list[str] = []
    i = 0
    while i < len(chunks):
        if i + 1 < len(chunks):
            combined = (chunks[i] + chunks[i + 1]).lower()
            if combined in KNOWN_CASINGS:
                merged.append(KNOWN_CASINGS[combined])
                i += 2
                continue
        merged.append(chunks[i])
        i += 1
    return " ".join(merged)


def _is_intentionally_cased(core: str) -> bool:
    """A word with a capital letter after its first character (JavaScript,
    GitHub, OAuth, iPhone...) is almost always a deliberately-cased brand or
    technical name, even when it isn't in KNOWN_CASINGS - never flattened."""
    return any(c.isupper() for c in core[1:]) and any(c.islower() for c in core)


def _word_casing(word: str, *, is_sentence_start: bool) -> str:
    stripped_left = len(word) - len(word.lstrip(_PUNCT))
    stripped_right = len(word) - len(word.rstrip(_PUNCT))
    lead = word[:stripped_left]
    core = word[stripped_left: len(word) - stripped_right] if stripped_right else word[stripped_left:]
    trail = word[len(word) - stripped_right:] if stripped_right else ""
    if not core:
        return word

    lower = core.lower()
    if lower in KNOWN_CASINGS:
        replaced = KNOWN_CASINGS[lower]
    elif core.isupper() and core.isalpha() and len(core) <= 5 and lower not in _COMMON_SHORT_WORDS:
        replaced = core
    elif _is_intentionally_cased(core):
        replaced = core
    else:
        replaced = lower
        if is_sentence_start:
            replaced = replaced[0].upper() + replaced[1:]
    return lead + replaced + trail


def to_sentence_case(text: str) -> str:
    """Sentence case for one short visual label: capitalize the first word
    of the label (and of each clause after a `. : ; ! ?`), lowercase every
    other ordinary word, and leave a recognised acronym, brand name or
    already-deliberately-cased word untouched. Safe to call on text that is
    already correctly cased - idempotent, and `""` passes through as-is."""
    if not isinstance(text, str) or not text.strip():
        return text

    working = _apply_known_phrases(text)
    if " " not in working and _COMPOUND_SIGNAL_RE.search(working) and working.lower() not in KNOWN_CASINGS:
        working = _split_compound_identifier(working)

    pieces: list[str] = []
    prev_end = 0
    sentence_start = True
    for match in _WORD_TOKEN_RE.finditer(working):
        gap = working[prev_end:match.start()]
        if prev_end != 0:
            sentence_start = bool(_SENTENCE_BREAK_RE.search(gap))
        pieces.append(gap)
        pieces.append(_word_casing(match.group(0), is_sentence_start=sentence_start))
        prev_end = match.end()
        sentence_start = False
    pieces.append(working[prev_end:])
    return _VS_RE.sub("vs.", "".join(pieces))
