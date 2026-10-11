#!/usr/bin/env python3
"""Entry point with a fixed path, for process supervisors.

A panel that finds its servers by executable can't tell `python -m wowsite`
from any other Python program; this file's path in the command line can.
Run it with the project's virtualenv: .venv/bin/python serve.py [--config PATH]
"""

from wowsite.__main__ import main

raise SystemExit(main())
