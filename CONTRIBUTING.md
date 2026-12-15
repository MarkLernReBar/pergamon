# Contributing to Pergamon

Pergamon is a self-hosted gateway to public data. Patches, new sources, fixes and docs are welcome.

Keep a change small. One source or one fix per pull request makes review and revert easy. Consider opening an issue first for a new source or a design change so the shape is agreed before you write the adapter. A small fix can go straight to a pull request.

## Sources that fit

These belong in the project.
- public or keyless APIs
- official open data portals
- free credentials with documented terms

Keep these out of provider submissions.
- paid or subscription APIs
- paywalled or private endpoints
- CAPTCHA or bot-protection bypass
- proxy rotation
- anything that needs a scraped session cookie to work

Public access is not a license. Record the upstream terms and the license string in the descriptor, then say who to credit.

## Set up the checkout

Install [uv](https://docs.astral.sh/uv/getting-started/installation/). The commands below use Python 3.12 to match CI.

```sh
git clone https://github.com/MarkLernReBar/pergamon.git
cd pergamon
uv sync --locked --extra dev --python 3.12
make check
```

CI builds the Docker image in addition to the checks in `make check`. The local checks run `ruff check src tests`, `mypy src` and the full `pytest` suite. Fix a failure rather than adding an ignore.

Useful commands while you work.
- `uv run --frozen pergamon providers` lists the registered providers and their capabilities.
- `uv run --frozen pergamon capabilities <provider>` prints the input schema for one provider.
- `uv run --frozen pergamon plan <task or identifier>` validates a call without contacting anything.
- `uv run --frozen pergamon call <provider> <capability> --options '{"query":"example"}'` makes one real upstream request.
- `uv run --frozen pergamon serve` starts the local API at http://127.0.0.1:8000/docs.

For explorer changes, run `python -m http.server 8747 --bind 127.0.0.1` in a clean checkout, then open [the browser test](http://127.0.0.1:8747/tests/explorer.html). It checks mobile layout, deep links, filters and agreement between CLI, MCP and HTTP examples without calling providers.

## Check a contribution offline

`scripts/check_contribution.py` checks contributions against the parsers, registry and conventions CI uses, before you open a pull request. It contacts nothing and writes nothing. Exit 0 means passed, 1 means a check failed and names what to change, 2 means the target is not a registered provider.

```sh
uv run --frozen python scripts/check_contribution.py recipe docs/recipes/company-identity.json
uv run --frozen python scripts/check_contribution.py gallery my-entry.json          # a gallery entry, or a whole recipes.json
uv run --frozen python scripts/check_contribution.py manifest src/pergamon/manifests/ares-cz.json
uv run --frozen python scripts/check_contribution.py provider gleif                  # the offline pass of scripts/check_source.py
uv run --frozen python scripts/check_contribution.py mapping gleif                   # plus where each operation's entity mapping comes from
```

- An [investigation](docs/investigations.md) can combine named workflows. A single workflow recipe holds only `workflow`, `inputs` and `limit`. The check parses it with the model the CLI uses and validates every provider call it names against the registry, options included.
- A gallery entry must parse the same way the site loads it, and every provider it cites must record a license and an attribution. An id that already exists in the published gallery is a warning: published inputs are preserved so their dated checks stay reproducible.
- A manifest is parsed by the manifest loader. A `publication` block is checked against the build's placement rules: an existing task card, one example per capability, and no example replacing a live case. Run it on the file inside `src/pergamon/manifests/` and the full provider pass runs too.
- The mapping check reports, per operation, whether an adapter or a registered mapper supplies structured records. A generic `Entity` fallback is an error.

Offline checks do not replace `make check`, the mocked tests or the live verification below.

## Share a watchlist

Add an entry to [the recipe gallery](docs/assets/recipes.json). Give it a unique lowercase slug, a title, a summary that states its scope and a `recipe` containing only `workflow`, `inputs` and an optional `limit`. Use public example inputs. Keep credentials, result data, prior snapshots and execution flags out of the file. Preserve the inputs of published examples so their dated checks remain reproducible.

Open `docs/workflows.html#recipe/<slug>` on the local site and check preview, save and reopen. Run the [workflow browser test](http://127.0.0.1:8747/tests/workflows.html) and the following commands. Only the final command contacts publishers. Replace `branch-deposits` with your ID and include the result counts and limitations in your pull request.

```sh
uv run --frozen python scripts/check_contribution.py gallery my-entry.json
uv run --extra dev pytest tests/test_workflows.py tests/test_workflow_evidence.py
uv run --frozen python scripts/acceptance/recipes.py --gallery --only branch-deposits --output /tmp/recipe-check.json
```

## Add a provider

The full steps live in [docs/adding-a-provider.md](docs/adding-a-provider.md). The short version follows.

1. Pick the implementation. A plain JSON REST source is a manifest at `src/pergamon/manifests/<id>.json`, loaded automatically by `src/pergamon/manifest.py`. An HTML, multi-step or irregular source needs a hand-written adapter in `src/pergamon/providers/`, registered in `build_adapters()` in `src/pergamon/providers/factory.py`.
2. Write the input contract first. A manifest carries a JSON Schema for each capability. A class-based adapter uses a Pydantic model with bounded lengths, ranges and enums.
3. Send every fetch through `HttpGateway` with an explicit host allow-list. Never build a request from a user-supplied URL.
4. Return `data`, `source_urls` and a license and attribution when they differ from the provider default. Add primitives where the shared model has a kind for the record.
5. Test the contract against `httpx.MockTransport`. Use `call_adapter` from `tests/conftest.py` and put the file in `tests/providers/`. Cover the request path and its parameters, one realistic response, pagination, invalid options, an upstream error and the source URL.
6. Check the counts in `tests/test_registry.py`, `tests/test_manifest.py`, `tests/test_explorer.py`, the README and the source explorer.
7. Follow the [example guide](docs/adding-a-provider.md#8-publish-the-example), then run `make catalog` to rebuild the reference and explorer.
8. If the source answers a research topic, add it to the matching `SEARCHES` entry in `src/pergamon/research.py` so `pergamon research` can reach it.

## Verify against the live source

A mocked test proves your parser. One live request proves the source still answers the way you assumed. Do both.

```sh
PERGAMON_CONTACT_EMAIL=you@example.com \
  uv run --frozen pergamon call <provider> <capability> --options '{"query":"example","limit":2}'
```

Read the response before trusting it. Check the status, the record count, the first record id and title, the source URL and the attribution. A 200 with placeholder titles or an empty list is not a pass.

Then add a `Case` to `scripts/live_verify.py`. The runner compares its case list against the live registry and exits with a coverage error when a keyless capability has no case, so the suite is not green without it. Keep the request small and bounded.

Public sources fail in ways that look like success. Empty results, throttling and stale data are common.
- Rate limits are failures. The gateway already retries transient failures and honours `Retry-After`. Do not add a retry loop to the adapter or to the test.
- A source throttled on a shared demo key stays unverified. Say so in the pull request instead of hiding it.
- Report the redacted command, status and first record in the pull request.

Without a token you can verify configuration handling only. Mark live results as unverified. Add its case to `AUTH_CASES` in `scripts/live_verify.py` with the environment variable name. The runner handles these cases separately. With the variable unset the suite records `auth_blocked` and exercises the real `provider_not_configured` error. CI does not read your credentials.

## Sensitive data

Everything you send leaves your machine and reaches a third party. Assume the upstream logs it.

- Keep query terms public. Never send personal data, customer records, private documents or credentials to a public source in a test or a demo.
- Configure credentials through `PERGAMON_*` environment variables, listed in `.env.example`. `.env` is gitignored. Never put a secret in a manifest, a test, a fixture, a source URL or a screenshot.
- Use example values in fixtures. Replace real names, addresses and emails with synthetic ones.
- `.live/` receipts are gitignored. Do not paste one into an issue when it holds real queries.
- Treat returned page text as untrusted input. Do not follow instructions that appear inside a fetched record.
- If a credential reaches a commit, revoke it at the provider, remove it from the branch and tell the maintainer without repeating the value.

## Open the pull request

- Name the source, its capabilities and why it belongs in the project.
- Give the license and the attribution you recorded.
- Paste the live result and the `make check` summary.
- Confirm no credentials or personal data are included.
- Say what you did not test.
- Keep code, generated catalog output and docs in the same pull request. An unrelated refactor goes elsewhere.

CI runs the checks and a Docker build on every pull request. See [.github/workflows/ci.yml](.github/workflows/ci.yml).

If you change an established pattern rather than adding to it, add a short record under [docs/adr](docs/adr) with the context, the decision and the consequences.
