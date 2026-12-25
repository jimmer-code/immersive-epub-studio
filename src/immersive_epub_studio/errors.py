"""Domain exceptions for Immersive EPUB Studio."""

from __future__ import annotations


class StudioError(Exception):
    """Base error for user-facing EPUB, provider, license, or job failures."""


class ProtectedTokenError(StudioError):
    """Raised when translated output breaks reversible inline token integrity."""


class ProviderError(StudioError):
    """Raised when an upstream OpenAI-compatible API call fails."""


class ProviderFormatError(ProviderError):
    """Raised when a provider returns malformed or unparseable batch JSON."""


class LicenseError(StudioError):
    """Raised when a license token is invalid or a Pro-only feature is requested."""
