"""Existing GUI dependencies shared by the domain route modules.

Keep this import list aligned with ``gui.server``: route functions are rebound
into that module's namespace so legacy imports and monkeypatches keep working.
"""

# ruff: noqa: F401

from __future__ import annotations

import contextlib
import base64
import dataclasses
import json
import mimetypes
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
import wave
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, quote, unquote, urlparse

from ... import __version__ as PED_VERSION
from ... import checkpoints as checkpoints_mod
from ... import gitops
from ... import i18n
from ... import prompt_inspect as prompt_inspect_mod
from ... import artifacts as artifacts_mod
from ... import review as review_mod
from ... import prompts as prompts_mod
from ... import runner as runner_mod
from ... import safety, security, session_ctx, themes as themes_mod, workspace
from ... import update as update_mod
from ... import config as config_mod
from ...config import ConfigError
from ...local_server import LocalHTTPServer
from ...select import Matcher, is_venv_dir, suggest_context
from .. import jobs, settings_api
from .. import core as gui_core
from ..core import (REGISTRY, STATE, QueueFullError,
                    install_permission_broker, install_runner,
                    install_tee, uninstall_permission_broker,
                    uninstall_runner, uninstall_tee)

__all__ = [name for name in globals() if not name.startswith("__")]
