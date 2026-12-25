"""Command-line interface for Immersive EPUB Studio (``iep-studio``)."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys

import uvicorn

from . import __version__
from .engine import load_glossary_file, translate_epub, translate_folder
from .epubfile import EpubArchive
from .errors import StudioError
from .exporter import export_epub, validate_epub
from .jobdb import JobStore
from .license import activate_license, current_license_status, remove_license_token
from .providers import PROVIDER_PRESETS, resolve_provider_config
from .web import create_app


def _add_provider_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--provider",
        default="openai",
        choices=sorted(PROVIDER_PRESETS.keys()),
        help="Built-in BYOK provider preset (default: openai).",
    )
    parser.add_argument("--base-url", default=None, help="Override OpenAI-compatible base URL.")
    parser.add_argument("--model", default=None, help="Override model ID.")
    parser.add_argument(
        "--api-key",
        default=None,
        help="API key (defaults to IEP_API_KEY, OPENAI_API_KEY, DEEPSEEK_API_KEY, OPENROUTER_API_KEY, or GEMINI_API_KEY).",
    )


def _resolve_api_key(provider: str, explicit: str | None) -> str:
    if explicit:
        return explicit
    env_order = {
        "openai": ("IEP_API_KEY", "OPENAI_API_KEY"),
        "deepseek": ("IEP_API_KEY", "DEEPSEEK_API_KEY"),
        "openrouter": ("IEP_API_KEY", "OPENROUTER_API_KEY"),
        "gemini": ("IEP_API_KEY", "GEMINI_API_KEY"),
        "ollama": ("IEP_API_KEY",),
        "custom": ("IEP_API_KEY", "OPENAI_API_KEY"),
    }.get(provider, ("IEP_API_KEY", "OPENAI_API_KEY"))
    for key_name in env_order:
        val = os.environ.get(key_name, "").strip()
        if val:
            return val
    return ""


def _print_json(data: object) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def _cmd_translate(args: argparse.Namespace) -> int:
    api_key = _resolve_api_key(args.provider, args.api_key)
    provider_config = resolve_provider_config(
        args.provider,
        base_url=args.base_url,
        model=args.model,
        api_key=api_key,
    )
    glossary_override = load_glossary_file(args.glossary) if args.glossary else None
    report = asyncio.run(
        translate_epub(
            args.input,
            output_path=args.output,
            job_dir=args.job_dir,
            provider_config=provider_config,
            target_lang=args.target_lang,
            source_lang=args.source_lang,
            mode=args.mode,
            workers=args.workers,
            batch_words=args.batch_words,
            glossary_pass=args.glossary_pass,
            glossary_override=glossary_override,
            resume=args.resume,
            allow_partial=args.allow_partial,
        )
    )
    _print_json(
        {
            "job_dir": report.job_dir,
            "output_path": report.output_path,
            "mode": report.mode,
            "target_lang": report.target_language,
            "tier": report.tier,
            "free_tier_capped": report.free_tier_capped,
            "workers_used": report.workers_used,
            "glossary_terms": report.glossary_terms,
            "chapters_done": report.chapters_done,
            "chapters_total": report.chapters_total,
            "completed_this_run": report.completed_this_run,
            "failed_this_run": report.failed_this_run,
            "paused": report.paused,
            "last_error": report.last_error,
            "counts": report.counts,
        }
    )
    return 1 if report.paused else 0


def _cmd_batch(args: argparse.Namespace) -> int:
    api_key = _resolve_api_key(args.provider, args.api_key)
    provider_config = resolve_provider_config(
        args.provider,
        base_url=args.base_url,
        model=args.model,
        api_key=api_key,
    )
    reports = asyncio.run(
        translate_folder(
            args.input_dir,
            args.output_dir,
            provider_config=provider_config,
            target_lang=args.target_lang,
            source_lang=args.source_lang,
            mode=args.mode,
            workers=args.workers,
            glossary_pass=args.glossary_pass,
            resume=args.resume,
        )
    )
    _print_json(
        [
            {
                "output_path": r.output_path,
                "chapters_done": r.chapters_done,
                "chapters_total": r.chapters_total,
                "completed_this_run": r.completed_this_run,
                "failed_this_run": r.failed_this_run,
                "paused": r.paused,
            }
            for r in reports
        ]
    )
    return 1 if any(r.paused for r in reports) else 0


def _cmd_inspect(args: argparse.Namespace) -> int:
    with EpubArchive(args.input) as book:
        errors = validate_epub(args.input)
        _print_json(
            {
                "path": os.path.abspath(args.input),
                "epub_version": book.version,
                "titles": book.titles,
                "languages": book.languages,
                "identifier": book.identifier,
                "content_chapters": len(book.content_spine_docs()),
                "has_ncx": book.ncx_path is not None,
                "has_nav": book.nav_path is not None,
                "validation_errors": errors,
            }
        )
    return 0 if not errors else 1


def _cmd_status(args: argparse.Namespace) -> int:
    with JobStore(args.job_dir, readonly=True) as job:
        _print_json(job.status_dict())
    return 0


def _cmd_export(args: argparse.Namespace) -> int:
    with JobStore(args.job_dir, readonly=True) as job:
        info = export_epub(
            job,
            args.output,
            mode=args.mode,
            allow_partial=args.allow_partial,
        )
    _print_json(info)
    return 0


def _cmd_presets(_args: argparse.Namespace) -> int:
    _print_json(
        [
            {
                "id": p.id,
                "label": p.label,
                "base_url": p.base_url,
                "default_model": p.default_model,
                "requires_api_key": p.requires_api_key,
                "notes": p.notes,
            }
            for p in PROVIDER_PRESETS.values()
        ]
    )
    return 0


def _cmd_activate(args: argparse.Namespace) -> int:
    st = activate_license(args.code, exchange_endpoint=args.endpoint, persist=True)
    _print_json(st.to_dict())
    return 0


def _cmd_deactivate(_args: argparse.Namespace) -> int:
    removed = remove_license_token()
    _print_json({"ok": True, "removed": removed})
    return 0


def _cmd_license(_args: argparse.Namespace) -> int:
    _print_json(current_license_status().to_dict())
    return 0


def _cmd_serve(args: argparse.Namespace) -> int:
    app = create_app()
    uvicorn.run(app, host=args.host, port=args.port, log_level=args.log_level)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="iep-studio",
        description="Immersive EPUB Studio — BYOK bilingual EPUB 2/3 translator.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    tr = sub.add_parser("translate", help="Translate an EPUB file (bilingual or target-only).")
    tr.add_argument("input", help="Source .epub file path.")
    tr.add_argument("-o", "--output", default=None, help="Output .epub path.")
    tr.add_argument("--job-dir", default=None, help="SQLite checkpoint directory.")
    tr.add_argument("--mode", default="bilingual", choices=("bilingual", "target-only"))
    tr.add_argument("--source-lang", default="auto", help="Source language code or 'auto'.")
    tr.add_argument("--target-lang", default="zh-CN", help="Target language code (e.g. zh-CN, ja, es, de, fr, en).")
    tr.add_argument("--workers", type=int, default=1, help="Concurrent chapters (1 on Free, up to 8 on Pro).")
    tr.add_argument("--batch-words", type=int, default=750, help="Approximate max words per API batch.")
    tr.add_argument("--glossary", default=None, help="Optional JSON glossary file path.")
    tr.add_argument("--glossary-pass", action="store_true", help="Auto-extract glossary from TOC/intro (Pro).")
    tr.add_argument("--resume", action="store_true", help="Resume from existing SQLite checkpoint.")
    tr.add_argument("--allow-partial", action="store_true", help="Allow exporting a partially completed job.")
    _add_provider_args(tr)
    tr.set_defaults(func=_cmd_translate)

    bt = sub.add_parser("batch", help="Batch-translate all EPUB files in a folder (Pro).")
    bt.add_argument("input_dir", help="Folder containing .epub files.")
    bt.add_argument("output_dir", help="Destination folder for translated EPUBs.")
    bt.add_argument("--mode", default="bilingual", choices=("bilingual", "target-only"))
    bt.add_argument("--source-lang", default="auto")
    bt.add_argument("--target-lang", default="zh-CN")
    bt.add_argument("--workers", type=int, default=4)
    bt.add_argument("--glossary-pass", action="store_true")
    bt.add_argument("--resume", action="store_true")
    _add_provider_args(bt)
    bt.set_defaults(func=_cmd_batch)

    ins = sub.add_parser("inspect", help="Inspect and validate an EPUB archive.")
    ins.add_argument("input")
    ins.set_defaults(func=_cmd_inspect)

    st = sub.add_parser("status", help="Show SQLite checkpoint status for a job.")
    st.add_argument("job_dir")
    st.set_defaults(func=_cmd_status)

    exp = sub.add_parser("export", help="Rebuild an EPUB from an existing checkpoint.")
    exp.add_argument("job_dir")
    exp.add_argument("-o", "--output", required=True)
    exp.add_argument("--mode", default=None, choices=("bilingual", "target-only"))
    exp.add_argument("--allow-partial", action="store_true")
    exp.set_defaults(func=_cmd_export)

    pr = sub.add_parser("presets", help="List built-in OpenAI-compatible provider presets.")
    pr.set_defaults(func=_cmd_presets)

    act = sub.add_parser("activate", help="Activate a Pro Lifetime license via short code or Ed25519 token.")
    act.add_argument("code", help="Short activation code or iep_pro_... offline token.")
    act.add_argument("--endpoint", default=None, help="Override license exchange endpoint URL.")
    act.set_defaults(func=_cmd_activate)

    deact = sub.add_parser("deactivate", help="Remove the locally stored Pro license token.")
    deact.set_defaults(func=_cmd_deactivate)

    lic = sub.add_parser("license", help="Show current offline license verification status.")
    lic.set_defaults(func=_cmd_license)

    srv = sub.add_parser("serve", help="Run the local FastAPI backend server for the Web UI.")
    srv.add_argument("--host", default="127.0.0.1")
    srv.add_argument("--port", type=int, default=8765)
    srv.add_argument("--log-level", default="info")
    srv.set_defaults(func=_cmd_serve)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except StudioError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130
