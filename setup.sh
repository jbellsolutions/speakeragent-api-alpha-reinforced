#!/usr/bin/env bash
# SpeakerAgent.AI API — One-command project setup
set -euo pipefail

echo "=== SpeakerAgent.AI API Setup ==="

# 1. Create virtual environment
if [ ! -d "venv" ]; then
    echo "Creating Python virtual environment..."
    python3 -m venv venv
fi

# 2. Activate and install dependencies
echo "Installing dependencies..."
source venv/bin/activate
pip install -r requirements.txt --quiet

# 3. Copy environment template if .env doesn't exist
if [ ! -f ".env" ]; then
    echo "Creating .env from .env.example..."
    cp .env.example .env
    echo ">>> IMPORTANT: Edit .env with your API keys before running"
fi

# 4. Install pre-commit hooks if pre-commit is available
if command -v pre-commit &> /dev/null; then
    echo "Installing pre-commit hooks..."
    pre-commit install
fi

# 5. Verify setup
echo ""
echo "=== Setup Complete ==="
echo "Next steps:"
echo "  1. Edit .env with your API keys (CLAUDE_API_KEY, AIRTABLE_API_KEY, etc.)"
echo "  2. Activate venv: source venv/bin/activate"
echo "  3. Run server: uvicorn src.api.dashboard_api:app --reload --port 8000"
echo "  4. Run tests: pytest tests/ -v"
echo "  5. Check health: curl http://localhost:8000/health"
