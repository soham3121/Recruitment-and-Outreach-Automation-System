"""Registry and extension hooks for client-specific resume customizers."""

from __future__ import annotations

import importlib
from typing import Any, Protocol


class ClientCustomizerHook(Protocol):
    """Protocol for client-specific resume customization plugins."""

    def customize_document(
        self,
        source_path: Any,
        job_description: str,
        candidate_profile: dict[str, Any],
        ai_client: Any,
        scratch_dir: Any,
        convert_pdf: bool = True,
    ) -> Any:
        """Customize a candidate resume using client-specific layout logic."""


def load_customizer_module(customizer_name: str) -> Any | None:
    """Dynamically load customizers.<customizer_name> if configured and available."""
    cleaned = (customizer_name or "").strip().removesuffix(".py")
    if not cleaned:
        return None
    module_path = cleaned if "." in cleaned else f"customizers.{cleaned}"
    return importlib.import_module(module_path)
