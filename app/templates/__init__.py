from datetime import datetime
from pathlib import Path

import jinja2

from config import (
    resolved_custom_templates_directory,
    resolved_subscription_templates_dir,
    subscription_statics_version,
)

from .filters import CUSTOM_FILTERS

template_directories = ["app/templates"]
custom_templates_directory = resolved_custom_templates_directory()
if custom_templates_directory:
    # User's templates have priority over default templates
    template_directories.insert(0, custom_templates_directory)
# Каталог страниц подписки — чтобы рендерить `limited.html`, а не `subscription/limited.html`.
subscription_templates_dir = resolved_subscription_templates_dir()
if subscription_templates_dir:
    template_directories.insert(0, str(subscription_templates_dir))

env = jinja2.Environment(loader=jinja2.FileSystemLoader(template_directories))
env.filters.update(CUSTOM_FILTERS)
env.globals["now"] = datetime.utcnow
# версия статики страницы подписки в адресах `?v=` — считается один раз при запуске (NPVPN-2315)
env.globals["static_v"] = subscription_statics_version()


def render_template(template: str, context: dict | None = None) -> str:
    try:
        page = env.get_template(template)
    except jinja2.TemplateNotFound:
        if template != "disabled.html":
            raise
        # Older custom folders have no disabled state. Load the complete built-in
        # page, including its index, so a custom active page cannot offer setup.
        builtin = Path(__file__).parent / "subscription"
        page = env.overlay(loader=jinja2.FileSystemLoader(builtin)).get_template(template)
    return page.render(context or {})
