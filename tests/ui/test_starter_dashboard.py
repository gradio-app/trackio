from playwright.sync_api import expect, sync_playwright

import trackio
from trackio.frontend_config import STARTER_FRONTEND_DIR

RUN_NAME = '<img src=x onerror="window.__xss_run=1">run'
METRIC_NAME = '<img src=x onerror="window.__xss_metric=1">loss'
TRACE_MESSAGE = '<img src=x onerror="window.__xss_trace=1">hello'


def test_starter_dashboard_escapes_logged_names(temp_dir):
    trackio.init(project="test_starter_escape", name=RUN_NAME)
    trackio.log(
        {
            METRIC_NAME: 0.5,
            "conversation": trackio.Trace(
                messages=[
                    {"role": "user", "content": TRACE_MESSAGE},
                    {"role": "assistant", "content": "hi"},
                ]
            ),
        }
    )
    trackio.log({METRIC_NAME: 0.4})
    trackio.finish()

    app, _, _, full_url = trackio.show(
        project="test_starter_escape",
        block_thread=False,
        open_browser=False,
        frontend_dir=STARTER_FRONTEND_DIR,
    )

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page()
            page.set_default_timeout(5000)
            page.goto(full_url)

            expect(page.locator(".run-option-text strong")).to_have_text(RUN_NAME)
            expect(
                page.locator(".metric-card h3").filter(has_text="loss")
            ).to_have_text(METRIC_NAME)
            expect(page.locator(".metric-legend-item").first).to_contain_text(RUN_NAME)
            expect(page.locator(".metric-latest").first).to_contain_text(RUN_NAME)
            expect(page.locator(".trace-summary-row .trace-request")).to_have_text(
                TRACE_MESSAGE
            )
            expect(page.locator(".trace-summary-row td").nth(2)).to_have_text(RUN_NAME)
            assert page.locator("#run-list img").count() == 0
            assert page.locator("#metrics-grid img").count() == 0
            assert page.locator("#traces-body img").count() == 0
            assert page.evaluate(
                "[window.__xss_run, window.__xss_metric, window.__xss_trace]"
            ) == [None, None, None]

            browser.close()
    finally:
        trackio.delete_project("test_starter_escape", force=True)
        app.close()
