from __future__ import annotations

import re
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _read(relative_path: str) -> str:
    return (PROJECT_ROOT / relative_path).read_text(encoding="utf-8")


def test_readme_declares_prerequisites_and_honest_acceptance_status() -> None:
    readme = _read("README.md")

    assert "Python 3.8" in readme
    assert "AutoCAD Core Console" in readme
    assert "合成图纸" in readme
    assert "另行验证" in readme
    assert "engraved-demo.dxf" in readme



def test_docs_keep_interface_contracts_aligned() -> None:
    user_guide = _read("docs/USER_GUIDE.md")
    api_reference = _read("docs/API.md")
    technical = _read("docs/TECHNICAL.md")

    for content in (user_guide, api_reference, technical):
        assert "AutoCAD Core Console" in content
        assert "UNC" in content
    assert "--keep-debug" in user_guide
    assert "debug_dir" in user_guide
    assert "metadata.raster_path" in user_guide
    assert "keep_debug_artifacts" in api_reference
    assert '"debug_dir": null' in api_reference
    assert "download_enabled=false" in api_reference
    assert "块内笔画" in api_reference
    assert "15°" in technical
    assert "os.replace" in technical


def test_readme_local_links_resolve() -> None:
    readme = _read("README.md")
    local_targets = []
    for target in re.findall(r"\[[^\]]+\]\(([^)]+)\)", readme):
        if "://" not in target and not target.startswith("#"):
            local_targets.append(target.split("#", 1)[0])

    assert local_targets
    assert all((PROJECT_ROOT / target).exists() for target in local_targets)
