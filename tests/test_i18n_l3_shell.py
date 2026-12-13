"""Shell resource integration: real catalog values and legacy render entrypoints."""
import pytest

from src.services.i18n import bind_context, build_context, check_resources
from src.services.webui_render.pages import render_login_page
from src.services.webui_render.platform_pages import render_platform_page


@pytest.mark.parametrize('locale', ['zh-CN', 'en-US', 'ja-JP', 'zh-TW'])
def test_platform_shell_uses_request_resources(locale):
    ctx = build_context(locale=locale)
    with bind_context(ctx):
        page = render_platform_page(body_html='body', nav=[], page_title='title')
    assert '{{' not in page
    assert ctx.tr('shell.brand.name') in page
    assert ctx.tr('shell.skip_to_content') in page
    assert f'lang="{locale}"' in page


def test_default_catalog_and_legacy_login_have_no_placeholders():
    assert check_resources(languages=['zh-CN']) == []
    assert '{{' not in render_login_page()
