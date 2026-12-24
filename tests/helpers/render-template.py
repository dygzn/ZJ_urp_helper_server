"""Render an offline browser fixture without starting Flask or opening its database."""
import sys
from pathlib import Path

from jinja2 import Environment, FileSystemLoader

root = Path(__file__).resolve().parents[2]
env = Environment(loader=FileSystemLoader(root / "templates"), autoescape=True)
env.globals["static_versioned"] = lambda filename: "/static/" + filename
print(env.get_template(sys.argv[1]).render(ad={"enabled": False}, member_page_enabled=True))
