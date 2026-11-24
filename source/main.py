#!/usr/bin/env python3
import sys
import os

# Clean-Room: Zero bytecode generation
sys.dont_write_bytecode = True
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from app.launcher import serve, main

if __name__ == "__main__":
    serve()
