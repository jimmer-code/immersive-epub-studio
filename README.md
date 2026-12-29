# Immersive EPUB Studio

BYOK (Bring Your Own Key) bilingual EPUB 2/3 translator with reversible XML/inline-token preservation, SQLite checkpoint resume, offline Ed25519 Pro licensing, a local FastAPI backend (`iep-studio serve`), and a zero-dependency Node 24 Creem storefront API (`store/server.ts`).

## Features

- **EPUB 2 & EPUB 3 Native**: preserves images, MathML/LaTeX equations, `<code>` / `<pre>` blocks, footnotes, CSS stylesheets, OPF metadata, NCX, and EPUB 3 `nav.xhtml`.
- **Two Translation Modes**:
  - `bilingual` (default): interlinear original + styled translated block underneath (`class="iep-target"`, `lang` / `xml:lang`).
  - `target-only`: clean single-language translated EPUB.
- **Any Language Pair**: EN→ZH, EN→JA, EN→ES, EN→PT, EN→DE, EN→FR, ZH→EN, JA→EN, and more.
- **BYOK OpenAI-Compatible Presets** ($0 server AI cost): `openai`, `deepseek`, `openrouter`, `gemini`, `ollama`, and `custom`.
- **Quality & Reliability**:
  - Reversible `⟦n⟧` placeholder validation rejects dropped, duplicated, or altered tags/tokens.
  - Optional glossary/terminology extraction pass (`--glossary-pass`, Pro) or user-provided JSON glossary (`--glossary`).
  - SQLite checkpoint resume (`--resume`) commits every completed batch atomically.
  - Chapter-parallel async translation (`--workers`, capped at `1` on Free Trial, up to `8` on Pro).
- **Licensing (Offline Ed25519)**:
  - **Free Trial**: first `2` chapters / `15,000` source characters, `1` worker, no license needed.
  - **Pro Lifetime ($19 one-time)**: unlimited chapters/length, glossary extraction, up to `8` workers, and batch folder translation.
  - Token format: `iep_pro_<payload_b64>.<sig_b64>`, verified offline via `IEP_LICENSE_PUBLIC_KEY`.

## Quick Start

```bash
uv sync
uv run iep-studio presets
uv run iep-studio translate book.epub --provider deepseek --api-key "$DEEPSEEK_API_KEY" --target-lang zh-CN --mode bilingual
uv run iep-studio translate book.epub --resume --provider deepseek --api-key "$DEEPSEEK_API_KEY"
uv run iep-studio serve --host 127.0.0.1 --port 8765
```

## Web Studio

Run `uv run iep-studio serve` and open `http://127.0.0.1:8765`. Add a book, choose a provider, then select **Translate book**. Pro queues multiple books in order and supports ZIP downloads. Use **Glossary** to import a JSON mapping or a list of `{source, target, note}` entries. **Apply to queue** sends only the source and translation for new jobs. Pro extraction sends excerpts to your provider for review.

**Preview** follows chapter progress. Pause to edit a translated paragraph or request a new translation. Keep numbered markers intact. Saving a completed book rebuilds the EPUB. Resume uses the original language, output mode and glossary, with the provider selected in the current session.

Studio keeps books, checkpoints, outputs and glossary data under `~/.local/share/immersive-epub-studio/web` by default. Set `IEP_STUDIO_DATA_DIR` to choose another directory. Removing a book deletes its Studio copies. After a restart, re-enter credentials and any custom endpoint before resuming.

Token forecasts approximate prose, prompts, context and glossary overhead for eligible units. Costs use standard uncached preset rates (peak for DeepSeek). Provider-reported tokens appear when available. Discounts, retries, reasoning and separate extraction or retranslation calls can change the bill.

## Local FastAPI Backend Endpoints (`iep-studio serve`)

Static assets from `src/immersive_epub_studio/web_ui/` are served automatically when present; otherwise `GET /` returns `{ "ok": true, "service": "immersive-epub-studio-local" }`.

- `GET /api/status` → `{ version, license: { active, tier, license_id }, providers, languages }`
- `POST /api/license/activate` → `{ key }` → `{ active, tier, license_id, error? }`
- `POST /api/license/deactivate` → `{ ok: true }`
- `POST /api/jobs` (multipart `.epub` + `provider`, `base_url`, `api_key`, `model`, `target_lang`, `mode`, `workers`, `glossary`) → `{ job_id, status, chapters_total, free_tier_capped }`
- `GET /api/jobs/{job_id}` → `{ job_id, status, chapters_done, chapters_total, progress_pct, error?, free_tier_capped, download_url? }`
- `GET /api/jobs/{job_id}/download` → streams translated `.epub`

API keys are kept strictly in memory for the running translation task and are never written to SQLite, disk, or logs.

## Storefront & License Server (`store/`)

See [store/README.md](store/README.md) for Creem Checkout, webhook verification, Ed25519 key generation (`store/scripts/keygen.mjs`), and deployment details.

## Verification

```bash
uv run pytest -q
node --test store/test/store.test.ts
```

## License

MIT — see [LICENSE](LICENSE).
