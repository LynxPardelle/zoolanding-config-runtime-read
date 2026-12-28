# Zoolanding Config Runtime Read

<!-- zoolanding-hub-routing:start -->
## Zoolanding Knowledge Router

Shared procedures are routed through the Zoolandingpage hub. Start with [AGENTS.md](AGENTS.md) and open only the document needed for the current task.

| Task | Read |
| --- | --- |
| Draft lifecycle and runtime publication | [docs/11-draft-lifecycle.md](https://github.com/LynxPardelle/zoolandingpage/blob/main/docs/11-draft-lifecycle.md) |
| Runtime data-source contract | [docs/api-driven-config/15-runtime-api-proxy-data-sources.md](https://github.com/LynxPardelle/zoolandingpage/blob/main/docs/api-driven-config/15-runtime-api-proxy-data-sources.md) |
| Domain and alias behavior | [docs/13-managed-alias-front-door.md](https://github.com/LynxPardelle/zoolandingpage/blob/main/docs/13-managed-alias-front-door.md) |
| Fleet ownership | [docs/repository-map.md](https://github.com/LynxPardelle/zoolandingpage/blob/main/docs/repository-map.md) |

Critical repository-specific safety, deployment, and rollback rules remain local.
<!-- zoolanding-hub-routing:end -->

This Lambda resolves the active site by domain and route, checks lifecycle status, and returns one effective `TRuntimeBundlePayload` for the Angular app.

The public site configuration can include `runtime.consentMeasurement` only when
`runtime.analytics.enabled` is false and `runtime.analytics.googleTag` is absent.
Its only fields are a public GA4 `measurementId` and a single-segment local
`privacyPath`. An invalid object is omitted in full. The browser handles the
visitor's choice. Runtime Read neither records this choice nor sends events.

## Repository Guide

- Start agent work at [AGENTS.md](AGENTS.md); implementation is in [lambda_function.py](lambda_function.py).
- IAM and environments are owned by [template.yaml](template.yaml), [samconfig.toml](samconfig.toml), and [.github/workflows](.github/workflows/).
- Dated evidence belongs in [changelog/](changelog/README.md).
- Shared ownership and contracts live in the hub [documentation index](https://github.com/LynxPardelle/zoolandingpage/blob/main/docs/README.md), [repository map](https://github.com/LynxPardelle/zoolandingpage/blob/main/docs/repository-map.md), [managed-alias guide](https://github.com/LynxPardelle/zoolandingpage/blob/main/docs/13-managed-alias-front-door.md), and [content-hub package contract](https://github.com/LynxPardelle/zoolandingpage/blob/main/docs/api-driven-config/18-content-hub-article-packages.md).

## Responsibilities

- Read site metadata from DynamoDB.
- Resolve alias domains back to the canonical site and environment when `site-config.json.aliases` or `site-config.json.environments.*.aliases` declares alternate hosts.
- Resolve the current page by host and route.
- Resolve exact routes before parameterized route patterns such as `/blog/:categorySlug`.
- Honor an optional canonical `routes[].language` before request/default language selection, preserve exact supported request locales, and resolve regional requests to a published base language when available.
- Load the published payload set from S3, rejecting individual JSON objects larger than 1 MiB before parsing.
- Merge shared and page components.
- Merge shared and page variables, angora combos, and i18n dictionaries.
- Return a professional fallback bundle when the site is in `maintenance` or `suspended` state.
- Return safe public content hub metadata for blog/article-style features.

## ZooBeriah catalog

The published bundles for `zooberiahsystems.com/sitios-web` and `/productos` can overlay an approved source on the authored catalog seed. `catalog_overlay.py` owns the runtime source registrations, scoped to one stack environment, canonical domain, entry ID and public card ID. TEST and production register `zoositioweb.com.mx` for the existing ZooSitioWeb website card. The production overlay takes effect after Authoring enrolls the exact production publisher and records a current projection.

Runtime Read uses strongly consistent `GetItem` reads on its own registry table. It checks the current published pointer and the entries digest before using a projection. If a projection is missing, stale, legacy, or unavailable, the bundle uses the authored seed. A current declared snapshot can replace or retire the registered card. The same list feeds the page components, result count, search and `ItemList`. The products page activates only after its `productsList` loop is published, and its section IDs follow the list. Other routes use their existing payloads.

## AWS dependencies

- DynamoDB table: `zoolanding-config-registry`
- S3 bucket: `zoolanding-config-payloads`
- API Gateway: `GET /runtime-bundle`, limited at the stage method to 25 requests/second with a burst of 50
- CloudWatch Logs
- Lambda reserved concurrency: `100`

The API Gateway throttle targets only `GET /runtime-bundle`; CORS `OPTIONS` remains available and is not assigned this method setting. API Gateway throttling is best-effort protection against anonymous amplification, not a guaranteed request ceiling or a replacement for a separately approved WAF policy.

## Environment variables

- `CONFIG_TABLE_NAME`
- `CONFIG_PAYLOADS_BUCKET_NAME`
- `ENVIRONMENT_NAME`
- `LOG_LEVEL`

## Local verification

```powershell
python -m unittest discover -s tests -p "test_*.py"
```

For SAM, IAM, parameter, or workflow changes, also run `sam validate` when SAM is available and `actionlint` for workflows. Unit tests must not call live AWS services.

## Deploy

Pushes to `dev` run CI only and do not deploy AWS infrastructure. Pushes to `test` and `main` trigger their environment-specific AWS deployment workflows. Use the workflow-guarded promotion path feature branch -> `dev` -> `test` -> `main`, and do not merge or deploy without explicit approval for the target environment. Plain `sam deploy` uses the default production-oriented profile; do not use it for exploratory validation.

Test and production deployment workflows serialize the entire run by environment and Git ref. They do not cancel an in-progress run, because cancellation could interrupt a CloudFormation operation after it has started mutating infrastructure. A validation job without OIDC runs for each environment: it executes tests, restores a clean checkout of the exact `${{ github.sha }}` with persisted Git credentials disabled, stages `.build/runtime-read` with only `lambda_function.py`, `zoolanding_lambda_common.py`, and `catalog_overlay.py`, and validates and builds with SAM CLI `1.163.0`. For the authorized TEST migration, validation also creates a deterministic, uncompressed `runtime-read.zip`, a derived release template whose `CodeUri` points to that file, and the base64 Lambda `CodeSha256`; it uploads only those three files and their SHA-256 manifest for one day. The TEST privileged job downloads that artifact by the ID emitted by the validation job in the same workflow run, verifies the manifest digest, every file hash, the exact file set, and the ZIP's Lambda digest, and does not check out or execute repository code. Immediately before AWS credentials are obtained, an inline pinned-action verifier repeats the full same-repository merged-PR check, including source/base branches and SHAs, parent order, event predecessor, and a final target-tip read. TEST deployment then uses the verified release template with explicit parameters that match `samconfig.toml` and verifies that the stable `live` alias resolves to an immutable version with the exact validated `CodeSha256`. The production workflow continues using its guarded built-artifact path.

The shared source template remains on the existing unaliased SAM transform used by production. Only the TEST artifact packager derives the two-transform template and injects the `live` alias properties; the production workflow neither calls that packager nor consumes its output.

This runtime repository cannot expand IAM permissions. The Zoolanding infrastructure repository owns the retained permissions boundary and CloudFormation execution role; deployment requires both environment-specific ARNs, and the SAM function must attach the supplied boundary. Each workflow compares its configured, non-secret CloudFormation role ARN with the exact ARN for that environment and will fail closed before requesting AWS credentials if it is absent or different.

In TEST, SAM publishes each deployment as an immutable Lambda version behind the stable `live` alias. `AWS::LanguageExtensions` runs before `AWS::Serverless-2016-10-31`, so parameter references are resolved before SAM derives the generated version identity; this prevents a parameter-only environment change from updating `$LATEST` while leaving `live` on an older configuration. `AutoPublishAliasAllProperties` makes version-relevant function changes produce a new version, and `VersionDeletionPolicy: Retain` preserves earlier generated versions. SAM binds both the API Gateway integration and its Lambda permission to `live`; the public `ApiUrl` and base function-name output remain unchanged.

Before promoting this alias-aware template, `zoolandingpage-aws-infra` must first deploy the matching narrowly scoped CloudFormation permissions for Lambda alias and version management in the same target environment. Do not update `live` manually. To roll back, promote an approved revert or prior immutable source revision through the same guarded workflow so CloudFormation moves `live` and the API permission together; retained versions remain available for verification and recovery.

CloudFormation stores `--role-arn` on the stack and uses that associated role for future operations. Omitting `--role-arn` from a later deploy does not detach or roll back that association; the workflows still pass it explicitly so configuration drift is visible. Changing only `AWS_ROLE_ARN`, the GitHub OIDC caller, does not change the stack's retained CloudFormation role. This persistence matches the AWS [`UpdateStack --role-arn` contract](https://docs.aws.amazon.com/cli/latest/reference/cloudformation/update-stack.html).

The migration sequence uses the legacy GitHub OIDC caller only for temporary bootstrap and caller rollback: first pass the new retained role to CloudFormation, verify the completed update and runtime smoke tests, and only then switch `AWS_ROLE_ARN` to the scoped caller. Restoring the legacy caller after a failed caller cutover changes only who invokes CloudFormation; it does not remove the retained role or the function permissions boundary. Before any future IAM permission change, role replacement, or deletion, create or update the replacement in `zoolandingpage-aws-infra` first, point `AWS_CLOUDFORMATION_ROLE_ARN` to it, deploy with the new explicit `--role-arn`, verify the stack's `RoleARN` and function boundary, and only then retire the old role.

The checked-in `samconfig.toml` has no `dev` deployment profile. Its named deployment profiles are `test` and `prod` in `us-east-1`.

- `test` uses `zoolanding-config-registry-test` and `zoolanding-config-payloads-test`.
- `prod` uses the existing production table and bucket names.

The SAM template owns the runtime-read reserved concurrency guard. Keep `ReservedConcurrentExecutions` at `100` unless a new load test and cost review justify changing it. Use the hub repo script `tools/ops/configure-runtime-observability.mjs` to manage the matching CloudWatch alarms, SNS alert topic, tags, and notification-only budget.

The first non-interactive deployment command used was:

```bash
sam deploy --stack-name zoolanding-config-runtime-read --region us-east-1 --capabilities CAPABILITY_IAM --resolve-s3 --no-confirm-changeset --no-fail-on-empty-changeset --parameter-overrides ConfigTableName=zoolanding-config-registry ConfigPayloadsBucketName=zoolanding-config-payloads LogLevel=INFO
```

Use the output `ApiUrl` value as the runtime base for `configApiUrl` in the Angular app.

Current deployed endpoint:

```text
https://y84vk0v44l.execute-api.us-east-1.amazonaws.com/Prod/runtime-bundle
```

## Manual smoke test

The currently verified test pilot is the authored alias `test.zoositioweb.com.mx`. Keep the response body in memory and print only the contract fields:

```powershell
$publicResponse = Invoke-WebRequest "https://your-api-id.execute-api.us-east-1.amazonaws.com/Prod/runtime-bundle?domain=test.zoositioweb.com.mx&path=/&lang=es"
$publicPayload = $publicResponse.Content | ConvertFrom-Json
[pscustomobject]@{
  httpStatus = [int]$publicResponse.StatusCode
  metadataStatus = $publicPayload.metadata.statusCode
  notFound = $publicPayload.metadata.notFound
  hasSiteConfig = $null -ne $publicPayload.siteConfig
  hasPageConfig = $null -ne $publicPayload.pageConfig
}
```

The public home smoke must return HTTP `200`, `metadata.statusCode` `200`, `metadata.notFound` `false`, and both config flags `true`.

`/server/*` is not a backend descriptor route. For the verified pilot, a request such as `path=%2Fserver%2Fintegrations.json` returns an HTTP `200` public not-found bundle whose `metadata.statusCode` is `404`, whose `metadata.notFound` is `true`, and whose route is `/404`; it does not expose a server descriptor. Inspect only those fields and never print or persist the full response during an operational smoke.

The request also works without the `domain` query string when the API receives a `Host` or `X-Forwarded-Host` header that matches a configured site or an authored alias.

Runtime requests can use `environment=dev` or `environment=test` on canonical-domain reads when the frontend/API proxy is configured to request non-production bundles.

## Fixed-language routes

A route may opt into one supported language:

```json
{
  "routes": [
    { "path": "/campaign/eng", "pageId": "campaign", "language": "en" },
    { "path": "/campaign/zh", "pageId": "campaign", "language": "zh" }
  ],
  "site": {
    "i18n": {
      "defaultLanguage": "es",
      "supportedLanguages": ["es", "en", "zh"]
    }
  }
}
```

Runtime Read resolves an exact site-config route before older metadata and before parameterized matches. A route-bound language is authoritative even when the request supplies a conflicting `lang`; the returned top-level `lang`, matched `route.language`, projected `siteConfig.routes`, and loaded i18n path therefore stay aligned. This also applies when an unknown, missing-article, or missing-taxonomy path ultimately selects an exact fixed-language `/404` route. Older metadata that omits `language` remains compatible because the exact published site-config route supplies it.

The active immutable published pointer and its package are the runtime source of truth. Config Authoring updates the registry's package-derived `defaultPageId`, `routes`, and `contentHubs` fields for a newer draft before that draft is published. When the registry draft pointer does not identify the active published version, Runtime Read removes all three fields from its published-metadata view and relies on the immutable published `site-config.json` plus legacy `default` fallback. Draft-ahead defaults, routes, and hubs are therefore not resolved, validated, or projected until publication moves the environment pointer. Metadata without a draft pointer and metadata whose draft pointer matches the published version retain their compatibility behavior; metadata routes remain limited to paths present in the published site config.

For routes without `language`, an exact supported request locale keeps its original request spelling and payload filename behavior. Otherwise, a regional request uses its base language when that base appears in `site.i18n.supportedLanguages`: for example, `lang=es-419` selects `es` on a site publishing `es` and `en`, and the returned `lang` and dictionary paths use `es`. A fixed route language still takes precedence over both cases. Requests without a supported exact or base match retain the previous request/default/`en` behavior, including the historical lowercase safe-ID treatment for configured defaults and their payload filenames.

Every present route language must already be canonical, must appear in `site.i18n.supportedLanguages` (string or `{ "code": "..." }` form), and must have a nonempty, trim-stable string `pageId`. Each `(pageId, language)` must be unique within its route source. Runtime Read validates the published site config and any in-snapshot metadata fallback before loading localized payloads and before returning maintenance or suspension fallbacks. Invalid, unsupported, noncanonical, malformed-page, or duplicate published values fail closed through the generic public `500` response without returning route content or private diagnostics.

## Public draft font faces

Runtime Read preserves an optional `site.fonts` collection from the immutable published site config, following the hub's [draft font-face contract at the validated TEST release](https://github.com/LynxPardelle/zoolandingpage/blob/01b6e9f8dbdbb52532502b78d89b170a96e6000c/docs/api-driven-config/23-draft-font-faces.md). It returns only valid `family`, `src`, optional `weight`, and optional `style` descriptors; it never fetches font files or injects descriptor defaults.

The projection accepts at most eight faces with bounded ASCII family names, root-relative or HTTPS WOFF2 sources, and valid, nonoverlapping weight ranges for each case-insensitive family and style. Source URLs cannot contain credentials, ports, queries, fragments, traversal, or encoded syntax. The existing recursive sensitive-value filter still applies. An invalid or sensitive descriptor causes the entire optional collection to be omitted, not truncated or partially published. An absent field remains absent, and an explicitly empty array remains empty. All other public-field, environment, and server-only boundaries are unchanged.

## Content hub runtime metadata

An optional `runtime.contentHubs[].localePolicy: "published-only"` enables a
per-hub published-localization contract. Without it, the existing fallback
behavior is unchanged. Any other present value is rejected rather than silently
falling back. The public config allowlist preserves the option.

In this mode, an article must have its own valid, nonempty localization for the
requested language, including title, path and publication date. No localized
text, body, dates or cover fields are borrowed from the selected top-level
language. The producer must include only published translations in
`localizations`; private revisions are not eligible. Missing translations are
omitted from Home/Journal data, and their detail route resolves as missing without
reading another language's package.

Only the dynamic published article index is authoritative for opted-in hubs.
Authored static `publicArticles` cannot revive a missing or unpublished
translation, even if the metadata-table binding is absent. Legacy hubs retain
their existing static fallback and mixed-hub behavior. This change is a local
candidate until separately released; no draft opt-in or AWS activation is implied.

When `site-config.json` includes `contentHubs`, the runtime bundle includes a safe projection under `metadata.contentHubs`. The legacy projection is allowlisted to `hubId`, `name`, `defaultLanguage`, and `canonicalDraftDomain`; arbitrary nested authoring fields are not exposed. The returned `siteConfig` independently allowlists the fixed object fields in the public `TDraftSiteConfigPayload`, `TDraftSiteRuntimeConfig`, route, lifecycle, auth, data-source, API-action, and `TContentHubRuntimeConfig` contracts. Deliberately dynamic public maps such as `defaults` and data-source input values remain customizable, but sensitive key and value classes are removed recursively. JSON `null` remains a valid public value and is not confused with a blocked value.

Dynamic Content Hub index hydration accepts at most four hubs per request and performs at most two DynamoDB queries of 200 items each for each article or taxonomy index. The worst case is therefore eight indexes, 16 DynamoDB queries, and 400 records per individual index. Article-package resolution reuses the hydrated public article identity, verifies its current published/public metadata with one exact item read, and consults the exact slug pointer only as a legacy bundle-key fallback; it does not query the article index again. Ordinary non-article routes do not attempt an article-package lookup. Hubs that outgrow this bounded compatibility path require a separately designed precomputed paginated index; Runtime Read does not perform unbounded table reads.

When a missing Content Hub path changes from the requested locale to a fixed-language `/404`, Runtime Read reuses the request-scoped bounded metadata reads while rebuilding only the locale-specific public projection. The query limits above therefore do not double during final-route language resolution.

## Server-only package boundary

A published draft package may contain backend policy under `server/` for services such as Auth Admin, API Proxy, Data Spaces, Commerce, Integrations, and Notifications. Runtime Read must never request or return those descriptors. The current descriptor contract is documented in the hub [server-only integration foundation](https://github.com/LynxPardelle/zoolandingpage/blob/main/docs/api-driven-config/22-server-only-integration-microservices.md).

Every config-bucket object key is checked before the S3 request. Validation repeatedly decodes percent-encoded input and rejects dot segments, backslashes, query or fragment delimiters, control characters, encoded residue, and any case-insensitive path segment named `server`. This directory-level deny remains effective when new descriptor filenames are added.

Every JSON object loaded from the config or Content Hub package bucket is limited to 1 MiB. Runtime Read checks S3 `ContentLength` when present and still performs a bounded body read so missing or incorrect metadata cannot bypass the limit. Oversized objects fail closed through the generic runtime error contract.

The Lambda role has an explicit `s3:GetObject` deny for canonical lowercase `*/server/*` objects before its bucket-wide read allow. It also retains `s3:ListBucket` on the config bucket so missing optional payload keys preserve the loader contract: [Amazon S3 returns `403 Access Denied` for a missing `GetObject` key when the caller lacks that permission, and `404 Not Found` when the caller has it](https://docs.aws.amazon.com/AmazonS3/latest/API/API_GetObject.html). Runtime Read does not enumerate the bucket; it uses the 404 result to treat optional shared and language payloads as absent. `s3:ListBucket` does not grant object content access, and the server-only `GetObject` deny remains in force. S3 object keys and IAM resource matching are case-sensitive, so that IAM deny is defense in depth for canonical authoring output; the case-insensitive application guard remains responsible for alternate casing and encoded variants before S3. A future split into separate public and server-only prefixes or buckets could narrow the allow itself, but requires coordinated authoring and migration work and is not part of this change.

Rejected or unexpected runtime reads return the generic `500` error contract. Error logs retain the Lambda request ID and exception type, but omit raw domain, path, exception message, descriptor content, credentials, and customer data.

## Required data shape

The DynamoDB item for each site should look like this:

```json
{
  "pk": "SITE#zoolandingpage.com.mx",
  "sk": "METADATA",
  "type": "site-metadata",
  "version": 1,
  "domain": "zoolandingpage.com.mx",
  "aliases": ["zoolandingpage.com.mx"],
  "environmentAliases": {
    "test": ["test.zoolandingpage.com.mx"]
  },
  "defaultPageId": "default",
  "routes": [{ "path": "/", "pageId": "default" }],
  "lifecycle": {
    "status": "active",
    "fallbackMode": "system",
    "updatedAt": "2026-03-31T00:00:00Z",
    "updatedBy": "system"
  },
  "published": {
    "versionId": "20260331T000000Z-localabcd1234",
    "prefix": "sites/zoolandingpage.com.mx/versions/20260331T000000Z-localabcd1234",
    "updatedAt": "2026-03-31T00:00:00Z",
    "updatedBy": "system"
  },
  "publishedEnvironments": {
    "production": {
      "versionId": "20260331T000000Z-localabcd1234",
      "prefix": "sites/zoolandingpage.com.mx/versions/20260331T000000Z-localabcd1234"
    },
    "test": {
      "versionId": "20260331T010000Z-testabcd1234",
      "prefix": "sites/zoolandingpage.com.mx/versions/20260331T010000Z-testabcd1234"
    }
  }
}
```

Each alias also gets a lightweight lookup item:

```json
{
  "pk": "ALIAS#test.zoolandingpage.com.mx",
  "sk": "SITE",
  "type": "site-alias",
  "alias": "test.zoolandingpage.com.mx",
  "domain": "zoolandingpage.com.mx",
  "environment": "test"
}
```

If `environment` is missing on an alias item, runtime-read treats it as `production` for backward compatibility. Production uses the legacy `published` pointer first and falls back to `publishedEnvironments.production`. Test aliases require `publishedEnvironments.test`.

The S3 payload prefix must contain:

```text
sites/{domain}/versions/{versionId}/
  {domain}/site-config.json
  {domain}/components.json
  {domain}/variables.json
  {domain}/angora-combos.json
  {domain}/i18n/{lang}.json
  {domain}/{pageId}/page-config.json
  {domain}/{pageId}/components.json
  {domain}/{pageId}/variables.json
  {domain}/{pageId}/angora-combos.json
  {domain}/{pageId}/i18n/{lang}.json
```

Shared domain-level files are optional. When they exist, the Lambda merges them first and then applies page-level overrides.

### ZooBeriah Systems blog

The ZooBeriah Systems draft uses the published Zoositioweb catalog on `/blog`
and reads individual articles on `/blog/:categorySlug/:articleSlug`. Runtime
Read resolves the source through the Zoositioweb published pointer in the same
environment. It accepts only the matching ZooBeriah domain and the authorized
`zoosite-main` hub. Both deliveries point to the site's article URL selected at
publication. Without a valid selection, the Blog Builder SEO and welcome articles
default to ZooBeriah Systems by article ID. Other articles default to Zoositioweb.
The copy on the secondary site sends a noindex directive. Published article
restrictions remain in effect. The Zoositioweb administrator and ZooBlog CLI
manage the source articles.


## THN production promotion and reviewed activation

THN source promotion is separate from activation. The repository-scoped production
selection has exactly `schemaVersion`, `mode`, `sourceSha`, `sourceTree`,
`targetBaseSha`, and `mergeTree`; mode is `thn-source-only` and schema version is 1.
The verifier checks the current source branch, both native merge parents, event
before/after SHA, source tree and native merge tree. An absent, malformed or stale
production selector fails before credentials. A selected promotion runs mandatory
validation and omits AWS. Main-only source changes remain in the merged tree.

The TEST selector suppresses AWS only for the exact reviewed THN promotion. With
no TEST selector, the established automatic TEST merge/provenance path remains.
A present invalid TEST selector fails. Production never uses that fallback.

Manual activation requires the protected branch and a separate repository-scoped
selection with exactly `schemaVersion: 1`, `mode: thn-reviewed-activation`, `sha`,
`tree`, and `workflowSha256` (LF-normalized workflow bytes). This selection only
binds source and operation; it does not approve AWS changes. `review` retains a
native change set and reports its ARN and full inventory digest. `execute` must
consume that same ARN and explicitly approved digest, with a fresh baseline and
original/processed templates; it does not repackage or create another change set.

A source-only, skipped deploy or review-only successful TEST run is not release
provenance. Production requires the exact current TEST source and immutable
artifact from a successful TEST deploy plus its post-deploy verification. No TEST
account, QA writer mode or article data is copied to production.

`THN Runtime Production Release` is the only manual production activation path;
legacy production dispatch fails before credentials. It consumes the exact TEST
`runtime-read.zip` bytes and verifies both members against the selected source.
It also compares the live TEST alias ZIP before and after activation. Production
keeps its existing function/API topology; TEST-only version/alias template fields
and `AWS::LanguageExtensions` are projected away without rebuilding the ZIP.
The operator rejects an unknown transform, alias shape or nested macro before
uploading the ZIP or creating a change set. Only production Lambda code can
change. TEST may update its retained version and `live` alias. IAM, API, storage,
parameters, environment configuration and replacements are rejected.

The unprivileged job seals an allowlisted transport containing the TEST release
and the current protected operation helper. The privileged job executes only that
verified helper, without repository checkout or dependency installation. This is
an explicit operation-tool artifact trust boundary; it does not change the two
file Lambda inventory. Review uses a content-addressed S3 ZIP, requires bucket
versioning and exact account ownership, pins object VersionId and reads back the
bytes. The native digest includes operation SHA/helper hash and all resource
changes. Postflight preserves function configuration and non-version identities.

### Identical Runtime TEST packages

The manual TEST operator compares the sealed ZIP with the bytes of the published
version selected by `live`. It also verifies the alias, its physical version
resource, all published versions, full `$LATEST` and qualified configuration, and
runtime management. Only validated identity metadata (`FunctionArn`, `Version`,
`RevisionId`, `LastModified`) can differ between latest and published configuration.
Signed download URLs remain in memory; their regional Lambda storage origin,
HTTPS transport and exact package digest are checked before accepting bytes.

Before any package or preview write, the complete promoted SAM source is compared
with its previous source except `CodeUri`, including inactive condition branches.
The official pinned SAM/LanguageExtensions projection uses every actual stack
parameter and pseudo parameter. It must match the complete native template except
Code and the redundant generated version/alias reference. No pending macros,
unexpected resources, metadata, conditions, outputs or parameters are allowed.

If the package and configuration are identical, the candidate clones the actual
Processed template and replaces only the Lambda `Code` pointer with the verified
versioned package. Its inventory must contain exactly one non-replacing Function
Code modification. Every alias/version resource and physical identity is retained;
no redundant version is published. A different package uses the existing SAM
version/alias path after the same source/projection checks.

A native Code-only Original template no longer contains SAM source. Subsequent
manual TEST releases recover it from the immutable Git revision in the canonical
Code pointer, verify the Git blob and the closed release builder grammar, and
require a successful protected TEST execution with its immutable-alias postcheck.
Review-only runs are insufficient. This reference is sealed into the reviewed
baseline and checked again before mutation. Postflight reads actual AWS state
without requiring the still-running workflow to have already completed.

Manual TEST projection installs SAM CLI `1.163.0` and translator `1.111.0` in an
isolated operation runtime before AWS credentials. Its job requires Actions read
access for previous execution provenance. This changes operation tooling only;
the Lambda package still contains exactly the same two runtime files. Production
retains its existing topology and separate reviewed activation path.

AWS automatic runtime management may apply a Python patch during a Code update.
TEST and production postflight permit only a `RuntimeVersionArn` transition with
the same verified `Auto` or `FunctionUpdate` management mode, `python3.13` runtime,
ZIP package and architecture. Every other function setting, native identity,
template and code digest remains checked; manual management, malformed runtime
metadata and unrelated configuration changes are rejected. The identical-package
TEST path additionally preserves the complete qualified configuration, published
version list and `live` alias binding, so a change to those bindings still stops
promotion. The historical [identical-package release specification](docs/superpowers/specs/2026-09-28-runtime-identical-package-release.md)
records the original stricter TEST policy before this narrowly bounded update.

The TEST deployment role must be able to read the exact `live` alias with
`lambda:GetFunction`. The TEST verifier requests that alias, requires its returned
ARN to identify `live` and its numeric `Version` to match the initially read alias,
and verifies the complete configuration, ZIP digest and published-version list.
It rereads the complete alias after those checks; movement, revision, routing or
metadata changes reject the snapshot, even if the alias returns to the same
version. This permits a separately reviewed read policy for only the exact alias
ARN, without guessing future version numbers or granting a wildcard. Verify the
effective IAM decision and preserve all other policies and role trust. Production
verification continues to read the numeric TEST version under its separate policy.
The native release operator never changes IAM.

If CloudFormation completes but the qualified read fails, verify the live alias,
published code digest, and exact denied IAM action before starting recovery. A
failed postflight never provides production provenance. Once the exact qualified
read is authorized, request a fresh protected review. If the currently deployed
code pointer already matches, CloudFormation can return an empty change set. A
subsequent source-only promotion that preserves the runtime ZIP can use the
existing Code-pointer-only path with a new source revision. Verify that the
review changes only the code pointer and that execution preserves the live alias
and published version. A successful execution and immutable-alias check provide
the release evidence.

The dedicated THN v2 runtime maps server `ENVIRONMENT_NAME=prod|production` to
canonical `production` and `test` to `test`. It requires exact journal-owner,
`/auth-v2/runtime-config` and admin origin for that environment. Browser metadata
cannot select the deployment profile. Legacy v1 and other registered domains
retain their existing read-only behavior.

Before activation, compare actual stack parameters, processed templates, Lambda,
TEST alias/package, versioned objects, OIDC trust, deploy and execution roles,
permissions boundaries and policies with AWS CLI. Missing identity, permission or
configuration prerequisites stop activation; local unit shapes do not prove live
AWS readiness. An empty or unexpected native inventory fails closed for diagnosis.

### Retained production preview authority and expiry

The protected production operation seals fresh live MAIN/TEST source, actual deployment/execution role identity and inline-policy hashes, and the native preview CreationTime. Execute is allowed for24hours from that native timestamp and repeats the authority checks at its mutation boundary. Authority tooling is transported and hashed separately from the unchanged trusted TEST Lambda ZIP. Current production execution-role identity is preserved. Newly attached managed policies or permissions boundaries require review before this closed role profile can activate.

An expired or abandoned preview is cleaned by a separately approved operator. Capture `aws cloudformation describe-change-set --stack-name <exact-owned-production-stack> --change-set-name <reviewed-native-arn> --include-property-values`; compare the exact StackId, ChangeSetId, owned name prefix `thn-runtime-`, CreationTime, reviewed full native inventory and AVAILABLE execution state with the saved review. Then delete that same reviewed ARN using `aws cloudformation delete-change-set --stack-name <exact-owned-production-stack> --change-set-name <reviewed-native-arn>`. Record the approval, inspected inventory and deletion result privately. Production stack/resources retain their identities.
