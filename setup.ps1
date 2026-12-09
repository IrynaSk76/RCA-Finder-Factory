python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -e ".[dev]" --no-cache-dir --trusted-host pypi.org --trusted-host pypi.python.org --trusted-host files.pythonhosted.org
