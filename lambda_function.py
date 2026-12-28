import copy
import os
import re
from html.parser import HTMLParser
from typing import Any, Dict, Iterable, Optional
from urllib.parse import unquote, urlparse

from catalog_overlay import CATALOG_DOMAIN, CATALOG_PAGES, apply_catalog_overlay
from zoolanding_lambda_common import (
    alias_pk,
    bad_request,
    default_version_prefix,
    get_header_value,
    get_query_value,
    get_request_id,
    get_table,
    join_s3_key,
    load_item,
    load_json_from_s3,
    log,
    normalize_domain,
    normalize_route_path,
    not_found,
    now_iso,
    ok,
    server_error,
    site_pk,
)


CONFIG_TABLE_NAME = os.getenv("CONFIG_TABLE_NAME", "zoolanding-config-registry")
CONFIG_PAYLOADS_BUCKET_NAME = os.getenv("CONFIG_PAYLOADS_BUCKET_NAME", "zoolanding-config-payloads")
CANONICAL_NOT_FOUND_DOMAIN = os.getenv("CANONICAL_NOT_FOUND_DOMAIN", "zoolandingpage.com.mx")
CONTENT_HUB_METADATA_TABLE_NAME = os.getenv("CONTENT_HUB_METADATA_TABLE_NAME", "").strip()
CONTENT_HUB_METADATA_TABLE_NAME_TEST = os.getenv("CONTENT_HUB_METADATA_TABLE_NAME_TEST", "").strip()
CONTENT_HUB_METADATA_TABLE_NAME_PROD = os.getenv("CONTENT_HUB_METADATA_TABLE_NAME_PROD", "").strip()
CONTENT_HUB_PACKAGES_BUCKET_NAME = os.getenv("CONTENT_HUB_PACKAGES_BUCKET_NAME", "").strip()
CONTENT_HUB_PACKAGES_BUCKET_NAME_TEST = os.getenv("CONTENT_HUB_PACKAGES_BUCKET_NAME_TEST", "").strip()
CONTENT_HUB_PACKAGES_BUCKET_NAME_PROD = os.getenv("CONTENT_HUB_PACKAGES_BUCKET_NAME_PROD", "").strip()
CONTENT_HUB_QUERY_PAGE_SIZE = 200
CONTENT_HUB_QUERY_MAX_PAGES = 2
CONTENT_HUB_QUERY_MAX_ITEMS = CONTENT_HUB_QUERY_PAGE_SIZE * CONTENT_HUB_QUERY_MAX_PAGES
CONTENT_HUB_MAX_HUBS_PER_REQUEST = 4
SAFE_CONTENT_HUB_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
LOCALE_CODE_RE = re.compile(
    r"^[A-Za-z]{2,3}(?:-[A-Za-z]{4})?(?:-(?:[A-Za-z]{2}|[0-9]{3}))?"
    r"(?:-(?:[A-Za-z0-9]{5,8}|[0-9][A-Za-z0-9]{3}))*$"
)
PUBLIC_SENSITIVE_SAFE_KEY_CONTEXTS = {
    "mfaSoftwareTokenEnabled": (("runtime_data_source", "mapper", "fields"),),
    "piiPolicy": (("runtime_content_hub", "analytics_context"),),
    "csrfCookieName": (("runtime_auth", "session"),),
    "challengeCsrfCookieName": (("runtime_auth", "session"),),
    "mfaEnrollCsrfCookieName": (("runtime_auth", "session"),),
    "csrfHeaderName": (("runtime_auth", "session"),),
}
PUBLIC_SENSITIVE_KEY_SEGMENTS = frozenset({
    "token", "secret", "credential", "credentials", "password", "passphrase",
    "authorization", "rfc", "curp", "clabe", "cvv", "cvc", "pii",
})
PUBLIC_SENSITIVE_KEY_PHRASES = (
    "api_key", "private_key", "private_data", "server_only", "server_policy",
    "internal_policy", "auth_header", "upstream_headers", "table_name", "bucket_name",
    "lambda_arn", "groups_to_roles", "signed_url", "tenant_id", "customer_tax_id",
    "customer_rfc", "customer_curp", "tax_id", "bank_account", "bank_clabe",
    "routing_number", "card_number", "aws_secret", "aws_access", "csrf_cookie_name",
    "challenge_csrf_cookie_name", "mfa_enroll_csrf_cookie_name", "csrf_header_name",
)
PUBLIC_SENSITIVE_COLLAPSED_KEY_FRAGMENTS = frozenset(
    phrase.replace("_", "")
    for phrase in PUBLIC_SENSITIVE_KEY_PHRASES
) | frozenset({
    "token", "secret", "credential", "credentials", "password", "passphrase",
    "authorization", "rfc", "curp", "clabe", "cvv", "cvc", "pii",
})
CONTENT_HUB_UNSAFE_VALUE_RE = re.compile(
    r"(?:javascript:|data:|X-Amz-Signature|X-Amz-Credential|X-Amz-Security-Token|"
    r"AWSAccessKeyId=|Signature=|Expires=|ssm:/|secretsmanager:/)",
    re.I,
)
PUBLIC_FONT_FAMILY_RE = re.compile(r"[A-Za-z][A-Za-z0-9]*(?:[ -][A-Za-z0-9]+)*")
PUBLIC_FONT_SOURCE_RE = re.compile(
    r"(?!.*[\x00-\x20\x7f])(?:/(?!/)|https://[A-Za-z0-9.-]+/)"
    r"(?!\.{1,2}/)(?!.*[/]\.{1,2}/)[A-Za-z0-9._/-]+\.woff2"
)
PUBLIC_FONT_WEIGHT_RE = re.compile(r"(?:[1-9][0-9]{0,2}|1000)(?: (?:[1-9][0-9]{0,2}|1000))?")
PUBLIC_FONT_KEYS = frozenset({"family", "src", "weight", "style"})
_PUBLIC_VALUE_BLOCKED = object()


def _normalized_public_key_name(value: Any) -> str:
    text = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", str(value or ""))
    text = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", text)
    return re.sub(r"[^A-Za-z0-9]+", "_", text).strip("_").lower()


def _is_sensitive_public_key(value: Any, parent_path: tuple[str, ...] = ()) -> bool:
    raw_key = str(value or "")
    normalized = _normalized_public_key_name(value)
    if not normalized:
        return False
    safe_contexts = PUBLIC_SENSITIVE_SAFE_KEY_CONTEXTS.get(raw_key, ())
    if parent_path in safe_contexts:
        return False
    segments = frozenset(segment for segment in normalized.split("_") if segment)
    if segments.intersection(PUBLIC_SENSITIVE_KEY_SEGMENTS):
        return True
    padded = f"_{normalized}_"
    if any(f"_{phrase}_" in padded for phrase in PUBLIC_SENSITIVE_KEY_PHRASES):
        return True
    collapsed = normalized.replace("_", "")
    return any(fragment in collapsed for fragment in PUBLIC_SENSITIVE_COLLAPSED_KEY_FRAGMENTS)


def _is_record(value: Any) -> bool:
    return isinstance(value, dict)


def _deep_merge(base: Any, override: Any) -> Any:
    if _is_record(base) and _is_record(override):
        merged = {**base}
        for key, value in override.items():
            merged[key] = _deep_merge(merged.get(key), value) if key in merged else value
        return merged
    return override if override is not None else base


def _resolve_domain(event: Dict[str, Any]) -> str:
    domain = get_query_value(event, "domain")
    if domain:
        return normalize_domain(domain)
    return normalize_domain(
        get_header_value(event, "x-forwarded-host")
        or get_header_value(event, "host")
    )


def _resolve_path(event: Dict[str, Any]) -> str:
    explicit_path = get_query_value(event, "path")
    if explicit_path:
        return normalize_route_path(explicit_path)

    request_context = event.get("requestContext") or {}
    http = request_context.get("http") or {}
    raw_path = event.get("rawPath") or http.get("path") or "/"
    return normalize_route_path(str(raw_path))


def _normalize_aliases(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []

    normalized: list[str] = []
    seen: set[str] = set()
    for entry in value:
        alias = normalize_domain(entry)
        if not alias or alias in seen:
            continue
        seen.add(alias)
        normalized.append(alias)

    return normalized


def _normalize_environment(value: Any) -> str:
    environment = str(value or "production").strip().lower()
    if environment in {"prod", "live", "main"}:
        return "production"
    if environment in {"dev", "development", "local"}:
        return "test"
    if environment in {"testing", "stage", "staging"}:
        return "test"
    if environment in {"production", "test"}:
        return environment
    return "production"


def _requested_environment_override(event: Dict[str, Any]) -> Optional[str]:
    raw_environment = str(get_query_value(event, "environment") or "").strip().lower()
    if not raw_environment:
        return None
    if raw_environment not in {"production", "prod", "live", "main", "test", "testing", "stage", "staging", "dev", "development", "local"}:
        return None
    return _normalize_environment(raw_environment)


def _infer_environment_from_domain(domain: str) -> str:
    normalized = normalize_domain(domain)
    return "test" if normalized.startswith("test.") else "production"


def _normalize_environment_aliases(value: Any) -> Dict[str, list[str]]:
    if not isinstance(value, dict):
        return {}

    normalized: Dict[str, list[str]] = {}
    for environment, aliases in value.items():
        normalized_environment = _normalize_environment(environment)
        normalized_aliases = _normalize_aliases(aliases)
        if normalized_aliases:
            normalized[normalized_environment] = normalized_aliases
    return normalized


def _resolve_site_metadata(domain: str) -> tuple[str, Optional[Dict[str, Any]], Optional[str], str]:
    canonical_domain = normalize_domain(domain)
    if not canonical_domain:
        return "", None, None, "production"

    metadata = load_item(CONFIG_TABLE_NAME, site_pk(canonical_domain))
    if isinstance(metadata, dict):
        return canonical_domain, metadata, None, "production"

    alias_item = load_item(CONFIG_TABLE_NAME, alias_pk(canonical_domain), "SITE")
    if not isinstance(alias_item, dict):
        return canonical_domain, None, None, "production"

    target_domain = normalize_domain(alias_item.get("domain"))
    if not target_domain:
        return canonical_domain, None, None, "production"

    metadata = load_item(CONFIG_TABLE_NAME, site_pk(target_domain))
    if not isinstance(metadata, dict):
        return canonical_domain, None, None, "production"

    environment = _normalize_environment(alias_item.get("environment"))
    if environment == "production":
        aliases = _normalize_aliases(metadata.get("aliases"))
    else:
        aliases = _normalize_environment_aliases(metadata.get("environmentAliases")).get(environment, [])
    if canonical_domain not in aliases:
        return canonical_domain, None, None, "production"

    return target_domain, metadata, canonical_domain, environment


def _published_pointer(metadata: Dict[str, Any], environment: str) -> Optional[Dict[str, Any]]:
    published_environments = metadata.get("publishedEnvironments") if isinstance(metadata.get("publishedEnvironments"), dict) else {}
    if environment != "production":
        pointer = published_environments.get(environment)
        return pointer if isinstance(pointer, dict) else None

    legacy_pointer = metadata.get("published") if isinstance(metadata.get("published"), dict) else None
    if legacy_pointer:
        return legacy_pointer
    pointer = published_environments.get("production")
    return pointer if isinstance(pointer, dict) else None


def _public_content_hubs(metadata: Dict[str, Any]) -> list[Dict[str, Any]]:
    raw_hubs = metadata.get("contentHubs")
    if not isinstance(raw_hubs, list):
        return []

    public_hubs: list[Dict[str, Any]] = []
    for raw_hub in raw_hubs[:CONTENT_HUB_MAX_HUBS_PER_REQUEST]:
        if not isinstance(raw_hub, dict):
            continue
        hub_id = str(raw_hub.get("hubId") or "").strip()
        if not hub_id:
            continue
        public_hub: Dict[str, Any] = {
            "hubId": hub_id,
            "name": str(raw_hub.get("name") or hub_id).strip() or hub_id,
            "defaultLanguage": str(raw_hub.get("defaultLanguage") or "es").strip() or "es",
            "canonicalDraftDomain": normalize_domain(raw_hub.get("canonicalDraftDomain") or metadata.get("domain") or ""),
        }
        public_hubs.append(public_hub)
    return public_hubs


def _content_hub_table_name(environment: Optional[str] = None) -> str:
    normalized_environment = _normalize_environment(environment) if environment else ""
    env_specific = {
        "test": os.getenv("CONTENT_HUB_METADATA_TABLE_NAME_TEST", CONTENT_HUB_METADATA_TABLE_NAME_TEST).strip(),
        "production": os.getenv("CONTENT_HUB_METADATA_TABLE_NAME_PROD", CONTENT_HUB_METADATA_TABLE_NAME_PROD).strip(),
    }.get(normalized_environment, "")
    return env_specific or os.getenv("CONTENT_HUB_METADATA_TABLE_NAME", CONTENT_HUB_METADATA_TABLE_NAME).strip()


def _content_hub_packages_bucket_name(environment: Optional[str] = None) -> str:
    normalized_environment = _normalize_environment(environment) if environment else ""
    env_specific = {
        "test": os.getenv("CONTENT_HUB_PACKAGES_BUCKET_NAME_TEST", CONTENT_HUB_PACKAGES_BUCKET_NAME_TEST).strip(),
        "production": os.getenv("CONTENT_HUB_PACKAGES_BUCKET_NAME_PROD", CONTENT_HUB_PACKAGES_BUCKET_NAME_PROD).strip(),
    }.get(normalized_environment, "")
    return env_specific or os.getenv("CONTENT_HUB_PACKAGES_BUCKET_NAME", CONTENT_HUB_PACKAGES_BUCKET_NAME).strip()


def _content_hub_environment_segment(environment: str) -> str:
    return "prod" if _normalize_environment(environment) == "production" else _normalize_environment(environment)


def _safe_content_hub_id(value: Any) -> str:
    text = str(value or "").strip()
    return text if SAFE_CONTENT_HUB_ID_RE.fullmatch(text) else ""


def _safe_content_hub_path(value: Any) -> str:
    raw_path = str(value or "").strip()
    if not raw_path:
        return ""
    path = normalize_route_path(raw_path)
    if not path.startswith("/") or path.startswith("//") or "\\" in path or re.search(r"[\s\x00-\x1f\x7f]", path):
        return ""
    return path


def _safe_content_hub_bundle_key(
    value: Any,
    *,
    environment: str,
    hub_id: str,
    render_domain: str,
    locale: str,
    article_id: str,
) -> str:
    key = str(value or "").strip()
    if not key or "\\" in key or re.search(r"[\s\x00-\x1f\x7f]", key):
        return ""
    parts = [part for part in key.split("/") if part]
    if len(parts) != 9 or ".." in parts:
        return ""
    expected = [
        "content-hubs",
        _content_hub_environment_segment(environment),
        hub_id,
        "published",
        render_domain,
        locale,
        article_id,
    ]
    if parts[:7] != expected or not _safe_content_hub_id(parts[7]) or parts[8] != "bundle.json":
        return ""
    return "/".join(parts)


def _safe_content_hub_text(value: Any, max_length: int) -> str:
    text = str(value or "").strip()
    if re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", text):
        return ""
    return _repair_mojibake_text(text)[:max_length]


def _repair_mojibake_text(text: str) -> str:
    if not any(marker in text for marker in ("Ã", "Â", "â")):
        return text
    for encoding in ("latin-1", "cp1252"):
        try:
            repaired = text.encode(encoding).decode("utf-8")
        except (UnicodeEncodeError, UnicodeDecodeError):
            continue
        if _mojibake_score(repaired) < _mojibake_score(text):
            return repaired
    return text


def _mojibake_score(text: str) -> int:
    return sum(text.count(marker) for marker in ("Ã", "Â", "â"))


def _public_content_hub_payload(value: Any, parent_path: tuple[str, ...] = ()) -> Any:
    if isinstance(value, dict):
        output: Dict[str, Any] = {}
        for key, entry in value.items():
            normalized_key = _normalized_public_key_name(key)
            if _is_sensitive_public_key(key, parent_path):
                continue
            sanitized = _public_content_hub_payload(entry, parent_path + (normalized_key,))
            if sanitized is not _PUBLIC_VALUE_BLOCKED:
                output[key] = sanitized
        return output
    if isinstance(value, list):
        output = []
        for entry in value:
            sanitized = _public_content_hub_payload(entry, parent_path)
            if sanitized is not _PUBLIC_VALUE_BLOCKED:
                output.append(sanitized)
        return output
    if isinstance(value, str) and CONTENT_HUB_UNSAFE_VALUE_RE.search(value):
        return _PUBLIC_VALUE_BLOCKED
    return value


def _project_public_object(
    value: Any,
    allowed_keys: Iterable[str],
    *,
    base_path: tuple[str, ...] = (),
) -> Dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    projected = {
        key: value[key]
        for key in allowed_keys
        if key in value
    }
    sanitized = _public_content_hub_payload(projected, base_path)
    return sanitized if isinstance(sanitized, dict) else {}


def _runtime_content_hubs(site_config: Optional[Dict[str, Any]]) -> list[Dict[str, Any]]:
    runtime = site_config.get("runtime") if isinstance(site_config, dict) else None
    hubs = runtime.get("contentHubs") if isinstance(runtime, dict) else None
    if not isinstance(hubs, list):
        return []
    return [
        hub
        for hub in hubs[:CONTENT_HUB_MAX_HUBS_PER_REQUEST]
        if isinstance(hub, dict)
    ]


SHARED_ZOOSITE_HUB = "zoosite-main"
SHARED_ZOOSITE_OWNER = "zoositioweb.com.mx"
SHARED_ZOOSITE_READER = "zooberiahsystems.com"
SHARED_ZOOSITE_READER_PRIMARY_ARTICLE_IDS = frozenset({
    "art_20260620_blog_builder",
    "art_1783073141_bienvenida-al-blog-zoositioweb",
})


def _is_shared_zoosite_blog(domain: str, hub: Dict[str, Any]) -> bool:
    return (
        domain == SHARED_ZOOSITE_READER
        and hub.get("hubId") == SHARED_ZOOSITE_HUB
        and hub.get("ownerDraftDomain") == SHARED_ZOOSITE_OWNER
        and hub.get("source") == "authorized"
        and hub.get("canonicalMode") == "noindex-shared"
        and hub.get("routeBasePath") == hub.get("listPath") == "/blog"
        and hub.get("articlePathPattern") == "/blog/:categorySlug/:articleSlug"
    )


def _has_shared_zoosite_blog(site_config: Optional[Dict[str, Any]], path: str) -> bool:
    domain = normalize_domain((site_config or {}).get("domain"))
    return bool(re.fullmatch(r"/blog/[a-z0-9-]+/[a-z0-9-]+", path)) and any(
        _is_shared_zoosite_blog(domain, hub) for hub in _runtime_content_hubs(site_config)
    )


def _shared_zoosite_owner_hub(environment: str) -> Optional[Dict[str, Any]]:
    metadata = load_item(CONFIG_TABLE_NAME, site_pk(SHARED_ZOOSITE_OWNER))
    if not isinstance(metadata, dict):
        return None
    lifecycle = metadata.get("lifecycle")
    if isinstance(lifecycle, dict) and lifecycle.get("status", "active") != "active":
        return None
    published = _published_pointer(metadata, environment)
    if not published:
        return None
    version_id = str(published.get("versionId") or "").strip()
    prefix = str(published.get("prefix") or (default_version_prefix(SHARED_ZOOSITE_OWNER, version_id) if version_id else "")).strip()
    if not prefix:
        return None
    source = _load_payload(CONFIG_PAYLOADS_BUCKET_NAME, prefix, f"{SHARED_ZOOSITE_OWNER}/site-config.json")
    if not isinstance(source, dict) or normalize_domain(source.get("domain")) != SHARED_ZOOSITE_OWNER:
        return None
    return next((
        hub for hub in _runtime_content_hubs(source)
        if hub.get("hubId") == SHARED_ZOOSITE_HUB
        and hub.get("ownerDraftDomain") == SHARED_ZOOSITE_OWNER
        and hub.get("source") == "primary"
    ), None)


def _shared_zoosite_asset(value: Any) -> Any:
    if isinstance(value, str) and value.startswith("/") and not value.startswith("//") and "\\" not in value:
        return f"https://{SHARED_ZOOSITE_OWNER}{value}"
    return value


def _shared_zoosite_link(value: Any) -> Any:
    if isinstance(value, str) and (value.startswith("/blog/") or value == "/blog"):
        return value
    return _shared_zoosite_asset(value)


def _shared_zoosite_content(content: Any) -> Any:
    # Editorial bundles store Quill changes, while legacy published entries store HTML.
    if isinstance(content, dict) and isinstance(content.get("ops"), list):
        content = {"ops": _public_content_hub_payload(content["ops"])}
    else:
        content = _content_hub_article_content(content)
    if not isinstance(content, dict):
        return content
    ops = content.get("ops")
    for op in ops if isinstance(ops, list) else []:
        if not isinstance(op, dict):
            continue
        attributes = op.get("attributes")
        if isinstance(attributes, dict) and "link" in attributes:
            attributes["link"] = _shared_zoosite_link(attributes["link"])
        insert = op.get("insert")
        if isinstance(insert, dict) and "image" in insert:
            insert["image"] = _shared_zoosite_asset(insert["image"])
    if isinstance(content.get("html"), str):
        content["html"] = re.sub(
            r"""(\shref\s*=\s*)(["'])([^"']*)\2""",
            lambda match: f"{match[1]}{match[2]}{_shared_zoosite_link(match[3])}{match[2]}",
            content["html"],
            flags=re.IGNORECASE,
        )
        content["html"] = re.sub(
            r"""(<img\b[^<>]*?\ssrc\s*=\s*)(["'])([^"']*)\2""",
            lambda match: f"{match[1]}{match[2]}{_shared_zoosite_asset(match[3])}{match[2]}",
            content["html"],
            flags=re.IGNORECASE,
        )
    return content


def _shared_zoosite_article(article: Dict[str, Any]) -> Dict[str, Any]:
    article = _project_public_object(article, (
        "articleId", "locale", "status", "title", "path", "publishedAt", "summary", "categorySlug", "tags",
        "updatedAt", "canonicalPath", "articleContent", "imageSrc", "imageAlt", "authorLabel",
        "robots", "primarySite",
    ))
    if "articleContent" in article:
        article["articleContent"] = _shared_zoosite_content(article["articleContent"])
    if "imageSrc" in article:
        article["imageSrc"] = _shared_zoosite_asset(article["imageSrc"])
    return article


def _zoosite_article_delivery(article: Dict[str, Any], domain: str) -> Dict[str, Any]:
    if article.get("status") != "published" or article.get("visibility", "public") != "public":
        return article
    if not re.fullmatch(r"/blog/[a-z0-9-]+/[a-z0-9-]+", str(article.get("path", ""))):
        return article
    primary = article.get("primarySite")
    if primary not in (SHARED_ZOOSITE_OWNER, SHARED_ZOOSITE_READER):
        primary = (
            SHARED_ZOOSITE_READER
            if article.get("articleId") in SHARED_ZOOSITE_READER_PRIMARY_ARTICLE_IDS
            else SHARED_ZOOSITE_OWNER
        )
    directives = str(article.get("robots") or "").lower().split(",")
    index = "noindex" if domain != primary or "noindex" in directives else "index"
    follow = "nofollow" if "nofollow" in directives else "follow"
    robots = f"{index},{follow}"
    return {**article, "primarySite": primary, "robots": robots}


def _safe_content_hub_timestamp(value: Any) -> str:
    text = str(value or "").strip()
    return text if text and re.fullmatch(r"\d{4}-\d{2}-\d{2}T[0-9:.+-]+Z?", text) else ""


def _content_hub_article_localization(item: Dict[str, Any], locale: str) -> Optional[Dict[str, Any]]:
    localizations = item.get("localizations")
    if not isinstance(localizations, dict):
        return None
    for key, value in localizations.items():
        if _safe_content_hub_id(str(key).lower()) == locale and isinstance(value, dict):
            return value
    return None


def _content_hub_published_locales_only(hub: Dict[str, Any]) -> bool:
    """Opt in per hub; omitted policy preserves the legacy projection exactly."""
    if "localePolicy" not in hub:
        return False
    if hub["localePolicy"] != "published-only":
        raise ValueError("invalid_content_hub_locale_policy")
    return True


def _content_hub_article_content(value: Any) -> Optional[Any]:
    if isinstance(value, str):
        return _safe_content_hub_text(value, 50000)
    if not isinstance(value, dict):
        return None
    html = value.get("html")
    if not isinstance(html, str):
        return None
    sanitized_html = _safe_content_hub_text(html, 50000)
    return {"html": sanitized_html} if sanitized_html else None


def _safe_content_hub_image_src(value: Any) -> str:
    text = str(value or "").strip()
    if (
        not text
        or len(text) > 2048
        or "\\" in text
        or re.search(r"[\s\x00-\x1f\x7f]", text)
        or CONTENT_HUB_UNSAFE_VALUE_RE.search(text)
    ):
        return ""
    if text.startswith("/") and not text.startswith("//"):
        return text

    parsed = urlparse(text)
    if parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.password:
        return ""
    return text


def _content_hub_locale(hub: Dict[str, Any], lang: str) -> str:
    requested = _safe_content_hub_id(lang.lower())
    locales = hub.get("locales")
    allowed = {str(entry).strip().lower() for entry in locales} if isinstance(locales, list) else set()
    if requested and (not allowed or requested in allowed):
        return requested
    return _safe_content_hub_id(str(hub.get("defaultLocale") or hub.get("defaultLanguage") or "es").lower()) or "es"


def _normalize_locale(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    raw = value.strip()
    if not raw or not LOCALE_CODE_RE.fullmatch(raw):
        return ""

    parts = raw.split("-")
    normalized = [parts[0].lower()]
    for part in parts[1:]:
        if len(part) == 4 and part.isalpha():
            normalized.append(part[0].upper() + part[1:].lower())
        elif len(part) == 2 and part.isalpha():
            normalized.append(part.upper())
        else:
            normalized.append(part.lower())
    return "-".join(normalized)


def _supported_site_languages(site_config: Optional[Dict[str, Any]]) -> set[str]:
    if not isinstance(site_config, dict):
        return set()
    site = site_config.get("site")
    i18n = site.get("i18n") if isinstance(site, dict) else None
    entries = i18n.get("supportedLanguages") if isinstance(i18n, dict) else None
    if not isinstance(entries, list):
        return set()

    supported: set[str] = set()
    for entry in entries:
        raw_code = entry if isinstance(entry, str) else entry.get("code") if isinstance(entry, dict) else None
        normalized = _normalize_locale(raw_code)
        if normalized:
            supported.add(normalized)
    return supported


def _site_default_language(site_config: Optional[Dict[str, Any]]) -> str:
    if not isinstance(site_config, dict):
        return ""
    site = site_config.get("site")
    i18n = site.get("i18n") if isinstance(site, dict) else None
    return _safe_content_hub_id(str((i18n or {}).get("defaultLanguage") or "").lower()) if isinstance(i18n, dict) else ""


def _effective_route_language(
    route: Optional[Dict[str, Any]],
    requested_language: str,
    site_config: Optional[Dict[str, Any]],
) -> str:
    if isinstance(route, dict) and "language" in route:
        route_language = _normalize_locale(route.get("language"))
        if route_language:
            return route_language
    requested = _normalize_locale(requested_language)
    supported = _supported_site_languages(site_config)
    if requested in supported:
        return requested_language
    base_language = requested.split("-")[0]
    if base_language in supported:
        return base_language
    return requested_language or _site_default_language(site_config) or "en"


def _content_hub_taxonomy_slug(value: Any) -> str:
    if isinstance(value, str):
        return _safe_content_hub_id(value)
    if isinstance(value, dict):
        for field in ("slug", "taxonomyId", "label"):
            safe = _safe_content_hub_id(value.get(field))
            if safe:
                return safe
    return ""


def _content_hub_tags(value: Any) -> list[str]:
    raw_items = [part.strip() for part in value.split(",")] if isinstance(value, str) else value
    if not isinstance(raw_items, list):
        return []
    tags: list[str] = []
    seen: set[str] = set()
    for entry in raw_items:
        tag = _content_hub_taxonomy_slug(entry)
        if tag and tag not in seen:
            seen.add(tag)
            tags.append(tag)
    return tags[:20]


def _content_hub_comment_policy(value: Any) -> str:
    raw_value = value
    if isinstance(value, dict):
        mode = str(value.get("mode") or "").strip().lower()
        moderation = str(value.get("moderation") or "").strip().lower()
        if mode in {"off", "disabled"}:
            raw_value = "disabled"
        elif mode == "authenticated":
            raw_value = "authenticated"
        elif moderation:
            raw_value = "moderated"
    raw = str(raw_value or "").strip().lower().replace("_", "-")
    aliases = {
        "off": "disabled",
        "disabled": "disabled",
        "desactivados": "disabled",
        "public-moderated": "moderated",
        "publicos-moderacion": "moderated",
        "moderation": "moderated",
        "moderacion": "moderated",
        "authenticated-moderation": "authenticated",
        "authenticated-moderated": "authenticated",
        "auth-moderated": "authenticated",
        "autenticados-moderacion": "authenticated",
        "authenticated": "authenticated",
        "moderated": "moderated",
    }
    return aliases.get(raw, "moderated")


def _content_hub_interaction_policy(value: Any, default_moderation: str) -> Dict[str, Any]:
    if isinstance(value, dict):
        enabled = value.get("enabled")
        moderation = str(value.get("moderation") or default_moderation).strip()
    else:
        enabled = None
        moderation = default_moderation
    if moderation not in {"queue", "spam-check", "manual"}:
        moderation = default_moderation
    return {
        "enabled": bool(enabled) if isinstance(enabled, bool) else True,
        "moderation": moderation,
    }


def _content_hub_interaction_policies(value: Any) -> Dict[str, Any]:
    source = value if isinstance(value, dict) else {}
    return {
        "reactions": _content_hub_interaction_policy(source.get("reactions"), "spam-check"),
        "ctas": _content_hub_interaction_policy(source.get("ctas"), "spam-check"),
        "forms": _content_hub_interaction_policy(source.get("forms"), "queue"),
    }


def _content_hub_content_safety(value: Any) -> Dict[str, Any]:
    if isinstance(value, str):
        aliases = {
            "trusted-authors": "general",
            "autores-confiables": "general",
            "advanced-freeform": "sensitive",
            "avanzado-libre": "sensitive",
            "strict": "restricted",
            "estricto": "restricted",
            "general": "general",
            "sensitive": "sensitive",
            "restricted": "restricted",
        }
        rating = aliases.get(_safe_content_hub_id(value), "general")
        return {"rating": rating, "warnings": []}
    if isinstance(value, dict):
        rating = _safe_content_hub_id(value.get("rating") or value.get("audience") or value.get("htmlFreedom") or "general")
        if rating not in {"general", "sensitive", "restricted"}:
            rating = "general"
        warnings = []
        raw_warnings = value.get("warnings")
        if isinstance(raw_warnings, list):
            warnings = [
                warning
                for warning in (_safe_content_hub_text(entry, 80) for entry in raw_warnings[:10])
                if warning
            ]
        return {"rating": rating, "warnings": warnings}
    return {"rating": "general", "warnings": []}


def _content_hub_article_summary(item: Dict[str, Any], hub: Dict[str, Any], locale: str) -> Optional[Dict[str, Any]]:
    if str(item.get("status") or "").strip() != "published":
        return None
    visibility = str(item.get("visibility") or "").strip()
    if visibility and visibility != "public":
        return None

    published_locales_only = _content_hub_published_locales_only(hub)
    localization = _content_hub_article_localization(item, locale)
    if published_locales_only:
        if not localization:
            return None
        item_locale = locale
        source = localization
        fallback: Dict[str, Any] = {}
    else:
        item_locale = _safe_content_hub_id(str(item.get("primaryLocale") or locale).lower())
        if item_locale and item_locale != locale and not localization:
            return None
        source = {**item, **(localization or {})}
        fallback = item

    article_id = _safe_content_hub_id(item.get("articleId"))
    title = _safe_content_hub_text(source.get("title"), 160)
    path = _safe_content_hub_path(source.get("path"))
    published_at = _safe_content_hub_timestamp(source.get("publishedAt") or fallback.get("publishedAt") or fallback.get("updatedAt"))
    if not article_id or not title or not path or not published_at:
        return None

    category_slug = _content_hub_taxonomy_slug(source.get("category") or source.get("categorySlug"))
    tags = _content_hub_tags(source.get("tags"))
    robots = str(source.get("robots") or fallback.get("robots") or "index,follow").strip()
    if robots not in {"index,follow", "index,nofollow", "noindex,follow", "noindex,nofollow"}:
        robots = "index,follow"

    summary: Dict[str, Any] = {
        "articleId": article_id,
        "locale": locale if localization else item_locale or locale,
        "status": "published",
        "title": title,
        "path": path,
        "publishedAt": published_at,
        "robots": robots,
    }
    description = _safe_content_hub_text(source.get("summary") or source.get("seoDescription"), 320)
    updated_at = _safe_content_hub_timestamp(source.get("updatedAt") or fallback.get("updatedAt"))
    author_label = _safe_content_hub_text(source.get("authorLabel") or fallback.get("authorLabel"), 120)
    canonical_path = _safe_content_hub_path(source.get("canonicalPath") or source.get("canonicalUrl"))
    article_content = _content_hub_article_content(source.get("articleContent"))
    image_src = _safe_content_hub_image_src(
        source.get("imageSrc")
        or source.get("coverImage")
        or source.get("heroImage")
        or source.get("heroImageUrl")
    )
    image_alt = _safe_content_hub_text(
        source.get("imageAlt")
        or source.get("coverImageAlt")
        or source.get("heroImageAlt")
        or title,
        180,
    )
    if description:
        summary["summary"] = description
    if category_slug:
        summary["categorySlug"] = category_slug
    if tags:
        summary["tags"] = tags
    if updated_at:
        summary["updatedAt"] = updated_at
    if author_label:
        summary["authorLabel"] = author_label
    if canonical_path:
        summary["canonicalPath"] = canonical_path
    elif path:
        summary["canonicalPath"] = path
    if article_content:
        summary["articleContent"] = article_content
    if hub.get("hubId") == SHARED_ZOOSITE_HUB and hub.get("ownerDraftDomain") == SHARED_ZOOSITE_OWNER:
        published_site = item.get("publishedPrimarySite")
        if published_site in (SHARED_ZOOSITE_OWNER, SHARED_ZOOSITE_READER):
            summary["primarySite"] = published_site
    if image_src:
        summary["imageSrc"] = image_src
        summary["imageAlt"] = image_alt or title
    summary["commentPolicy"] = _content_hub_comment_policy(item.get("commentPolicy"))
    summary["contentSafety"] = _content_hub_content_safety(item.get("contentSafety"))
    summary["interactions"] = _content_hub_interaction_policies(item.get("interactions") or item.get("interactionPolicies"))
    return summary


def _normalize_content_hub_public_article(article: Dict[str, Any]) -> Dict[str, Any]:
    normalized = copy.deepcopy(article)
    for field, max_length in (("title", 160), ("summary", 320), ("authorLabel", 120)):
        if field in normalized:
            normalized[field] = _safe_content_hub_text(normalized.get(field), max_length)
    image_src = _safe_content_hub_image_src(
        normalized.get("imageSrc")
        or normalized.get("coverImage")
        or normalized.get("heroImage")
        or normalized.get("heroImageUrl")
    )
    if image_src:
        normalized["imageSrc"] = image_src
        normalized["imageAlt"] = _safe_content_hub_text(
            normalized.get("imageAlt")
            or normalized.get("coverImageAlt")
            or normalized.get("heroImageAlt")
            or normalized.get("title"),
            180,
        )
    else:
        normalized.pop("imageSrc", None)
        normalized.pop("imageAlt", None)
    for alias_field in ("coverImage", "heroImage", "heroImageUrl", "coverImageAlt", "heroImageAlt"):
        normalized.pop(alias_field, None)
    localizations = normalized.get("localizations")
    if isinstance(localizations, dict):
        normalized_localizations: Dict[str, Any] = {}
        for locale, localization in localizations.items():
            if not isinstance(localization, dict):
                continue
            localized = copy.deepcopy(localization)
            for field, max_length in (("title", 160), ("summary", 320), ("authorLabel", 120)):
                if field in localized:
                    localized[field] = _safe_content_hub_text(localized.get(field), max_length)
            localized_image_src = _safe_content_hub_image_src(
                localized.get("imageSrc")
                or localized.get("coverImage")
                or localized.get("heroImage")
                or localized.get("heroImageUrl")
            )
            if localized_image_src:
                localized["imageSrc"] = localized_image_src
                localized["imageAlt"] = _safe_content_hub_text(
                    localized.get("imageAlt")
                    or localized.get("coverImageAlt")
                    or localized.get("heroImageAlt")
                    or localized.get("title"),
                    180,
                )
            else:
                localized.pop("imageSrc", None)
                localized.pop("imageAlt", None)
            for alias_field in ("coverImage", "heroImage", "heroImageUrl", "coverImageAlt", "heroImageAlt"):
                localized.pop(alias_field, None)
            normalized_localizations[str(locale)] = localized
        normalized["localizations"] = normalized_localizations
    return normalized


def _content_hub_taxonomy_summary(item: Dict[str, Any], default_kind: str, locale: str) -> Optional[Dict[str, Any]]:
    kind = str(item.get("kind") or default_kind).strip()
    if kind not in {"category", "tag"}:
        return None
    if item.get("visible") is False:
        return None
    item_locale = _safe_content_hub_id(str(item.get("locale") or locale).lower())
    if item_locale and item_locale != locale:
        return None
    taxonomy_id = _safe_content_hub_id(item.get("taxonomyId") or item.get("slug") or item.get("label"))
    slug = _safe_content_hub_id(item.get("slug") or taxonomy_id)
    label = _safe_content_hub_text(item.get("label") or slug, 120)
    if not taxonomy_id or not slug or not label:
        return None
    summary: Dict[str, Any] = {
        "taxonomyId": taxonomy_id,
        "kind": kind,
        "slug": slug,
        "label": label,
        "locale": item_locale or locale,
        "visible": True,
    }
    if kind == "category":
        summary["path"] = _safe_content_hub_path(item.get("path") or f"/blog/{slug}")
    return summary


def _query_content_hub_metadata(hub_id: str, sk_prefix: str, environment: str) -> list[Dict[str, Any]]:
    table_name = _content_hub_table_name(environment)
    if not table_name:
        return []
    items: list[Dict[str, Any]] = []
    exclusive_start_key: Optional[Dict[str, Any]] = None
    pages = 0
    try:
        while pages < CONTENT_HUB_QUERY_MAX_PAGES and len(items) < CONTENT_HUB_QUERY_MAX_ITEMS:
            remaining = CONTENT_HUB_QUERY_MAX_ITEMS - len(items)
            request: Dict[str, Any] = {
                "KeyConditionExpression": "pk = :pk AND begins_with(sk, :sk)",
                "ExpressionAttributeValues": {":pk": f"HUB#{hub_id}", ":sk": sk_prefix},
                "Limit": min(CONTENT_HUB_QUERY_PAGE_SIZE, remaining),
            }
            if exclusive_start_key:
                request["ExclusiveStartKey"] = exclusive_start_key
            response = get_table(table_name).query(**request)
            pages += 1
            page_items = response.get("Items")
            if isinstance(page_items, list):
                items.extend(page_items[:remaining])
            if len(items) >= CONTENT_HUB_QUERY_MAX_ITEMS:
                return items
            exclusive_start_key = response.get("LastEvaluatedKey")
            if not isinstance(exclusive_start_key, dict) or not exclusive_start_key:
                return items
        # ponytail: replace this bounded index with a precomputed paginated index only when a hub needs more than 400 items.
        return items
    except Exception as exc:
        log("WARNING", "Content hub public index query failed", hubId=hub_id, skPrefix=sk_prefix, errorType=type(exc).__name__)
        return []


def _load_content_hub_slug_pointer(
    *,
    environment: str,
    render_domain: str,
    locale: str,
    path: str,
) -> Optional[Dict[str, Any]]:
    table_name = _content_hub_table_name(environment)
    safe_path = _safe_content_hub_path(path)
    if not table_name or not safe_path:
        return None
    item = load_item(
        table_name,
        f"SLUG#{_content_hub_environment_segment(environment)}#{render_domain}#{locale}",
        f"PATH#{safe_path}",
    )
    return item if isinstance(item, dict) else None


def _load_content_hub_article_metadata(
    *,
    environment: str,
    hub_id: str,
    article_id: str,
) -> Optional[Dict[str, Any]]:
    table_name = _content_hub_table_name(environment)
    safe_hub_id = _safe_content_hub_id(hub_id)
    safe_article_id = _safe_content_hub_id(article_id)
    if not table_name or not safe_hub_id or not safe_article_id:
        return None
    item = load_item(table_name, f"HUB#{safe_hub_id}", f"ARTICLE#{safe_article_id}")
    return item if isinstance(item, dict) else None


def _load_content_hub_json_bundle(
    key: str,
    environment: str,
    hub_id: str,
    render_domain: str,
    locale: str,
    article_id: str,
) -> Optional[Dict[str, Any]]:
    bucket_name = _content_hub_packages_bucket_name(environment)
    safe_key = _safe_content_hub_bundle_key(
        key,
        environment=environment,
        hub_id=hub_id,
        render_domain=render_domain,
        locale=locale,
        article_id=article_id,
    )
    if not bucket_name or not safe_key:
        return None
    try:
        payload = load_json_from_s3(bucket_name, safe_key)
    except Exception as exc:
        log("WARNING", "Content hub public bundle read failed", errorType=type(exc).__name__)
        return None
    return payload if isinstance(payload, dict) else None


def _public_content_hub_bundle(bundle: Optional[Dict[str, Any]], article: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    if not isinstance(bundle, dict):
        return None
    if _safe_content_hub_id(bundle.get("articleId")) != _safe_content_hub_id(article.get("articleId")):
        return None
    bundle_path = _safe_content_hub_path(bundle.get("path"))
    article_path = _safe_content_hub_path(article.get("path"))
    if bundle_path and article_path and bundle_path != article_path:
        return None
    if str(bundle.get("status") or "published").strip() != "published":
        return None

    public_bundle = _public_content_hub_payload(bundle)
    if not isinstance(public_bundle, dict):
        return None
    output: Dict[str, Any] = {}
    for key in ("components", "structuredData"):
        if isinstance(public_bundle.get(key), list):
            output[key] = public_bundle[key]
    for key in ("variables", "i18n", "seo", "analytics"):
        if isinstance(public_bundle.get(key), dict):
            output[key] = public_bundle[key]
    return output or None


def _content_hub_bundle_for_path(
    site_config: Optional[Dict[str, Any]],
    path: str,
    lang: str,
    environment: str,
) -> Optional[Dict[str, Any]]:
    if not isinstance(site_config, dict) or not _content_hub_table_name(environment) or not _content_hub_packages_bucket_name(environment):
        return None
    hubs = _runtime_content_hubs(site_config)
    if not hubs:
        return None

    normalized_path = normalize_route_path(path)
    render_domain = normalize_domain(site_config.get("domain"))
    if not render_domain:
        return None
    for hub in hubs:
        if not isinstance(hub, dict):
            continue
        hub_id = _safe_content_hub_id(hub.get("hubId"))
        if not hub_id:
            continue
        shared = _is_shared_zoosite_blog(render_domain, hub)
        bundle_domain = SHARED_ZOOSITE_OWNER if shared else render_domain
        locale = _content_hub_locale(hub, lang)
        public_articles = hub.get("publicArticles") if isinstance(hub.get("publicArticles"), list) else []
        for article in public_articles:
            if not isinstance(article, dict) or _safe_content_hub_path(article.get("path")) != normalized_path:
                continue
            article_id = _safe_content_hub_id(article.get("articleId"))
            if not article_id:
                continue
            item = _load_content_hub_article_metadata(
                environment=environment,
                hub_id=hub_id,
                article_id=article_id,
            )
            item_summary = _content_hub_article_summary(item, hub, locale) if isinstance(item, dict) else None
            if not item_summary or _safe_content_hub_path(item_summary.get("path")) != normalized_path:
                continue
            bundle_key = str(item.get("publishedBundleKey") or "")
            if not _safe_content_hub_bundle_key(
                bundle_key,
                environment=environment,
                hub_id=hub_id,
                render_domain=bundle_domain,
                locale=locale,
                article_id=article_id,
            ):
                slug_pointer = _load_content_hub_slug_pointer(
                    environment=environment,
                    render_domain=bundle_domain,
                    locale=locale,
                    path=normalized_path,
                )
                slug_article_id = _safe_content_hub_id((slug_pointer or {}).get("articleId"))
                bundle_key = str((slug_pointer or {}).get("publishedBundleKey") or "") if slug_article_id == article_id else ""
            bundle = _load_content_hub_json_bundle(
                bundle_key,
                environment,
                hub_id,
                bundle_domain,
                locale,
                article_id,
            )
            if isinstance(bundle, dict) and bundle.get("locale") is not None and bundle["locale"] != locale:
                return None
            published = _public_content_hub_bundle(bundle, article)
            if published and article.get("locale") == locale:
                # Internal proof from the validated storage key and article route, never public variables.
                published["_articleBinding"] = {"articleId": article_id, "path": normalized_path, "locale": locale}
            if not shared or not published:
                return published
            variables = published.get("variables", {})
            content = _shared_zoosite_content(variables.get("articleContent"))
            seo = published.get("seo", {})
            return {"_articleBinding": published.get("_articleBinding"), "variables": {"articleContent": content}, "seo": {
                "title": seo.get("title"),
                "description": seo.get("description"),
                "canonical": article.get("canonicalPath") or normalized_path,
                "robots": seo.get("robots"),
            }} if content else None
    return None


def _dedupe_content_hub_items(items: list[Dict[str, Any]], key_fields: tuple[str, ...]) -> list[Dict[str, Any]]:
    output: list[Dict[str, Any]] = []
    seen: set[str] = set()
    for item in items:
        key = "|".join(str(item.get(field) or "") for field in key_fields)
        if not key.strip("|") or key in seen:
            continue
        seen.add(key)
        output.append(item)
    return output


def _supplement_dynamic_public_article(
    article: Dict[str, Any],
    existing_articles_by_id: Dict[str, Dict[str, Any]],
) -> Dict[str, Any]:
    article_id = _safe_content_hub_id(article.get("articleId"))
    existing = existing_articles_by_id.get(article_id)
    if not existing:
        return article

    output = dict(article)
    if not output.get("imageSrc") and existing.get("imageSrc"):
        output["imageSrc"] = existing["imageSrc"]
        image_alt = _safe_content_hub_text(existing.get("imageAlt") or output.get("title"), 180)
        output["imageAlt"] = image_alt or output.get("title") or ""
    elif output.get("imageSrc") and not output.get("imageAlt") and existing.get("imageAlt"):
        output["imageAlt"] = existing["imageAlt"]
    return output


def _content_hub_taxonomy_from_articles(articles: list[Dict[str, Any]], locale: str) -> list[Dict[str, Any]]:
    taxonomy: list[Dict[str, Any]] = []
    for article in articles:
        category = _safe_content_hub_id(article.get("categorySlug"))
        if category:
            taxonomy.append({
                "taxonomyId": category,
                "kind": "category",
                "slug": category,
                "label": category.replace("-", " ").title(),
                "locale": locale,
                "visible": True,
                "path": f"/blog/{category}",
            })
        for tag in article.get("tags") or []:
            safe_tag = _safe_content_hub_id(tag)
            if safe_tag:
                taxonomy.append({
                    "taxonomyId": safe_tag,
                    "kind": "tag",
                    "slug": safe_tag,
                    "label": safe_tag.replace("-", " ").title(),
                    "locale": locale,
                    "visible": True,
                })
    return taxonomy


def _runtime_content_hub_metadata(
    hub_id: str,
    sort_key_prefix: str,
    environment: str,
    metadata_cache: Optional[Dict[tuple[str, str, str], list[Dict[str, Any]]]],
) -> list[Dict[str, Any]]:
    if metadata_cache is None:
        return _query_content_hub_metadata(hub_id, sort_key_prefix, environment)
    cache_key = (environment, hub_id, sort_key_prefix)
    if cache_key not in metadata_cache:
        metadata_cache[cache_key] = _query_content_hub_metadata(hub_id, sort_key_prefix, environment)
    return metadata_cache[cache_key]


def _merge_content_hub_runtime_indexes(
    site_config: Optional[Dict[str, Any]],
    lang: str,
    environment: str,
    metadata_cache: Optional[Dict[tuple[str, str, str], list[Dict[str, Any]]]] = None,
) -> Optional[Dict[str, Any]]:
    if not isinstance(site_config, dict):
        return site_config
    hubs = _runtime_content_hubs(site_config)
    if not hubs:
        return site_config
    has_metadata_binding = bool(_content_hub_table_name(environment))
    if not has_metadata_binding and not any("localePolicy" in hub or hub.get("hubId") == SHARED_ZOOSITE_HUB for hub in hubs):
        return site_config

    enriched = copy.deepcopy(site_config)
    domain = normalize_domain(site_config.get("domain"))
    enriched["runtime"]["contentHubs"] = [
        copy.deepcopy(hub) for hub in hubs
        if hub.get("hubId") != SHARED_ZOOSITE_HUB
        or domain == SHARED_ZOOSITE_OWNER
        or _is_shared_zoosite_blog(domain, hub)
    ]
    enriched_hubs = enriched["runtime"]["contentHubs"]
    for hub in enriched_hubs:
        if not isinstance(hub, dict):
            continue
        shared = _is_shared_zoosite_blog(domain, hub)
        zoosite_primary = domain == hub.get("ownerDraftDomain") == SHARED_ZOOSITE_OWNER and (
            hub.get("hubId") == SHARED_ZOOSITE_HUB and hub.get("source") == "primary"
        )
        published_locales_only = _content_hub_published_locales_only(hub)
        if shared:
            owner_hub = _shared_zoosite_owner_hub(environment)
            owner_articles = (owner_hub or {}).get("publicArticles")
            hub["publicArticles"] = [
                item for item in (owner_articles if isinstance(owner_articles, list) else [])
                if isinstance(item, dict) and item.get("status") == "published"
                and item.get("visibility", "public") == "public"
                and re.fullmatch(r"/blog/[a-z0-9-]+/[a-z0-9-]+", str(item.get("path", "")))
            ]
            hub["publicTaxonomy"] = []
            if not owner_hub or not has_metadata_binding:
                hub["publicArticles"] = [] if published_locales_only else [
                    _shared_zoosite_article(_zoosite_article_delivery(item, domain)) for item in hub["publicArticles"]
                ]
                continue
        if published_locales_only:
            # The dynamic index is authoritative, including when its binding
            # is absent. Static data cannot restore an unpublished language.
            hub["publicArticles"] = []
            # Authored series are readable even before their first article,
            # but only in the explicitly declared locale of this opt-in hub.
            if isinstance(hub.get("publicTaxonomy"), list):
                hub["publicTaxonomy"] = [item for item in hub["publicTaxonomy"]
                    if isinstance(item, dict) and item.get("locale") == _content_hub_locale(hub, lang)]
        if not has_metadata_binding:
            if zoosite_primary and isinstance(hub.get("publicArticles"), list):
                hub["publicArticles"] = [
                    _zoosite_article_delivery(item, domain) for item in hub["publicArticles"] if isinstance(item, dict)
                ]
            continue
        hub_id = _safe_content_hub_id(hub.get("hubId"))
        if not hub_id:
            continue
        locale = _content_hub_locale(hub, lang)
        existing_articles = hub.get("publicArticles") if isinstance(hub.get("publicArticles"), list) else []
        normalized_existing_articles = [
            _normalize_content_hub_public_article(item)
            for item in existing_articles
            if isinstance(item, dict)
        ]
        existing_articles_by_id = {
            article_id: item
            for item in normalized_existing_articles
            for article_id in [_safe_content_hub_id(item.get("articleId"))]
            if article_id
        }
        dynamic_articles = [
            _supplement_dynamic_public_article(article, existing_articles_by_id)
            for item in _runtime_content_hub_metadata(hub_id, "ARTICLE#", environment, metadata_cache)
            for article in [_content_hub_article_summary(item, hub, locale)]
            if article
        ]
        merged_articles = _dedupe_content_hub_items(
            sorted(dynamic_articles, key=lambda item: str(item.get("publishedAt") or ""), reverse=True)
            + normalized_existing_articles,
            ("articleId",),
        )
        if shared or zoosite_primary:
            merged_articles = [_zoosite_article_delivery(item, domain) for item in merged_articles]
        if shared:
            merged_articles = [
                _shared_zoosite_article(item) for item in merged_articles
                if re.fullmatch(r"/blog/[a-z0-9-]+/[a-z0-9-]+", str(item.get("path", "")))
            ]
        if merged_articles or published_locales_only or shared:
            hub["publicArticles"] = merged_articles

        dynamic_taxonomy = [
            taxonomy
            for item in _runtime_content_hub_metadata(hub_id, "TAXONOMY#", environment, metadata_cache)
            for taxonomy in [_content_hub_taxonomy_summary(item, "", locale)]
            if taxonomy
        ]
        existing_taxonomy = hub.get("publicTaxonomy") if isinstance(hub.get("publicTaxonomy"), list) else []
        merged_taxonomy = _dedupe_content_hub_items(
            dynamic_taxonomy
            + _content_hub_taxonomy_from_articles(merged_articles, locale)
            + [item for item in existing_taxonomy if isinstance(item, dict)],
            ("kind", "slug"),
        )
        if merged_taxonomy:
            hub["publicTaxonomy"] = merged_taxonomy
    return enriched


def _content_hub_public_variables(site_config: Optional[Dict[str, Any]], path: str) -> Optional[Dict[str, Any]]:
    valid_hubs = _runtime_content_hubs(site_config)
    if not valid_hubs:
        return None
    articles = [
        item
        for hub in valid_hubs
        for item in (hub.get("publicArticles", []) if isinstance(hub.get("publicArticles"), list) else [])
        if isinstance(item, dict)
    ]
    taxonomy = [
        item
        for hub in valid_hubs
        for item in (hub.get("publicTaxonomy", []) if isinstance(hub.get("publicTaxonomy"), list) else [])
        if isinstance(item, dict)
    ]
    categories = [item for item in taxonomy if item.get("kind") == "category"]
    tags = [item for item in taxonomy if item.get("kind") == "tag"]
    normalized_path = normalize_route_path(path)
    current_article = None
    current_hub = valid_hubs[0]
    for hub_entry in valid_hubs:
        hub_articles = hub_entry.get("publicArticles", []) if isinstance(hub_entry.get("publicArticles"), list) else []
        current_article = next((
            item for item in hub_articles
            if isinstance(item, dict) and _safe_content_hub_path(item.get("path")) == normalized_path
        ), None)
        if current_article:
            current_hub = hub_entry
            break
    return {
        "hubId": current_hub.get("hubId"),
        "routeBasePath": current_hub.get("routeBasePath") or "/blog",
        "publicArticles": {"items": articles},
        "publicTaxonomy": {"items": taxonomy},
        "categories": {"items": categories},
        "tags": {"items": tags},
        "articleCount": len(articles),
        "currentArticle": current_article or {},
    }


def _content_hub_public_article_exists(site_config: Optional[Dict[str, Any]], path: str) -> bool:
    content_hub = _content_hub_public_variables(site_config, path)
    article = content_hub.get("currentArticle") if isinstance(content_hub, dict) else None
    return isinstance(article, dict) and bool(article.get("articleId"))


def _content_hub_collection_items(collection: Any) -> list[Dict[str, Any]]:
    if isinstance(collection, list):
        return [item for item in collection if isinstance(item, dict)]
    if isinstance(collection, dict) and isinstance(collection.get("items"), list):
        return [item for item in collection["items"] if isinstance(item, dict)]
    return []


def _content_hub_base_path(hub: Dict[str, Any]) -> str:
    configured = normalize_route_path(hub.get("routeBasePath") or "")
    if configured != "/":
        return configured

    pattern = normalize_route_path(hub.get("articlePathPattern") or "")
    static_segments: list[str] = []
    for segment in [segment for segment in pattern.split("/") if segment]:
        if segment.startswith(":"):
            break
        static_segments.append(segment)
    return f"/{'/'.join(static_segments)}" if static_segments else ""


def _content_hub_taxonomy_route(site_config: Optional[Dict[str, Any]], path: str) -> Optional[Dict[str, Any]]:
    hubs = _runtime_content_hubs(site_config)
    if not hubs:
        return None

    normalized_path = normalize_route_path(path)
    for hub in hubs:
        if not isinstance(hub, dict):
            continue
        base_path = _content_hub_base_path(hub)
        if not base_path or normalized_path == base_path or not normalized_path.startswith(f"{base_path}/"):
            continue
        segments = [segment for segment in normalized_path[len(base_path) + 1:].split("/") if segment]
        if len(segments) == 1:
            return {"hub": hub, "kind": "category", "slug": _safe_content_hub_id(segments[0]), "path": normalized_path}
        if len(segments) == 2 and segments[0] == "tag":
            return {"hub": hub, "kind": "tag", "slug": _safe_content_hub_id(segments[1]), "path": normalized_path}
    return None


def _content_hub_public_taxonomy_exists(site_config: Optional[Dict[str, Any]], path: str) -> bool:
    route = _content_hub_taxonomy_route(site_config, path)
    if not route:
        return False

    hub = route["hub"]
    kind = route["kind"]
    slug = route["slug"]
    normalized_path = route["path"]
    for item in _content_hub_collection_items(hub.get("publicTaxonomy")):
        if item.get("visible") is False:
            continue
        item_kind = str(item.get("kind") or "").strip()
        if item_kind != kind:
            continue
        if _safe_content_hub_id(item.get("slug")) == slug or normalize_route_path(item.get("path") or "") == normalized_path:
            return True

    for item in _content_hub_collection_items(hub.get("publicArticles")):
        if str(item.get("status") or "").strip() != "published":
            continue
        visibility = str(item.get("visibility") or "").strip()
        if visibility and visibility != "public":
            continue
        if kind == "category" and _safe_content_hub_id(item.get("categorySlug")) == slug:
            return True
        if kind == "tag" and any(_safe_content_hub_id(tag) == slug for tag in item.get("tags") or []):
            return True
    return False


def _route_pattern_matches(pattern: Any, path: str) -> bool:
    route_path = normalize_route_path(pattern or "")
    normalized_path = normalize_route_path(path)
    if not route_path or ":" not in route_path:
        return route_path == normalized_path
    route_segments = [segment for segment in route_path.split("/") if segment]
    path_segments = [segment for segment in normalized_path.split("/") if segment]
    return len(route_segments) == len(path_segments) and all(
        route_segment.startswith(":") or route_segment == path_segment
        for route_segment, path_segment in zip(route_segments, path_segments)
    )


def _is_content_hub_article_path(site_config: Optional[Dict[str, Any]], path: str) -> bool:
    hubs = _runtime_content_hubs(site_config)
    if not hubs:
        return False
    for hub in hubs:
        if not isinstance(hub, dict):
            continue
        base_path = _content_hub_base_path(hub)
        if base_path and normalize_route_path(path).startswith(f"{base_path}/tag/"):
            continue
        pattern = hub.get("articlePathPattern")
        if pattern and _route_pattern_matches(pattern, path):
            return True
    return False


def _merge_content_hub_variables(
    variables_payload: Optional[Dict[str, Any]],
    site_config: Optional[Dict[str, Any]],
    path: str,
) -> Optional[Dict[str, Any]]:
    content_hub = _content_hub_public_variables(site_config, path)
    if not content_hub:
        return variables_payload
    payload = copy.deepcopy(variables_payload) if isinstance(variables_payload, dict) else {"version": 1, "variables": {}}
    variables = payload.get("variables")
    if not isinstance(variables, dict):
        variables = {}
    variables["contentHub"] = _deep_merge(variables.get("contentHub"), content_hub)
    payload["variables"] = variables
    return payload


class _ArticleHtmlContentProbe(HTMLParser):
    """Inspect content without changing the published HTML."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.has_content = False
        self.hidden_depth = 0
        self.media_depth = 0

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style", "template", "head", "noscript"}:
            self.hidden_depth += 1
        if not self.hidden_depth and tag in {"video", "audio"}:
            self.media_depth += 1
        if not self.hidden_depth and (
            tag == "hr" or (tag in {"img", "video", "audio"} or tag == "source" and self.media_depth)
            and any(name in {"src", "srcset", "poster"} and value and value.strip() for name, value in attrs)
        ):
            self.has_content = True

    def handle_endtag(self, tag):
        if tag in {"script", "style", "template", "head", "noscript"}:
            self.hidden_depth = max(0, self.hidden_depth - 1)
        if tag in {"video", "audio"}:
            self.media_depth = max(0, self.media_depth - 1)

    def handle_data(self, data):
        if not self.hidden_depth and data.strip():
            self.has_content = True


def _has_renderable_content_hub_article_body(value: Any) -> bool:
    if isinstance(value, str):
        return bool(value.strip())
    if not isinstance(value, dict):
        return False
    # Match richTextHtmlOr precedence; an empty higher-priority format stays empty.
    if isinstance(value.get("html"), str):
        probe = _ArticleHtmlContentProbe()
        probe.feed(value["html"])
        probe.close()
        return probe.has_content
    if isinstance(value.get("text"), str):
        return bool(value["text"].strip())
    ops = value.get("ops")
    # The current HTML reader ignores embed-only inserts and raw operation lists.
    return isinstance(ops, list) and any(
        isinstance(op, dict) and isinstance(op.get("insert"), str) and op["insert"].strip()
        for op in ops
    )


def _merge_content_hub_bundle_variables(
    variables_payload: Optional[Dict[str, Any]],
    article_bundle: Optional[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    bundle_variables = article_bundle.get("variables") if isinstance(article_bundle, dict) else None
    if not isinstance(bundle_variables, dict):
        return variables_payload
    payload = copy.deepcopy(variables_payload) if isinstance(variables_payload, dict) else {"version": 1, "variables": {}}
    variables = payload.get("variables") if isinstance(payload.get("variables"), dict) else {}
    original_article = _content_hub_current_article(payload)
    payload["variables"] = _deep_merge(variables, copy.deepcopy(bundle_variables))
    binding = article_bundle.get("_articleBinding")
    current_article = _content_hub_current_article(payload)
    content = bundle_variables.get("articleContent")
    if (
        isinstance(binding, dict)
        and original_article
        and current_article
        and all(
            binding.get(key) and original_article.get(key) == current_article.get(key) == binding[key]
            for key in ("articleId", "path", "locale")
        )
        and _has_renderable_content_hub_article_body(content)
    ):
        # Replace the fallback atomically; merging Delta with old HTML changes which body is rendered.
        current_article["articleContent"] = copy.deepcopy(content)
    return payload


def _content_hub_current_article(variables_payload: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    variables = variables_payload.get("variables") if isinstance(variables_payload, dict) else None
    content_hub = variables.get("contentHub") if isinstance(variables, dict) else None
    article = content_hub.get("currentArticle") if isinstance(content_hub, dict) else None
    return article if isinstance(article, dict) and article.get("articleId") else None


def _site_seo_config(site_config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    site = site_config.get("site") if isinstance(site_config, dict) else None
    seo = site.get("seo") if isinstance(site, dict) else None
    return seo if isinstance(seo, dict) else {}


def _article_canonical_url(site_config: Optional[Dict[str, Any]], article: Dict[str, Any]) -> Optional[str]:
    domain = normalize_domain((site_config or {}).get("domain"))
    primary = article.get("primarySite")
    article_path = _safe_content_hub_path(article.get("path"))
    if (primary in (SHARED_ZOOSITE_OWNER, SHARED_ZOOSITE_READER) and article_path
            and (domain == SHARED_ZOOSITE_OWNER or _has_shared_zoosite_blog(site_config, article_path))):
        return f"https://{primary}{article_path}"
    path = _safe_content_hub_path(article.get("canonicalPath")) or _safe_content_hub_path(article.get("path"))
    if not path:
        return None
    if _has_shared_zoosite_blog(site_config, path):
        return f"https://{SHARED_ZOOSITE_OWNER}{path}"
    seo = _site_seo_config(site_config)
    origin = str(seo.get("canonicalOrigin") or "").strip().rstrip("/")
    if not origin.startswith("https://"):
        domain = str((site_config or {}).get("domain") or "").strip()
        origin = f"https://{domain}" if domain else ""
    return f"{origin}{path}" if origin else path


def _merge_content_hub_page_config_seo(
    page_config: Optional[Dict[str, Any]],
    site_config: Optional[Dict[str, Any]],
    variables_payload: Optional[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    article = _content_hub_current_article(variables_payload)
    if not isinstance(page_config, dict) or not article:
        return page_config

    title = str(article.get("title") or "").strip()
    summary = str(article.get("summary") or "").strip()
    robots = str(article.get("robots") or "").strip()
    canonical = _article_canonical_url(site_config, article)
    if not any((title, summary, robots, canonical)):
        return page_config

    enriched = copy.deepcopy(page_config)
    seo = enriched.get("seo") if isinstance(enriched.get("seo"), dict) else {}
    site_seo = _site_seo_config(site_config)
    site_name = str(site_seo.get("siteName") or (site_config or {}).get("domain") or "").strip()
    if title:
        seo["title"] = f"{title} | {site_name}" if site_name and site_name not in title else title
    if summary:
        seo["description"] = summary
    if canonical:
        seo["canonical"] = canonical
    if robots:
        seo["robots"] = {"default": robots}
    enriched["seo"] = seo
    return enriched


def _absolute_content_hub_canonical(site_config: Optional[Dict[str, Any]], canonical: Any) -> Optional[str]:
    path = _safe_content_hub_path(canonical)
    if not path:
        return None
    if _has_shared_zoosite_blog(site_config, path):
        return f"https://{SHARED_ZOOSITE_OWNER}{path}"
    seo = _site_seo_config(site_config)
    origin = str(seo.get("canonicalOrigin") or "").strip().rstrip("/")
    if not origin.startswith("https://"):
        domain = str((site_config or {}).get("domain") or "").strip()
        origin = f"https://{domain}" if domain else ""
    return f"{origin}{path}" if origin else path


def _merge_content_hub_bundle_page_config_seo(
    page_config: Optional[Dict[str, Any]],
    site_config: Optional[Dict[str, Any]],
    article_bundle: Optional[Dict[str, Any]],
    article: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    bundle_seo = article_bundle.get("seo") if isinstance(article_bundle, dict) else None
    if not isinstance(page_config, dict) or not isinstance(bundle_seo, dict):
        return page_config

    enriched = copy.deepcopy(page_config)
    seo = enriched.get("seo") if isinstance(enriched.get("seo"), dict) else {}
    site_seo = _site_seo_config(site_config)
    site_name = str(site_seo.get("siteName") or (site_config or {}).get("domain") or "").strip()
    title = _safe_content_hub_text(bundle_seo.get("title"), 160)
    description = _safe_content_hub_text(bundle_seo.get("description"), 320)
    canonical = _absolute_content_hub_canonical(site_config, bundle_seo.get("canonical"))
    robots = _safe_content_hub_text(bundle_seo.get("robots"), 160)
    if article and article.get("primarySite") in (SHARED_ZOOSITE_OWNER, SHARED_ZOOSITE_READER):
        canonical = _article_canonical_url(site_config, article)
        directives = {directive.strip().lower() for value in (robots, article.get("robots")) if isinstance(value, str)
                      for directive in value.split(",")}
        index = "noindex" if directives & {"noindex", "none"} else "index"
        follow = "nofollow" if directives & {"nofollow", "none"} else "follow"
        robots = f"{index},{follow}"

    if title:
        seo["title"] = f"{title} | {site_name}" if site_name and site_name not in title else title
    if description:
        seo["description"] = description
    if canonical:
        seo["canonical"] = canonical
    if robots:
        seo["robots"] = {"default": robots}
    enriched["seo"] = seo
    return enriched


def _public_route(route: Any) -> Optional[Dict[str, Any]]:
    projected = _project_public_object(route, ("path", "pageId", "language", "label", "labelKey", "auth"))
    if not projected:
        return None
    if isinstance(route, dict) and "auth" in route:
        auth = _project_public_object(route.get("auth"), ("required", "allowedGroups", "redirectTo"))
        if auth:
            projected["auth"] = auth
        else:
            projected.pop("auth", None)
    return projected


def _public_lifecycle(lifecycle: Any) -> Dict[str, Any]:
    return _project_public_object(
        lifecycle,
        (
            "status", "fallbackMode", "fallbackPageId", "fallbackDomain", "fallbackUrl",
            "message", "reason", "supportEmail", "supportPhone", "updatedAt",
        ),
    )


def _project_runtime_auth(value: Any) -> Dict[str, Any]:
    auth = _project_public_object(
        value,
        (
            "enabled", "authProfileId", "provider", "issuer", "userPoolId", "clientId",
            "hostedUiDomain", "scopes", "redirectPath", "logoutPath", "loginPath",
            "loginPageId", "logoutPageId", "callbackPageId", "accountPageId", "postLoginPath",
            "postLogoutPath", "groupsClaim", "allowedGroups", "session", "admin",
        ),
        base_path=("runtime_auth",),
    )
    if not isinstance(value, dict):
        return auth
    if "session" in value:
        session = _project_public_object(
            value.get("session"),
            (
                "mode", "signinPath", "mePath", "logoutPath", "challengeRespondPath",
                "mfaSetupPath", "mfaVerifyPath", "mfaEnrollStartPath", "mfaEnrollVerifyPath",
                "mfaDisablePath", "csrfCookieName", "challengeCsrfCookieName",
                "mfaEnrollCsrfCookieName", "csrfHeaderName", "routeAccessCacheMs",
            ),
            base_path=("runtime_auth", "session"),
        )
        if session:
            auth["session"] = session
        else:
            auth.pop("session", None)
    if "admin" in value:
        admin = _project_public_object(
            value.get("admin"),
            (
                "usersPath", "approveUserPathTemplate", "groupsPathTemplate",
                "suspendUserPathTemplate", "reactivateUserPathTemplate", "resetUserMfaPathTemplate",
            ),
            base_path=("runtime_auth", "admin"),
        )
        if admin:
            auth["admin"] = admin
        else:
            auth.pop("admin", None)
    return auth


def _project_runtime_data_source(value: Any) -> Dict[str, Any]:
    projected = _project_public_object(
        value,
        (
            "id", "kind", "proxySourceId", "authAdminSource", "contentHub", "comboCatalog",
            "target", "statusTarget", "mergeMode", "clearTargetOnLoad", "enabled", "ssr",
            "pageIds", "requiredInputKeys", "skipWhenQueryParams", "input", "mapper", "refresh",
        ),
        base_path=("runtime_data_source",),
    )
    if not isinstance(value, dict):
        return projected
    nested_allowlists = {
        "contentHub": (
            "read", "hubId", "articleId", "language", "revisionId", "taxonomyId",
            "taxonomyKind", "assetId", "commentId", "scheduleId",
        ),
        "comboCatalog": ("read",),
        "mapper": ("itemsPath", "singleItem", "prependItems", "fields", "metaFields"),
        "refresh": ("mode", "intervalMs"),
    }
    for key, allowed_keys in nested_allowlists.items():
        if key not in value or value.get(key) is None:
            continue
        nested = _project_public_object(
            value.get(key),
            allowed_keys,
            base_path=("runtime_data_source", _normalized_public_key_name(key)),
        )
        if nested:
            projected[key] = nested
        else:
            projected.pop(key, None)
    return projected


def _project_runtime_api_action(value: Any) -> Dict[str, Any]:
    projected = _project_public_object(
        value,
        (
            "id", "kind", "proxyActionId", "authAdminAction", "contentHub", "comboCatalog",
            "method", "statusTarget", "enabled", "inputFields", "requiresUserGesture",
        ),
    )
    if not isinstance(value, dict):
        return projected
    nested_allowlists = {
        "contentHub": (
            "action", "hubId", "articleId", "language", "revisionId", "taxonomyId",
            "taxonomyKind", "assetId", "commentId", "scheduleId",
        ),
        "comboCatalog": ("action",),
    }
    for key, allowed_keys in nested_allowlists.items():
        if key not in value:
            continue
        nested = _project_public_object(value.get(key), allowed_keys)
        if nested:
            projected[key] = nested
        else:
            projected.pop(key, None)
    return projected


def _project_public_runtime(runtime: Any) -> Dict[str, Any]:
    if not isinstance(runtime, dict):
        return {}
    public_runtime: Dict[str, Any] = {}
    simple_objects = {
        "localStorage": (
            "theme", "language", "userPreferences", "id", "sessionId", "allowAnalytics",
            "analyticsConsentSnooze", "adAttribution", "pageViewCount",
        ),
        "features": ("debugMode",),
        "analytics": (
            "enabled", "consentUI", "consentSnoozeSeconds", "events", "categories",
            "quickStats", "googleTag", "track",
        ),
        "authRemote": ("enabled", "authProfileId", "endpoint", "requiredOrigin"),
        "comboCatalog": ("enabled", "endpoint", "authProfileId", "draftDomain"),
    }
    for key, allowed_keys in simple_objects.items():
        if key in runtime:
            value = _project_public_object(runtime.get(key), allowed_keys)
            if value:
                public_runtime[key] = value

    # Keep this opt-in mutually exclusive with the generic Google tag.
    consent = runtime.get("consentMeasurement")
    analytics = runtime.get("analytics")
    if (
        isinstance(analytics, dict) and analytics.get("enabled") is False and "googleTag" not in analytics
        and isinstance(consent, dict) and set(consent) == {"measurementId", "privacyPath"}
        and isinstance(consent["measurementId"], str) and re.fullmatch(r"G-[A-Z0-9]{4,20}", consent["measurementId"])
        and isinstance(consent["privacyPath"], str) and re.fullmatch(r"/[a-z0-9-]+", consent["privacyPath"])
    ):
        public_runtime["consentMeasurement"] = {
            "measurementId": consent["measurementId"],
            "privacyPath": consent["privacyPath"],
        }

    if "navigation" in runtime:
        navigation = _project_public_object(runtime.get("navigation"), ("scrollRestoration",))
        raw_scroll = runtime.get("navigation", {}).get("scrollRestoration") if isinstance(runtime.get("navigation"), dict) else None
        if raw_scroll is not None:
            scroll = _project_public_object(raw_scroll, ("mode", "top", "left", "behavior"))
            if scroll:
                navigation["scrollRestoration"] = scroll
            else:
                navigation.pop("scrollRestoration", None)
        if navigation:
            public_runtime["navigation"] = navigation

    if "auth" in runtime:
        auth = _project_runtime_auth(runtime.get("auth"))
        if auth:
            public_runtime["auth"] = auth

    hubs = [
        _project_public_object(
            hub,
            (
                "hubId", "ownerDraftDomain", "source", "routeBasePath", "listPath",
                "articlePathPattern", "defaultLocale", "locales", "localePolicy", "canonicalMode", "runtimeSourceId",
                "publicApiBasePath", "analyticsContext", "publicArticles", "publicTaxonomy",
            ),
            base_path=("runtime_content_hub",),
        )
        for hub in runtime.get("contentHubs", [])[:CONTENT_HUB_MAX_HUBS_PER_REQUEST]
        if isinstance(hub, dict)
    ] if isinstance(runtime.get("contentHubs"), list) else []
    if hubs:
        public_runtime["contentHubs"] = hubs

    data_sources = [
        projected
        for item in (runtime.get("dataSources") if isinstance(runtime.get("dataSources"), list) else [])
        for projected in [_project_runtime_data_source(item)]
        if projected
    ]
    if data_sources:
        public_runtime["dataSources"] = data_sources

    api_actions = [
        projected
        for item in (runtime.get("apiActions") if isinstance(runtime.get("apiActions"), list) else [])
        for projected in [_project_runtime_api_action(item)]
        if projected
    ]
    if api_actions:
        public_runtime["apiActions"] = api_actions
    return public_runtime


def _public_font_faces(value: Any) -> Optional[list[Dict[str, str]]]:
    # Match the shared draft-font contract; never fetch a font from this service.
    # Reject the complete optional list rather than publishing a partial variant set.
    if not isinstance(value, list) or len(value) > 8:
        return None
    ranges: list[tuple[str, str, int, int]] = []
    for face in value:
        if not isinstance(face, dict) or not set(face).issubset(PUBLIC_FONT_KEYS):
            return None
        family, source = face.get("family"), face.get("src")
        weight, style = face.get("weight", "400"), face.get("style", "normal")
        if not isinstance(family, str) or len(family) > 80 or not PUBLIC_FONT_FAMILY_RE.fullmatch(family):
            return None
        if not isinstance(source, str) or len(source) > 2048 or not PUBLIC_FONT_SOURCE_RE.fullmatch(source):
            return None
        if style not in ("normal", "italic"):
            return None
        if not isinstance(weight, str) or not PUBLIC_FONT_WEIGHT_RE.fullmatch(weight):
            return None
        bounds = [int(part) for part in weight.split(" ")]
        lower, upper = bounds[0], bounds[-1]
        if lower > upper:
            return None
        identity = family.lower()
        if any(identity == previous_family and style == previous_style
               and lower <= previous_upper and upper >= previous_lower
               for previous_family, previous_style, previous_lower, previous_upper in ranges):
            return None
        ranges.append((identity, style, lower, upper))
    # Retain the existing public-value filter without introducing trusted exceptions.
    # Do not inject defaults: published descriptors must retain their exact shape.
    public_faces = _public_content_hub_payload(value)
    return public_faces if public_faces == value else None


def _public_site_config(site_config: Dict[str, Any]) -> Dict[str, Any]:
    public_config: Dict[str, Any] = {}
    for key in ("version", "domain", "aliases", "defaultPageId", "notFoundPageId", "defaults"):
        if key not in site_config:
            continue
        sanitized = _public_content_hub_payload(site_config[key])
        if sanitized is not _PUBLIC_VALUE_BLOCKED:
            public_config[key] = sanitized

    if isinstance(site_config.get("environments"), dict):
        environments = {
            name: projected
            for name, value in site_config["environments"].items()
            if not _is_sensitive_public_key(name)
            for projected in [_project_public_object(value, ("aliases",))]
            if projected
        }
        if environments:
            public_config["environments"] = environments

    if isinstance(site_config.get("routes"), list):
        routes = [projected for route in site_config["routes"] for projected in [_public_route(route)] if projected]
        public_config["routes"] = routes

    if "sitemap" in site_config:
        sitemap = _project_public_object(site_config.get("sitemap"), ("urls", "excludePaths"))
        if sitemap:
            public_config["sitemap"] = sitemap

    if "lifecycle" in site_config:
        lifecycle = _public_lifecycle(site_config.get("lifecycle"))
        if lifecycle:
            public_config["lifecycle"] = lifecycle

    if "runtime" in site_config:
        runtime = _project_public_runtime(site_config.get("runtime"))
        if runtime:
            public_config["runtime"] = runtime

    if "site" in site_config:
        raw_site = site_config.get("site")
        site = _project_public_object(
            raw_site,
            ("appIdentity", "theme", "i18n", "icons", "seo", "searchConsole", "hostOverrides"),
        )
        if isinstance(raw_site, dict) and "fonts" in raw_site:
            fonts = _public_font_faces(raw_site["fonts"])
            if fonts is not None:
                site["fonts"] = fonts
        if site:
            public_config["site"] = site

    if isinstance(site_config.get("contentHubs"), list):
        public_hubs = _public_content_hubs(site_config)
        if public_hubs:
            public_config["contentHubs"] = public_hubs
    return public_config


def _published_metadata_scope(
    metadata: Any,
    site_config: Any,
    published_pointer: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    scoped = dict(metadata) if isinstance(metadata, dict) else {}
    # Authoring advances these package-derived registry fields before an
    # environment's published pointer moves, so a mismatched draft is not truth.
    draft_pointer = metadata.get("draft") if isinstance(metadata, dict) else None
    if isinstance(draft_pointer, dict):
        draft_version = str(draft_pointer.get("versionId") or "").strip()
        published_version = str((published_pointer or {}).get("versionId") or "").strip()
        draft_prefix = str(draft_pointer.get("prefix") or "").strip()
        published_prefix = str((published_pointer or {}).get("prefix") or "").strip()
        pointers_match = (
            bool(draft_version)
            and draft_version == published_version
            and (
                not draft_prefix
                or not published_prefix
                or draft_prefix == published_prefix
            )
        )
        if not pointers_match:
            for field in ("defaultPageId", "routes", "contentHubs"):
                scoped.pop(field, None)
            return scoped

    published_routes = site_config.get("routes") if isinstance(site_config, dict) else None
    published_paths = {
        normalize_route_path(route.get("path", "/"))
        for route in published_routes
        if isinstance(route, dict)
    } if isinstance(published_routes, list) else set()
    metadata_routes = metadata.get("routes") if isinstance(metadata, dict) else None
    scoped["routes"] = [
        route
        for route in metadata_routes
        if isinstance(route, dict)
        and normalize_route_path(route.get("path", "/")) in published_paths
    ] if isinstance(metadata_routes, list) else []
    return scoped


def _validate_route_languages(source: Any, supported_languages: set[str]) -> None:
    if not isinstance(source, dict) or not isinstance(source.get("routes"), list):
        return

    seen_page_languages: set[tuple[str, str]] = set()
    for route in source["routes"]:
        if not isinstance(route, dict) or "language" not in route:
            continue
        raw_language = route.get("language")
        normalized_language = _normalize_locale(raw_language)
        if (
            not isinstance(raw_language, str)
            or raw_language != normalized_language
            or normalized_language not in supported_languages
        ):
            raise ValueError("invalid_route_language")

        page_id = route.get("pageId")
        if not isinstance(page_id, str) or not page_id or page_id != page_id.strip():
            raise ValueError("invalid_route_language")
        page_language = (page_id, normalized_language)
        if page_language in seen_page_languages:
            raise ValueError("duplicate_page_route_language")
        seen_page_languages.add(page_language)


def _exact_route(source: Any, path: str) -> Optional[Dict[str, Any]]:
    normalized_path = normalize_route_path(path)
    routes = source.get("routes", []) if isinstance(source, dict) else []
    for route in routes:
        if not isinstance(route, dict):
            continue
        route_path = normalize_route_path(route.get("path", "/"))
        if route_path == normalized_path:
            return route
    return None


def _parameterized_route(source: Any, path: str) -> Optional[Dict[str, Any]]:
    normalized_path = normalize_route_path(path)
    routes = source.get("routes", []) if isinstance(source, dict) else []
    for route in routes:
        if not isinstance(route, dict):
            continue
        route_path = normalize_route_path(route.get("path", "/"))
        if ":" not in route_path:
            continue

        route_segments = [segment for segment in route_path.split("/") if segment]
        path_segments = [segment for segment in normalized_path.split("/") if segment]
        if len(route_segments) != len(path_segments):
            continue
        if all(route_segment.startswith(":") or route_segment == path_segment for route_segment, path_segment in zip(route_segments, path_segments)):
            return route
    return None


def _match_route(metadata: Dict[str, Any], path: str) -> Optional[Dict[str, Any]]:
    return _exact_route(metadata, path) or _parameterized_route(metadata, path)


def _resolve_route(metadata: Dict[str, Any], site_config: Optional[Dict[str, Any]], path: str) -> Optional[Dict[str, Any]]:
    return (
        _exact_route(site_config, path)
        or _exact_route(metadata, path)
        or _parameterized_route(site_config, path)
        or _parameterized_route(metadata, path)
    )


def _resolve_default_page_id(metadata: Dict[str, Any], site_config: Optional[Dict[str, Any]]) -> str:
    configured = site_config.get("defaultPageId") if isinstance(site_config, dict) else None
    return str(configured or metadata.get("defaultPageId") or "default").strip() or "default"


def _resolve_not_found_page_id(metadata: Dict[str, Any], site_config: Optional[Dict[str, Any]]) -> str:
    for source in (site_config, metadata):
        if not isinstance(source, dict):
            continue
        configured = str(source.get("notFoundPageId") or "").strip()
        if configured:
            return configured

    route = _resolve_route(metadata, site_config, "/404")
    return str((route or {}).get("pageId") or "").strip()


def _assert_public_runtime_payload_key(key: str) -> None:
    decoded_key = str(key or "")
    if not decoded_key or "\\" in decoded_key or re.search(r"[?#\x00-\x1f\x7f]", decoded_key):
        raise ValueError("unsafe_runtime_payload_key")

    for _ in range(8):
        try:
            next_value = unquote(decoded_key, errors="strict")
        except UnicodeDecodeError:
            raise ValueError("unsafe_runtime_payload_key") from None
        if next_value == decoded_key:
            break
        decoded_key = next_value
    else:
        raise ValueError("unsafe_runtime_payload_key")

    if re.search(r"%[0-9A-Fa-f]{2}", decoded_key) or "\\" in decoded_key or re.search(r"[?#\x00-\x1f\x7f]", decoded_key):
        raise ValueError("unsafe_runtime_payload_key")

    segments = [segment.casefold() for segment in decoded_key.split("/") if segment]
    if any(segment in {".", "..", "server"} for segment in segments):
        raise ValueError("unsafe_runtime_payload_key")


def _load_payload(bucket: str, prefix: str, relative_path: str) -> Optional[Dict[str, Any]]:
    key = join_s3_key(prefix, relative_path)
    _assert_public_runtime_payload_key(key)
    return load_json_from_s3(bucket, key)


def _load_runtime_payloads(domain: str, prefix: str, page_id: str, lang: str, site_config: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    page_config = _load_payload(CONFIG_PAYLOADS_BUCKET_NAME, prefix, f"{domain}/{page_id}/page-config.json")
    shared_components = _load_payload(CONFIG_PAYLOADS_BUCKET_NAME, prefix, f"{domain}/components.json")
    page_components = _load_payload(CONFIG_PAYLOADS_BUCKET_NAME, prefix, f"{domain}/{page_id}/components.json")
    shared_variables = _load_payload(CONFIG_PAYLOADS_BUCKET_NAME, prefix, f"{domain}/variables.json")
    page_variables = _load_payload(CONFIG_PAYLOADS_BUCKET_NAME, prefix, f"{domain}/{page_id}/variables.json")
    shared_angora_combos = _load_payload(CONFIG_PAYLOADS_BUCKET_NAME, prefix, f"{domain}/angora-combos.json")
    page_angora_combos = _load_payload(CONFIG_PAYLOADS_BUCKET_NAME, prefix, f"{domain}/{page_id}/angora-combos.json")
    shared_i18n = _load_payload(CONFIG_PAYLOADS_BUCKET_NAME, prefix, f"{domain}/i18n/{lang}.json")
    page_i18n = _load_payload(CONFIG_PAYLOADS_BUCKET_NAME, prefix, f"{domain}/{page_id}/i18n/{lang}.json")

    if not site_config or not page_config or not page_components:
        return None

    return {
        "siteConfig": site_config,
        "pageConfig": page_config,
        "sharedComponents": shared_components,
        "pageComponents": page_components,
        "sharedVariables": shared_variables,
        "pageVariables": page_variables,
        "sharedAngoraCombos": shared_angora_combos,
        "pageAngoraCombos": page_angora_combos,
        "sharedI18n": shared_i18n,
        "pageI18n": page_i18n,
    }


def _merge_components(
    domain: str,
    page_id: str,
    shared_payload: Optional[Dict[str, Any]],
    page_payload: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    merged: dict[str, dict[str, Any]] = {}

    for payload in (shared_payload, page_payload):
        if not isinstance(payload, dict):
            continue
        for component in payload.get("components", []):
            if not isinstance(component, dict):
                continue
            component_id = str(component.get("id") or "").strip()
            if not component_id:
                continue
            merged[component_id] = component

    return {
        "version": page_payload.get("version") if isinstance(page_payload, dict) else 1,
        "domain": domain,
        "pageId": page_id,
        "components": list(merged.values()),
    }


def _merge_content_hub_bundle_components(
    components_payload: Dict[str, Any],
    article_bundle: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    bundle_components = article_bundle.get("components") if isinstance(article_bundle, dict) else None
    if not isinstance(bundle_components, list):
        return components_payload

    merged: dict[str, dict[str, Any]] = {}
    for component in components_payload.get("components", []):
        if not isinstance(component, dict):
            continue
        component_id = str(component.get("id") or "").strip()
        if component_id:
            merged[component_id] = component
    for component in bundle_components:
        if not isinstance(component, dict):
            continue
        component_id = str(component.get("id") or "").strip()
        component_type = str(component.get("type") or "").strip()
        if component_id and component_type:
            merged[component_id] = component

    output = copy.deepcopy(components_payload)
    output["components"] = list(merged.values())
    return output


def _merge_variables(
    domain: str,
    page_id: str,
    shared_payload: Optional[Dict[str, Any]],
    page_payload: Optional[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    if not isinstance(shared_payload, dict) and not isinstance(page_payload, dict):
        return None

    shared_variables = shared_payload.get("variables") if isinstance(shared_payload, dict) and isinstance(shared_payload.get("variables"), dict) else {}
    page_variables = page_payload.get("variables") if isinstance(page_payload, dict) and isinstance(page_payload.get("variables"), dict) else {}
    shared_computed = shared_payload.get("computed") if isinstance(shared_payload, dict) and isinstance(shared_payload.get("computed"), dict) else {}
    page_computed = page_payload.get("computed") if isinstance(page_payload, dict) and isinstance(page_payload.get("computed"), dict) else {}

    return {
        "version": (page_payload or shared_payload or {}).get("version", 1),
        "domain": domain,
        "pageId": page_id,
        "variables": _deep_merge(shared_variables, page_variables),
        "computed": _deep_merge(shared_computed, page_computed),
    }


def _merge_angora_combos(
    domain: str,
    page_id: str,
    shared_payload: Optional[Dict[str, Any]],
    page_payload: Optional[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    if not isinstance(shared_payload, dict) and not isinstance(page_payload, dict):
        return None

    shared_combos = shared_payload.get("combos") if isinstance(shared_payload, dict) and isinstance(shared_payload.get("combos"), dict) else {}
    page_combos = page_payload.get("combos") if isinstance(page_payload, dict) and isinstance(page_payload.get("combos"), dict) else {}

    return {
        "version": (page_payload or shared_payload or {}).get("version", 1),
        "domain": domain,
        "pageId": page_id,
        "combos": {**shared_combos, **page_combos},
    }


def _merge_i18n(
    domain: str,
    page_id: str,
    lang: str,
    shared_payload: Optional[Dict[str, Any]],
    page_payload: Optional[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    if not isinstance(shared_payload, dict) and not isinstance(page_payload, dict):
        return None

    shared_dictionary = shared_payload.get("dictionary") if isinstance(shared_payload, dict) and isinstance(shared_payload.get("dictionary"), dict) else {}
    page_dictionary = page_payload.get("dictionary") if isinstance(page_payload, dict) and isinstance(page_payload.get("dictionary"), dict) else {}

    return {
        "version": (page_payload or shared_payload or {}).get("version", 1),
        "domain": domain,
        "pageId": page_id,
        "lang": str((page_payload or shared_payload or {}).get("lang") or lang),
        "dictionary": _deep_merge(shared_dictionary, page_dictionary),
    }


def _merge_content_hub_bundle_i18n(
    i18n_payload: Optional[Dict[str, Any]],
    article_bundle: Optional[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    bundle_i18n = article_bundle.get("i18n") if isinstance(article_bundle, dict) else None
    if not isinstance(bundle_i18n, dict):
        return i18n_payload
    bundle_dictionary = bundle_i18n.get("dictionary") if isinstance(bundle_i18n.get("dictionary"), dict) else bundle_i18n
    if not isinstance(bundle_dictionary, dict):
        return i18n_payload

    payload = copy.deepcopy(i18n_payload) if isinstance(i18n_payload, dict) else {"version": 1, "dictionary": {}}
    dictionary = payload.get("dictionary") if isinstance(payload.get("dictionary"), dict) else {}
    payload["dictionary"] = _deep_merge(dictionary, bundle_dictionary)
    return payload


def _fallback_bundle(domain: str, page_id: str, metadata: Dict[str, Any], lifecycle: Dict[str, Any]) -> Dict[str, Any]:
    message = str(lifecycle.get("message") or "This site is currently unavailable. Please contact the administrator.")
    status = str(lifecycle.get("status") or "maintenance")
    metadata_routes = metadata.get("routes")
    fallback_routes = []
    if isinstance(metadata_routes, list):
        for route in metadata_routes:
            if not isinstance(route, dict):
                continue
            fallback_route = dict(route)
            fallback_route.pop("language", None)
            fallback_routes.append(fallback_route)
    if not fallback_routes:
        fallback_routes = [{"path": "/", "pageId": page_id, "label": "Unavailable"}]

    site_config = {
        "version": 1,
        "domain": domain,
        "aliases": metadata.get("aliases", []),
        "defaultPageId": page_id,
        "routes": fallback_routes,
        "lifecycle": lifecycle,
        "site": {
            "appIdentity": {
                "identifier": "zoolandingpage-fallback",
                "name": "Zoolandingpage",
                "version": "2.0.0",
                "description": "Lifecycle fallback experience",
            },
            "theme": {
                "defaultMode": "light",
                "palettes": {
                    "light": {
                        "bgColor": "#f7f1e9",
                        "textColor": "#1d2429",
                        "titleColor": "#152026",
                        "linkColor": "#8a3d14",
                        "accentColor": "#c45d1c",
                        "secondaryBgColor": "#efe3d3",
                        "secondaryTextColor": "#384149",
                        "secondaryTitleColor": "#152026",
                        "secondaryLinkColor": "#8a3d14",
                        "secondaryAccentColor": "#c45d1c",
                    },
                    "dark": {
                        "bgColor": "#172026",
                        "textColor": "#f6efe5",
                        "titleColor": "#fff9f3",
                        "linkColor": "#f9a46b",
                        "accentColor": "#ff7e36",
                        "secondaryBgColor": "#22313a",
                        "secondaryTextColor": "#dbcdbd",
                        "secondaryTitleColor": "#fff9f3",
                        "secondaryLinkColor": "#f9a46b",
                        "secondaryAccentColor": "#ff7e36",
                    },
                },
            },
            "i18n": {
                "defaultLanguage": "en",
                "supportedLanguages": ["en"],
            },
            "seo": {
                "siteName": "Zoolandingpage",
                "title": "Site unavailable",
                "description": message,
            },
        },
        "defaults": {
            "brand": {
                "displayName": "Zoolandingpage",
                "tagline": "Managed landing page service",
            },
        },
    }

    page_config = {
        "version": 1,
        "domain": domain,
        "pageId": page_id,
        "rootIds": ["lifecycleNotice"],
        "seo": {
            "title": f"Site {status}",
            "description": message,
        },
    }

    components = {
        "version": 1,
        "domain": domain,
        "pageId": page_id,
        "components": [
            {
                "id": "lifecycleNotice",
                "type": "container",
                "config": {
                    "tag": "section",
                    "classes": "ank-minHeight-100vh ank-display-flex ank-justifyContent-center ank-alignItems-center ank-padding-2rem ank-bgColor-bgColor",
                    "components": ["lifecycleCard"],
                },
            },
            {
                "id": "lifecycleCard",
                "type": "container",
                "config": {
                    "tag": "div",
                    "classes": "ank-maxWidth-720px ank-width-100p ank-padding-2rem ank-borderRadius-24px ank-bgColor-secondaryBgColor ank-display-flex ank-flexDirection-column ank-gap-1rem ank-boxShadow-0_18px_48px_rgba(0,0,0,0.12)",
                    "components": ["lifecycleTitle", "lifecycleMessage"],
                },
            },
            {
                "id": "lifecycleTitle",
                "type": "text",
                "config": {
                    "tag": "h1",
                    "classes": "ank-fontSize-2rem ank-fontWeight-700 ank-color-titleColor",
                    "text": "Site temporarily unavailable",
                },
            },
            {
                "id": "lifecycleMessage",
                "type": "text",
                "config": {
                    "tag": "p",
                    "classes": "ank-fontSize-1rem ank-lineHeight-1_6 ank-color-textColor",
                    "text": message,
                },
            },
        ],
    }

    return {
        "version": 1,
        "domain": domain,
        "pageId": page_id,
        "sourceStage": "fallback",
        "generatedAt": now_iso(),
        "lifecycle": _public_lifecycle(lifecycle),
        "siteConfig": _public_site_config(site_config),
        "pageConfig": page_config,
        "components": components,
        "metadata": {
            "status": status,
            "fallbackMode": lifecycle.get("fallbackMode", "system"),
        },
    }


def _validate_thn_protected_runtime(site_config: Dict[str, Any], environment: str) -> None:
    # Only the dedicated THN v2 profile is closed here; generic/v1 sites retain
    # their existing read-only projection and registered alias behavior.
    runtime = site_config.get("runtime") if isinstance(site_config, dict) else None
    auth = runtime.get("authRemote") if isinstance(runtime, dict) else None
    if site_config.get("domain") != "thehairnarrative.com" or not isinstance(auth, dict) or not (auth.get("authProfileId") == "journal-owner" or str(auth.get("endpoint", "")).startswith("/auth-v2/")):
        return
    server_environment = {"test": "test", "prod": "production", "production": "production"}.get(os.getenv("ENVIRONMENT_NAME", ""))
    origins = {"test": "https://admin-test.thehairnarrative.com", "production": "https://admin.thehairnarrative.com"}
    if (server_environment is None or environment != server_environment
        or auth.get("authProfileId") != "journal-owner" or auth.get("enabled") is not True or auth.get("endpoint") != "/auth-v2/runtime-config"
        or auth.get("requiredOrigin") != origins[server_environment]):
        raise ValueError("protected_runtime_profile_invalid")


def _read_catalog_item(pk: str, sk: str) -> Optional[Dict[str, Any]]:
    response = get_table(CONFIG_TABLE_NAME).get_item(Key={"pk": pk, "sk": sk}, ConsistentRead=True)
    return response.get("Item")


def _published_bundle(
    *,
    request_id: str,
    requested_domain: str,
    domain: str,
    resolved_alias: Optional[str],
    environment: str,
    version_id: str,
    prefix: str,
    path: str,
    lang: str,
    lifecycle: Dict[str, Any],
    site_metadata: Dict[str, Any],
    route: Optional[Dict[str, Any]],
    page_id: str,
    payloads: Dict[str, Any],
    not_found_status: bool = False,
    fallback_from_domain: Optional[str] = None,
    article_bundle: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    _validate_thn_protected_runtime(payloads["siteConfig"], environment)
    variables_payload = _merge_content_hub_variables(
        _merge_variables(domain, page_id, payloads["sharedVariables"], payloads["pageVariables"]),
        payloads["siteConfig"],
        path,
    )
    variables_payload = _merge_content_hub_bundle_variables(variables_payload, article_bundle)
    page_config = _merge_content_hub_page_config_seo(
        payloads["pageConfig"],
        payloads["siteConfig"],
        variables_payload,
    )
    page_config = _merge_content_hub_bundle_page_config_seo(
        page_config,
        payloads["siteConfig"],
        article_bundle,
        _content_hub_current_article(variables_payload),
    )
    components_payload = _merge_content_hub_bundle_components(
        _merge_components(domain, page_id, payloads["sharedComponents"], payloads["pageComponents"]),
        article_bundle,
    )
    stack_environment = {"test": "test", "prod": "production", "production": "production"}.get(os.getenv("ENVIRONMENT_NAME", ""))
    route_auth = route.get("auth") if isinstance(route, dict) else None
    if (domain == CATALOG_DOMAIN and page_id in CATALOG_PAGES and path == f"/{page_id}"
            and environment == stack_environment and not not_found_status
            and (route_auth is None or isinstance(route_auth, dict) and route_auth.get("required") is not True)):
        try:
            variables_payload, page_config = apply_catalog_overlay(
                environment, page_id, variables_payload, page_config, components_payload, _read_catalog_item,
            )
        except Exception:
            # The authored payload stays available if an optional catalog read or validation fails.
            log("WARN", "Catalog overlay unavailable", environment=environment, pageId=page_id)
    i18n_payload = _merge_content_hub_bundle_i18n(
        _merge_i18n(domain, page_id, lang, payloads["sharedI18n"], payloads["pageI18n"]),
        article_bundle,
    )
    return {
        "version": 1,
        "domain": domain,
        "pageId": page_id,
        "sourceStage": "published",
        "environment": environment,
        "versionId": version_id,
        "lang": lang,
        "generatedAt": now_iso(),
        "route": _public_route(route),
        "lifecycle": _public_lifecycle(lifecycle),
        "siteConfig": _public_site_config(payloads["siteConfig"]),
        "pageConfig": page_config,
        "components": components_payload,
        "variables": variables_payload,
        "angoraCombos": _merge_angora_combos(domain, page_id, payloads["sharedAngoraCombos"], payloads["pageAngoraCombos"]),
        "i18n": i18n_payload,
        "metadata": {
            "requestId": request_id,
            "requestedDomain": requested_domain,
            "resolvedAlias": resolved_alias,
            "environment": environment,
            "resolvedPath": path,
            "statusCode": 404 if not_found_status else 200,
            "notFound": not_found_status,
            "fallbackFromDomain": fallback_from_domain,
            "contentHubs": _public_content_hubs(site_metadata) or _public_content_hubs({"domain": domain, **payloads.get("siteConfig", {})}),
        },
    }


def _canonical_not_found_response(
    *,
    request_id: str,
    requested_domain: str,
    path: str,
    lang: str,
    environment: str,
    fallback_from_domain: Optional[str],
) -> Dict[str, Any]:
    domain = CANONICAL_NOT_FOUND_DOMAIN
    metadata = load_item(CONFIG_TABLE_NAME, site_pk(domain))
    if not isinstance(metadata, dict):
        return not_found("Canonical 404 metadata not found", domain=domain, requestedDomain=requested_domain)

    lifecycle = metadata.get("lifecycle") if isinstance(metadata.get("lifecycle"), dict) else {"status": "active"}
    published_pointer = _published_pointer(metadata, environment)
    effective_environment = environment
    if not published_pointer and environment != "production":
        published_pointer = _published_pointer(metadata, "production")
        effective_environment = "production"
    if not published_pointer:
        return not_found("Canonical 404 published configuration not found", domain=domain, environment=environment)

    version_id = str(published_pointer.get("versionId") or "").strip()
    prefix = str(published_pointer.get("prefix") or default_version_prefix(domain, version_id)).strip()
    if not prefix:
        return not_found("Canonical 404 published configuration prefix is missing", domain=domain)

    site_config = _load_payload(CONFIG_PAYLOADS_BUCKET_NAME, prefix, f"{domain}/site-config.json")
    published_metadata = _published_metadata_scope(metadata, site_config, published_pointer)
    supported_languages = _supported_site_languages(site_config)
    _validate_route_languages(site_config, supported_languages)
    _validate_route_languages(published_metadata, supported_languages)
    page_id = _resolve_not_found_page_id(published_metadata, site_config) or "not-found"
    route = _resolve_route(published_metadata, site_config, "/404")
    lang = _effective_route_language(route, lang, site_config)
    payloads = _load_runtime_payloads(domain, prefix, page_id, lang, site_config)
    if not payloads:
        return not_found("Canonical 404 payload set is incomplete", domain=domain, pageId=page_id, versionId=version_id)

    return ok(_published_bundle(
        request_id=request_id,
        requested_domain=requested_domain,
        domain=domain,
        resolved_alias=None,
        environment=effective_environment,
        version_id=version_id,
        prefix=prefix,
        path=path,
        lang=lang,
        lifecycle=lifecycle,
        site_metadata=published_metadata,
        route=route,
        page_id=page_id,
        payloads=payloads,
        not_found_status=True,
        fallback_from_domain=fallback_from_domain,
    ))


def lambda_handler(event: Dict[str, Any], context: Any) -> Dict[str, Any]:
    request_id = get_request_id(context)
    requested_domain = _resolve_domain(event)
    requested_environment = _requested_environment_override(event)
    path = _resolve_path(event)
    requested_lang = get_query_value(event, "lang")
    lang = requested_lang or "en"

    if not requested_domain:
        return bad_request("Missing domain. Provide query parameter 'domain' or a host header.")

    try:
        domain, metadata, resolved_alias, environment = _resolve_site_metadata(requested_domain)
        if requested_environment and not resolved_alias:
            environment = requested_environment

        if not metadata:
            return _canonical_not_found_response(
                request_id=request_id,
                requested_domain=requested_domain,
                path=path,
                lang=lang,
                environment=requested_environment or _infer_environment_from_domain(requested_domain),
                fallback_from_domain=requested_domain,
            )

        lifecycle = metadata.get("lifecycle") if isinstance(metadata.get("lifecycle"), dict) else {"status": "active"}
        published_pointer = _published_pointer(metadata, environment)
        version_id = str((published_pointer or {}).get("versionId") or "").strip()
        prefix = str(
            (published_pointer or {}).get("prefix")
            or (default_version_prefix(domain, version_id) if published_pointer else "")
        ).strip()
        raw_site_config = (
            _load_payload(CONFIG_PAYLOADS_BUCKET_NAME, prefix, f"{domain}/site-config.json")
            if published_pointer and prefix
            else None
        )
        published_metadata = _published_metadata_scope(metadata, raw_site_config, published_pointer)
        supported_languages = _supported_site_languages(raw_site_config)
        _validate_route_languages(raw_site_config, supported_languages)
        _validate_route_languages(published_metadata, supported_languages)

        if str(lifecycle.get("status") or "active") != "active":
            route = _resolve_route(published_metadata, raw_site_config, path)
            page_id = str(
                (route or {}).get("pageId")
                or _resolve_default_page_id(published_metadata, raw_site_config)
            ).strip() or "default"
            bundle = _fallback_bundle(domain, page_id, published_metadata, lifecycle)
            bundle["environment"] = environment
            return ok(bundle)

        if not published_pointer:
            return _canonical_not_found_response(
                request_id=request_id,
                requested_domain=requested_domain,
                path=path,
                lang=lang,
                environment=environment,
                fallback_from_domain=domain,
            )

        if not prefix:
            return not_found("Published configuration prefix is missing", domain=domain)

        route = _resolve_route(published_metadata, raw_site_config, path)
        lang = _effective_route_language(route, requested_lang, raw_site_config)
        content_hub_metadata_cache: Dict[tuple[str, str, str], list[Dict[str, Any]]] = {}
        site_config = _merge_content_hub_runtime_indexes(
            raw_site_config,
            lang,
            environment,
            content_hub_metadata_cache,
        )
        if not site_config:
            return _canonical_not_found_response(
                request_id=request_id,
                requested_domain=requested_domain,
                path=path,
                lang=lang,
                environment=environment,
                fallback_from_domain=domain,
            )

        route = _resolve_route(published_metadata, site_config, path)
        should_render_not_found = False
        article_bundle = None
        if route:
            page_id = str(
                route.get("pageId")
                or _resolve_default_page_id(published_metadata, site_config)
            ).strip() or "default"
        elif path == "/":
            page_id = _resolve_default_page_id(published_metadata, site_config)
        else:
            page_id = _resolve_not_found_page_id(published_metadata, site_config)
            should_render_not_found = True
            route = _resolve_route(published_metadata, site_config, "/404")

        if not should_render_not_found and _is_content_hub_article_path(site_config, path):
            if not _content_hub_public_article_exists(site_config, path):
                page_id = _resolve_not_found_page_id(published_metadata, site_config)
                should_render_not_found = True
                route = _resolve_route(published_metadata, site_config, "/404")
            else:
                article_bundle = _content_hub_bundle_for_path(site_config, path, lang, environment)
                if not article_bundle and _has_shared_zoosite_blog(site_config, path):
                    current = (_content_hub_public_variables(site_config, path) or {}).get("currentArticle", {})
                    if not current.get("articleContent"):
                        page_id = _resolve_not_found_page_id(published_metadata, site_config)
                        should_render_not_found = True
                        route = _resolve_route(published_metadata, site_config, "/404")

        if not should_render_not_found and _content_hub_taxonomy_route(site_config, path):
            if not _content_hub_public_taxonomy_exists(site_config, path):
                page_id = _resolve_not_found_page_id(published_metadata, site_config)
                should_render_not_found = True
                route = _resolve_route(published_metadata, site_config, "/404")

        final_lang = _effective_route_language(route, requested_lang, raw_site_config)
        if final_lang != lang:
            lang = final_lang
            site_config = _merge_content_hub_runtime_indexes(
                raw_site_config,
                lang,
                environment,
                content_hub_metadata_cache,
            )
            if not site_config:
                return _canonical_not_found_response(
                    request_id=request_id,
                    requested_domain=requested_domain,
                    path=path,
                    lang=lang,
                    environment=environment,
                    fallback_from_domain=domain,
                )
            if should_render_not_found:
                page_id = _resolve_not_found_page_id(published_metadata, site_config)
                route = _resolve_route(published_metadata, site_config, "/404")

        if should_render_not_found and not page_id:
            return _canonical_not_found_response(
                request_id=request_id,
                requested_domain=requested_domain,
                path=path,
                lang=lang,
                environment=environment,
                fallback_from_domain=domain,
            )

        payloads = _load_runtime_payloads(domain, prefix, page_id, lang, site_config)
        if not payloads and should_render_not_found:
            return _canonical_not_found_response(
                request_id=request_id,
                requested_domain=requested_domain,
                path=path,
                lang=lang,
                environment=environment,
                fallback_from_domain=domain,
            )

        if not payloads:
            return not_found(
                "Published payload set is incomplete",
                domain=domain,
                pageId=page_id,
                versionId=version_id,
            )

        return ok(_published_bundle(
            request_id=request_id,
            requested_domain=requested_domain,
            domain=domain,
            resolved_alias=resolved_alias,
            environment=environment,
            version_id=version_id,
            prefix=prefix,
            path=path,
            lang=lang,
            lifecycle=lifecycle,
            site_metadata=published_metadata,
            route=route,
            page_id=page_id,
            payloads=payloads,
            not_found_status=should_render_not_found,
            article_bundle=article_bundle if not should_render_not_found else None,
        ))
    except Exception as exc:
        log("ERROR", "Runtime bundle read failed", requestId=request_id, errorType=type(exc).__name__)
        return server_error()
