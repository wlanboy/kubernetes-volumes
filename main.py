"""Entry point for ``uv run main.py``; the package entry point is ``kubernetes-volumes``."""
import sys

from kubernetes_volumes import main

if __name__ == "__main__":
    sys.exit(main())
