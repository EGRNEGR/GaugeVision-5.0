"""Location of local validation datasets for command-line research modules."""
import os
from pathlib import Path


def dataset_root(repo_root: Path) -> Path:
    override = os.environ.get("GV_CV_ROOT")
    if override:
        return Path(override).expanduser().resolve() / "datasets"
    workspace = repo_root.parent.parent
    base = workspace.parent if (workspace / "Shared").is_dir() else repo_root.parent
    return base / "gv_cv_validation" / "datasets"
