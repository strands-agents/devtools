"""AgentCore Runtime entrypoint for the workflows runtime (``python main.py``).

The code bundle (``infra/scripts/build_workflows_bundle.py``) ships ``src/`` (strandly_workflows,
pr_review_extractor and the import-light ``strandly`` package) next to its installed dependencies;
put ``src/`` on the path so those import.
"""

from __future__ import annotations

import logging
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "src"))

from strandly_workflows.app import build_app  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
app = build_app()

if __name__ == "__main__":
    app.run()
