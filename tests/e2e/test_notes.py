"""Browser tests for the notes editor.

These exercise the real EditorJS-backed page in Chromium, replacing the
source-text guards that only grepped the template and JavaScript.
"""

from __future__ import annotations

from playwright.sync_api import Page, expect
import pytest

pytestmark = pytest.mark.e2e

NOTES = "/tools/notes/"

#: The globals each vendored bundle defines and the editor config consumes.
EDITOR_GLOBALS = (
    "EditorJS",
    "Header",
    "List",
    "CodeTool",
    "Quote",
    "Checklist",
    "Delimiter",
)


def _open_notes(page: Page, base_url: str) -> None:
    page.goto(base_url + NOTES, wait_until="domcontentloaded")
    expect(page.locator("#btn-new-note")).to_be_visible()


def _create_note(page: Page) -> None:
    page.click("#btn-new-note")
    expect(page.locator("#note-editor")).to_be_visible()
    page.wait_for_selector("#block-editor .ce-block")


def test_a_new_note_opens_a_live_editor(
    page: Page, e2e_server: str, browser_errors: list[str]
) -> None:
    _open_notes(page, e2e_server)
    page.click("#btn-new-note")
    expect(page.locator("#note-editor")).to_be_visible()
    expect(page.locator("#block-editor .ce-block").first).to_be_visible()
    assert browser_errors == [], f"page raised errors: {browser_errors}"


def test_the_vendored_editor_globals_are_live(page: Page, e2e_server: str) -> None:
    """A re-vendor that renamed a global breaks the editor; assert it here."""
    _open_notes(page, e2e_server)
    page.wait_for_function("() => window.editorjsReady === true")
    live = page.evaluate("Object.keys(window)")
    for name in EDITOR_GLOBALS:
        assert name in live, f"global {name} is missing"
    assert page.evaluate("typeof window.WichyCustomBlocks") == "object"
    assert page.evaluate("window.editorjsMissing") == []


def test_the_new_note_appears_in_the_list(page: Page, e2e_server: str) -> None:
    _open_notes(page, e2e_server)
    assert page.locator(".note-item").count() == 0
    _create_note(page)
    expect(page.locator(".note-item").first).to_be_visible()


def test_pinning_a_note_sets_the_scratchpad(page: Page, e2e_server: str) -> None:
    _open_notes(page, e2e_server)
    _create_note(page)
    page.click("#btn-pin")
    primary = None
    for _ in range(20):
        primary = page.request.get(
            e2e_server + "/tools/notes/api/notes/scratchpad"
        ).json()
        if primary.get("primary"):
            break
        page.wait_for_timeout(100)
    assert primary and primary.get("primary"), "pinning did not set a scratchpad note"


def test_opening_a_note_enables_the_toolbar(page: Page, e2e_server: str) -> None:
    """Controls are disabled until a note is open; opening one enables them."""
    _open_notes(page, e2e_server)
    export = page.locator('#toolbar button[data-action="export"]')
    expect(export).to_be_disabled()
    _create_note(page)
    for action in ("export", "pin", "delete"):
        expect(page.locator(f'#toolbar button[data-action="{action}"]')).to_be_enabled()
    # A block-format note cannot be converted -- that is only for legacy markdown.
    expect(page.locator('#toolbar button[data-action="convert"]')).to_be_disabled()


def test_the_page_offers_its_review_and_history_surfaces(
    page: Page, e2e_server: str
) -> None:
    """The toolbar surfaces the notes feature needs are present on the served page."""
    _open_notes(page, e2e_server)
    expect(page.locator("#btn-proposals")).to_be_visible()
    expect(page.locator('#toolbar button[data-action="history"]')).to_be_visible()
    for selector in (
        "#conflict-banner",
        "#convert-modal",
        "#compare-modal",
        "#history-modal",
    ):
        expect(page.locator(selector)).to_be_attached()
        expect(page.locator(selector)).to_be_hidden()


def test_sidebar_renders_hostile_titles_inert(page: Page, e2e_server: str) -> None:
    """A note title with markup must render as literal text, not as HTML."""
    hostile = '<img src=x onerror="window.__pwned=1">'
    response = page.request.post(
        e2e_server + "/tools/notes/api/notes", data={"title": hostile}
    )
    assert response.ok, response.text()

    _open_notes(page, e2e_server)
    row = page.locator(".note-item").first
    expect(row).to_contain_text(hostile)
    assert page.locator(".note-item img").count() == 0
    assert page.evaluate("window.__pwned") is None


def _open_proposal(page: Page, base_url: str, note: dict) -> None:
    _open_notes(page, base_url)
    page.locator(f'.note-item[data-slug="{note["slug"]}"]').click()
    expect(page.locator("#btn-proposals")).to_be_enabled()
    page.click("#btn-proposals")
    expect(page.locator("#proposal-sheet")).to_be_visible()
    expect(page.locator(f'[data-proposal-id="{note["proposal_id"]}"]')).to_be_visible()


def test_proposal_review_shows_note_scope_diff_context_and_accessible_help(
    page: Page, e2e_server: str, proposal_note, browser_errors: list[str]
) -> None:
    note = proposal_note("Accessibility review")
    _open_proposal(page, e2e_server, note)

    dialog = page.locator("#proposal-sheet")
    expect(dialog).to_have_attribute("aria-modal", "true")
    expect(dialog).to_have_attribute("aria-describedby", "proposal-help")
    expect(page.locator("#proposal-title")).to_contain_text("Accessibility review")
    expect(page.locator("#proposal-help")).to_contain_text("Nothing is applied")
    item = page.locator(f'[data-proposal-id="{note["proposal_id"]}"]')
    expect(item.locator(".proposal-label").filter(has_text="Old")).to_be_visible()
    expect(item.locator(".proposal-label").filter(has_text="Proposed")).to_be_visible()
    old_section = item.locator(".proposal-section").filter(
        has=page.locator(".proposal-label", has_text="Old")
    )
    proposed_section = item.locator(".proposal-section").filter(
        has=page.locator(".proposal-label", has_text="Proposed")
    )
    expect(old_section.locator(".proposal-excerpt").first).to_contain_text("old text")
    expect(proposed_section.locator(".proposal-excerpt").first).to_contain_text(
        "proposed text"
    )
    expect(item.locator(".proposal-section").last).to_contain_text("Neighbor")
    expect(page.locator("#proposal-close")).to_be_focused()

    page.keyboard.press("Shift+Tab")
    expect(item.locator('[data-action="reject"]')).to_be_focused()
    page.keyboard.press("Tab")
    expect(page.locator("#proposal-close")).to_be_focused()
    page.keyboard.press("Escape")
    expect(dialog).to_be_hidden()
    expect(page.locator("#btn-proposals")).to_be_focused()
    assert browser_errors == []


def test_proposal_refresh_reuses_row_focus_and_expander(
    page: Page, e2e_server: str, proposal_note, browser_errors: list[str]
) -> None:
    note = proposal_note()
    _open_proposal(page, e2e_server, note)
    item = page.locator(f'[data-proposal-id="{note["proposal_id"]}"]')
    item.evaluate(
        "node => { node.querySelector('.proposal-expander').open = true; "
        "window.__proposalRow = node; }"
    )
    item.locator('[data-action="accept"]').focus()
    page.wait_for_timeout(3400)

    assert item.evaluate("node => node === window.__proposalRow")
    expect(item.locator(".proposal-expander").first).to_have_attribute("open", "")
    expect(item.locator('[data-action="accept"]')).to_be_focused()
    expect(page.locator("#proposal-announcer")).to_have_text("")
    assert browser_errors == []


def test_conflicted_proposal_can_be_dismissed_with_real_outcome(
    page: Page, e2e_server: str, proposal_note, browser_errors: list[str]
) -> None:
    from wichy.tools.notes.blocks import load_document, save_document

    note = proposal_note()
    document = load_document(note["slug"])
    document.get_block("blk-a").data["text"] = "user changed it"
    save_document(document)

    _open_proposal(page, e2e_server, note)
    item = page.locator(f'[data-proposal-id="{note["proposal_id"]}"]')
    expect(item.locator(".proposal-conflict")).to_contain_text("target_changed")
    expect(item.locator(".proposal-label").filter(has_text="Current")).to_be_visible()
    expect(item.locator('[data-action="accept"]')).to_have_count(0)
    item.locator('[data-action="reject"]').click()
    expect(page.locator("#proposal-status")).to_contain_text("Dismissed:")
    expect(page.locator("#proposal-empty")).to_be_visible()
    assert browser_errors == []


@pytest.mark.parametrize("outcome", ["success", "failure"])
def test_proposal_action_serializes_and_restores_controls(
    page: Page,
    e2e_server: str,
    proposal_note,
    browser_errors: list[str],
    outcome: str,
) -> None:
    from wichy.tools.notes.agent_tools import _propose_or_none
    from wichy.tools.notes.models import Proposal

    note = proposal_note()
    extra = Proposal(
        id="proposal-extra",
        kind="write",
        block_id="blk-b",
        payload={"text": "other text"},
    )
    assert _propose_or_none(note["slug"], extra) is not None

    _open_proposal(page, e2e_server, note)
    item = page.locator(f'[data-proposal-id="{note["proposal_id"]}"]')
    other = page.locator('[data-proposal-id="proposal-extra"]')

    actions: list[str] = []
    page.on(
        "request",
        lambda request: (
            actions.append(request.url)
            if "/proposals/" in request.url and request.method == "POST"
            else None
        ),
    )
    held: list = []
    page.route(
        f"**/tools/notes/api/notes/{note['slug']}/proposals/*/accept",
        lambda route: held.append(route),
    )

    item.locator('[data-action="accept"]').click()
    for _ in range(50):
        if held:
            break
        page.wait_for_timeout(100)
    assert held, "the accept request never reached the held route"
    expect(item.locator('[data-action="accept"]')).to_be_disabled()
    expect(item.locator('[data-action="reject"]')).to_be_disabled()
    expect(other.locator('[data-action="reject"]')).to_be_disabled()
    expect(page.locator("#proposal-close")).to_be_enabled()

    page.evaluate(
        """([first, second]) => {
            const a = document.querySelector(
                `[data-proposal-id="${first}"] [data-action="accept"]`
            );
            const b = document.querySelector(
                `[data-proposal-id="${second}"] [data-action="reject"]`
            );
            a.disabled = false;
            b.disabled = false;
            a.click();
            b.click();
        }""",
        [note["proposal_id"], "proposal-extra"],
    )
    page.wait_for_timeout(400)
    assert len(actions) == 1, actions

    if outcome == "success":
        held[0].continue_()
        expect(page.locator("#proposal-status")).to_contain_text("Accepted:")
        expect(item).to_have_count(0)
        expect(other.locator('[data-action="reject"]')).to_be_enabled()
    else:
        held[0].fulfill(
            status=500,
            content_type="application/json",
            body='{"error":"Could not accept the change"}',
        )
        expect(page.locator("#proposal-status")).to_contain_text(
            "Could not accept the change"
        )
        expect(item.locator('[data-action="accept"]')).to_be_enabled()
        expect(item.locator('[data-action="reject"]')).to_be_enabled()
        expect(other.locator('[data-action="reject"]')).to_be_enabled()
    expect(page.locator("#proposal-close")).to_be_enabled()
    expect(page.locator("#proposal-sheet")).to_be_visible()
    assert len(actions) == 1, actions
    assert browser_errors == []


def test_proposal_storage_error_is_explicit_not_an_empty_list(
    page: Page, e2e_server: str, proposal_note, browser_errors: list[str]
) -> None:
    note = proposal_note()
    _open_notes(page, e2e_server)
    page.locator(f'.note-item[data-slug="{note["slug"]}"]').click()
    expect(page.locator("#btn-proposals")).to_be_enabled()
    page.route(
        f"**/tools/notes/api/notes/{note['slug']}/proposals",
        lambda route: route.fulfill(
            status=500,
            content_type="application/json",
            body='{"error":"Proposal storage is unavailable"}',
        ),
    )
    page.click("#btn-proposals")
    expect(page.locator("#proposal-status")).to_contain_text(
        "Proposal storage is unavailable"
    )
    expect(page.locator("#proposal-empty")).to_be_hidden()
    assert browser_errors == []


def test_proposal_duplicate_reject_click_sends_one_request_then_recovers(
    page: Page, e2e_server: str, proposal_note, browser_errors: list[str]
) -> None:
    """A held reject must absorb a duplicate real click and recover on success."""
    note = proposal_note()
    _open_proposal(page, e2e_server, note)
    item = page.locator(f'[data-proposal-id="{note["proposal_id"]}"]')

    actions: list[str] = []
    page.on(
        "request",
        lambda request: (
            actions.append(request.url)
            if "/proposals/" in request.url and request.method == "POST"
            else None
        ),
    )
    held: list = []
    page.route(
        f"**/tools/notes/api/notes/{note['slug']}/proposals/*/reject",
        lambda route: held.append(route),
    )

    reject = item.locator('[data-action="reject"]')
    # Dispatch a real click twice in the same task before the response settles.
    page.evaluate(
        """id => {
            const button = document.querySelector(
                `[data-proposal-id="${id}"] [data-action="reject"]`
            );
            button.click();
            button.click();
        }""",
        note["proposal_id"],
    )
    for _ in range(50):
        if held:
            break
        page.wait_for_timeout(100)
    assert held, "the reject request never reached the held route"
    expect(reject).to_be_disabled()
    expect(page.locator("#proposal-close")).to_be_enabled()

    # A third real click while pending must not queue another request.
    page.evaluate(
        """id => {
            document
                .querySelector(
                    `[data-proposal-id="${id}"] [data-action="reject"]`
                )
                .click();
        }""",
        note["proposal_id"],
    )
    page.wait_for_timeout(300)
    assert len(actions) == 1, actions

    held[0].continue_()
    expect(page.locator("#proposal-status")).to_contain_text("Rejected:")
    expect(item).to_have_count(0)
    expect(page.locator("#proposal-close")).to_be_enabled()
    assert len(actions) == 1, actions
    assert browser_errors == []


def test_proposal_failed_action_recovers_controls_for_real_clicks(
    page: Page, e2e_server: str, proposal_note, browser_errors: list[str]
) -> None:
    """A failed accept must restore controls so a real retry can succeed."""
    note = proposal_note()
    _open_proposal(page, e2e_server, note)
    item = page.locator(f'[data-proposal-id="{note["proposal_id"]}"]')
    accept = item.locator('[data-action="accept"]')
    reject = item.locator('[data-action="reject"]')

    outcome: list[str] = ["fail"]
    def _handle(route) -> None:
        if outcome[0] == "fail":
            route.fulfill(
                status=500,
                content_type="application/json",
                body='{"error":"Could not accept the change"}',
            )
        else:
            route.continue_()

    page.route(
        f"**/tools/notes/api/notes/{note['slug']}/proposals/*/accept",
        _handle,
    )

    accept.click()
    expect(page.locator("#proposal-status")).to_contain_text(
        "Could not accept the change"
    )
    expect(accept).to_be_enabled()
    expect(reject).to_be_enabled()

    # The restored controls accept a genuine browser click and the retry works.
    outcome[0] = "succeed"
    accept.click()
    expect(page.locator("#proposal-status")).to_contain_text("Accepted:")
    expect(item).to_have_count(0)
    assert browser_errors == []


def test_note_switch_and_delete_close_proposal_review(
    page: Page, e2e_server: str, proposal_note, browser_errors: list[str]
) -> None:
    first = proposal_note("First review")
    second = proposal_note("Second review")
    _open_proposal(page, e2e_server, first)
    page.evaluate(
        """
        slug => {
            document.dispatchEvent(
                new CustomEvent("wichy:note-closed", {
                    detail: {slug: "first-review"}
                })
            );
            document.dispatchEvent(
                new CustomEvent("wichy:note-opened", {
                    detail: {slug, title: "Second review"}
                })
            );
        }
        """,
        second["slug"],
    )
    expect(page.locator("#proposal-sheet")).to_be_hidden()

    page.click("#btn-proposals")
    expect(page.locator("#proposal-sheet")).to_be_visible()
    page.once("dialog", lambda dialog: dialog.accept())
    page.locator(f'.note-item[data-slug="{second["slug"]}"]').evaluate(
        "node => node.click()"
    )
    page.locator("#btn-delete").evaluate("node => node.click()")
    expect(page.locator("#proposal-sheet")).to_be_hidden()
    assert browser_errors == []


def test_proposal_review_mobile_has_no_horizontal_overflow(
    page: Page, e2e_server: str, proposal_note, browser_errors: list[str]
) -> None:
    page.set_viewport_size({"width": 375, "height": 740})
    note = proposal_note("Mobile review")
    page.goto(e2e_server + NOTES, wait_until="domcontentloaded")
    page.click("#btn-drawer")
    page.locator(f'.note-item[data-slug="{note["slug"]}"]').click()
    expect(page.locator("#btn-proposals")).to_be_enabled()
    page.click("#btn-proposals")
    assert page.evaluate(
        "document.documentElement.scrollWidth <= document.documentElement.clientWidth"
    )
    for action in ("accept", "reject"):
        box = page.locator(f'[data-action="{action}"]').bounding_box()
        assert box is not None and box["height"] >= 44


@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        ("insert", "inserted text"),
        ("delete", "old text"),
        ("move", "Move block"),
        ("change_type", "header"),
    ],
)
def test_each_proposal_kind_has_a_readable_review(
    page: Page,
    e2e_server: str,
    proposal_note,
    kind: str,
    expected: str,
    browser_errors: list[str],
) -> None:
    note = proposal_note(kind=kind)
    _open_proposal(page, e2e_server, note)
    item = page.locator(f'[data-proposal-id="{note["proposal_id"]}"]')
    expect(item).to_contain_text(expected)
    expect(item.locator(".proposal-section").first).to_be_visible()
    expect(item.locator(".proposal-expander").first).to_be_visible()
    assert browser_errors == []
    assert browser_errors == []


def test_dirty_title_switch_saves_the_original_note_only(
    page: Page, e2e_server: str, proposal_note, browser_errors: list[str]
) -> None:
    first = proposal_note("First title")
    second = proposal_note("Second title")
    _open_proposal(page, e2e_server, first)
    page.keyboard.press("Escape")
    page.locator("#note-title").fill("Renamed first")
    page.locator(f'.note-item[data-slug="{second["slug"]}"]').click()
    expect(page.locator("#note-title")).to_have_text("Second title")
    first_body = page.request.get(
        f"{e2e_server}/tools/notes/api/notes/renamed-first"
    ).json()
    second_body = page.request.get(
        f"{e2e_server}/tools/notes/api/notes/{second['slug']}"
    ).json()
    assert first_body["meta"]["title"] == "Renamed first"
    assert second_body["meta"]["title"] == "Second title"
    assert browser_errors == []


def test_same_note_selection_preserves_editor_and_dirty_text(
    page: Page, e2e_server: str, proposal_note, browser_errors: list[str]
) -> None:
    note = proposal_note()
    _open_notes(page, e2e_server)
    page.locator(f'.note-item[data-slug="{note["slug"]}"]').click()
    editable = page.locator("#block-editor [contenteditable]").first
    expect(editable).to_be_visible()
    editable.evaluate(
        "node => { window.__editorNode = node; node.textContent = 'unsaved'; }"
    )
    page.locator(f'.note-item[data-slug="{note["slug"]}"]').click()
    assert editable.evaluate("node => node === window.__editorNode")
    expect(editable).to_have_text("unsaved")
    assert browser_errors == []


def test_title_save_updates_proposal_heading_and_active_row(
    page: Page, e2e_server: str, proposal_note, browser_errors: list[str]
) -> None:
    note = proposal_note("1 Starting title")
    _open_proposal(page, e2e_server, note)
    page.keyboard.press("Escape")
    page.locator("#note-title").fill("1 Renamed title")
    page.locator("#note-title").evaluate("node => node.blur()")
    expect(page.locator("#note-title")).to_have_text("1 Renamed title")
    page.wait_for_function(
        "() => !document.querySelector('#editor-header').dataset.saving || "
        "document.querySelector('#editor-header').dataset.saving === 'false'"
    )
    page.click("#btn-proposals")
    expect(page.locator("#proposal-title")).to_contain_text("1 Renamed title")
    expect(page.locator('.note-item[data-slug="1-renamed-title"]')).to_have_class(
        "note-item active"
    )
    assert browser_errors == []


def test_note_close_stops_deleted_note_change_polling(
    page: Page, e2e_server: str, proposal_note, browser_errors: list[str]
) -> None:
    note = proposal_note()
    _open_proposal(page, e2e_server, note)
    requests = []
    page.on(
        "request",
        lambda request: (
            requests.append(request.url)
            if "/api/changes/pending" in request.url
            else None
        ),
    )
    page.keyboard.press("Escape")
    page.once("dialog", lambda dialog: dialog.accept())
    page.click("#btn-delete")
    expect(page.locator("#no-note-selected")).to_be_visible()
    count = len(requests)
    page.wait_for_timeout(2400)
    assert len(requests) == count
    assert browser_errors == []


def test_first_proposal_load_failure_keeps_review_action_and_error_visible(
    page: Page, e2e_server: str, proposal_note, browser_errors: list[str]
) -> None:
    note = proposal_note()
    page.route(
        f"**/tools/notes/api/notes/{note['slug']}/proposals",
        lambda route: route.fulfill(
            status=500,
            content_type="application/json",
            body='{"error":"Stored proposals cannot be read"}',
        ),
    )
    _open_notes(page, e2e_server)
    page.locator(f'.note-item[data-slug="{note["slug"]}"]').click()
    expect(page.locator("#btn-proposals")).to_be_enabled()
    expect(page.locator("#btn-proposals")).to_contain_text("error")
    page.click("#btn-proposals")
    expect(page.locator("#proposal-status")).to_contain_text(
        "Stored proposals cannot be read"
    )
    expect(page.locator("#proposal-status")).not_to_have_attribute(
        "aria-live", "polite"
    )
    expect(page.locator("#proposal-announcer")).to_have_attribute("aria-live", "polite")
    assert browser_errors == []


def test_title_save_does_not_rebuild_block_editor(
    page: Page, e2e_server: str, proposal_note, browser_errors: list[str]
) -> None:
    note = proposal_note("1 Starting title")
    _open_notes(page, e2e_server)
    page.locator(f'.note-item[data-slug="{note["slug"]}"]').click()
    editable = page.locator("#block-editor [contenteditable]").first
    editable.evaluate(
        "node => { window.__titleEditor = node; node.textContent = 'draft'; }"
    )
    page.locator("#note-title").evaluate("node => node.blur()")
    page.wait_for_timeout(300)
    assert editable.evaluate("node => node === window.__titleEditor")
    expect(editable).to_have_text("draft")
    assert browser_errors == []


def test_note_switch_restarts_change_polling(
    page: Page, e2e_server: str, proposal_note, browser_errors: list[str]
) -> None:
    first = proposal_note("Poll first")
    second = proposal_note("Poll second")
    _open_notes(page, e2e_server)
    page.locator(f'.note-item[data-slug="{first["slug"]}"]').click()
    requests = []
    page.on(
        "request",
        lambda request: (
            requests.append(request.url)
            if "/api/changes/pending" in request.url
            else None
        ),
    )
    page.locator(f'.note-item[data-slug="{second["slug"]}"]').click()
    page.wait_for_timeout(2400)
    assert any(f"slug={second['slug']}" in url for url in requests)
    assert browser_errors == []


def test_sidebar_conversion_reattaches_a_live_block_editor(
    page: Page, e2e_server: str, browser_errors: list[str]
) -> None:
    from wichy.tools.notes.blocks import legacy_path

    legacy_path("convert-live").write_text(
        "---\ntitle: Convert live\n---\nBody\n", encoding="utf-8"
    )
    _open_notes(page, e2e_server)
    page.locator('.note-item[data-slug="convert-live"]').click()
    expect(page.locator("#convert-hint")).to_be_visible()
    page.locator('[data-convert-slug="convert-live"]').click()
    expect(page.locator("#block-editor .ce-block")).to_be_visible()
    expect(page.locator("#block-editor [contenteditable]").first).to_be_editable()
    assert browser_errors == []


def _dirty_response(page: Page, slug: str, request_id: str) -> dict:
    """Ask the block editor for a slug's dirty state and return the reply detail."""
    return page.evaluate(
        """({ slug, requestId }) => {
            let reply = null;
            const listener = (event) => { reply = event.detail; };
            document.addEventListener("wichy:editor-dirty-response", listener);
            document.dispatchEvent(
                new CustomEvent("wichy:editor-dirty-request", {
                    detail: { requestId, slug },
                })
            );
            document.removeEventListener("wichy:editor-dirty-response", listener);
            return reply;
        }""",
        {"slug": slug, "requestId": request_id},
    )


def test_editor_dirty_responder_reports_clean_target_without_touching_content(
    page: Page, e2e_server: str, proposal_note, browser_errors: list[str]
) -> None:
    note = proposal_note()
    _open_notes(page, e2e_server)
    page.locator(f'.note-item[data-slug="{note["slug"]}"]').click()
    editable = page.locator("#block-editor [contenteditable]").first
    expect(editable).to_be_visible()
    before = editable.inner_text()

    reply = _dirty_response(page, note["slug"], "req-clean")
    assert reply == {
        "requestId": "req-clean",
        "slug": note["slug"],
        "dirty": False,
        "hasEditor": True,
    }
    # The responder reads no content and writes none: the editor is unchanged.
    expect(editable).to_have_text(before)

    assert browser_errors == []


def test_editor_dirty_responder_reports_dirty_target_and_ignores_other_slugs(
    page: Page, e2e_server: str, proposal_note, browser_errors: list[str]
) -> None:
    note = proposal_note()
    other = proposal_note("Another note")
    _open_notes(page, e2e_server)
    page.locator(f'.note-item[data-slug="{note["slug"]}"]').click()
    editable = page.locator("#block-editor [contenteditable]").first
    expect(editable).to_be_visible()
    typed_text = editable.inner_text() + " typed-by-user"
    # The editor's onChange lands after the keystrokes, so poll for the dirty
    # set before the autosave clears it; never read once and hope.
    editable.click()
    page.keyboard.press("End")
    page.keyboard.type(" typed-by-user")
    reply = page.wait_for_function(
        """({ slug }) => {
            let reply = null;
            const listener = (event) => { reply = event.detail; };
            document.addEventListener("wichy:editor-dirty-response", listener);
            document.dispatchEvent(
                new CustomEvent("wichy:editor-dirty-request", {
                    detail: { requestId: "req-dirty", slug },
                })
            );
            document.removeEventListener("wichy:editor-dirty-response", listener);
            return reply && reply.dirty ? reply : null;
        }""",
        arg={"slug": note["slug"]},
        timeout=5000,
    ).json_value()
    assert reply == {
        "requestId": "req-dirty",
        "slug": note["slug"],
        "dirty": True,
        "hasEditor": True,
    }
    # The reply exposed no content; the typed text is still in the editor.
    expect(editable).to_have_text(typed_text)

    # A request naming a different note must not borrow this editor's dirty state.
    stale = _dirty_response(page, other["slug"], "req-stale")
    assert stale == {
        "requestId": "req-stale",
        "slug": other["slug"],
        "dirty": False,
        "hasEditor": False,
    }
    expect(editable).to_have_text(typed_text)

    assert browser_errors == []


def test_dirty_accept_safeguard_keeps_pending_and_restores_controls(
    page: Page, e2e_server: str, proposal_note, browser_errors: list[str]
) -> None:
    """Unsaved editor work blocks accept: no POST, note unchanged, controls usable."""
    note = proposal_note()
    _open_notes(page, e2e_server)
    page.locator(f'.note-item[data-slug="{note["slug"]}"]').click()
    editable = page.locator("#block-editor [contenteditable]").first
    expect(editable).to_be_visible()
    original = editable.inner_text()
    editable.click()
    page.keyboard.press("End")
    page.keyboard.type(" typed-by-user")
    typed = original + " typed-by-user"
    page.wait_for_function(
        """({ slug }) => {
            let reply = null;
            const listener = (event) => { reply = event.detail; };
            document.addEventListener("wichy:editor-dirty-response", listener);
            document.dispatchEvent(
                new CustomEvent("wichy:editor-dirty-request", {
                    detail: { requestId: "req-dirty-accept", slug },
                })
            );
            document.removeEventListener("wichy:editor-dirty-response", listener);
            return reply && reply.dirty ? reply : null;
        }""",
        arg={"slug": note["slug"]},
        timeout=5000,
    )

    accepts: list[str] = []
    page.on(
        "request",
        lambda request: (
            accepts.append(request.url)
            if "/proposals/" in request.url
            and request.url.endswith("/accept")
            and request.method == "POST"
            else None
        ),
    )
    page.click("#btn-proposals")
    expect(page.locator("#proposal-sheet")).to_be_visible()
    item = page.locator(f'[data-proposal-id="{note["proposal_id"]}"]')
    expect(item).to_be_visible()
    accept = item.locator('[data-action="accept"]')
    accept.click()

    expect(page.locator("#proposal-status")).to_contain_text(
        "Finish and save your unsaved edits"
    )
    expect(item).to_be_visible()
    expect(accept).to_be_enabled()
    expect(item.locator('[data-action="reject"]')).to_be_enabled()
    expect(page.locator("#proposal-close")).to_be_enabled()
    assert accepts == [], accepts
    expect(editable).to_have_text(typed)

    loaded = page.request.get(
        f"{e2e_server}/tools/notes/api/notes/{note['slug']}"
    ).json()
    texts = [block["data"].get("text") for block in loaded["blocks"]]
    assert "proposed text" not in texts
    assert original in texts
    assert browser_errors == []


def test_clean_accept_syncs_editor_and_next_save_uses_accepted_version(
    page: Page, e2e_server: str, proposal_note, browser_errors: list[str]
) -> None:
    """An accepted change lands in the same editor, whose next save is not stale."""
    note = proposal_note()
    _open_notes(page, e2e_server)
    page.locator(f'.note-item[data-slug="{note["slug"]}"]').click()
    editable = page.locator("#block-editor [contenteditable]").first
    expect(editable).to_be_visible()
    # The identity check is on the Editor.js root, not an individual block:
    # applyOneOp legitimately re-renders a block's DOM in place, so the
    # contenteditable may be replaced while the editor itself is not.
    editor_root = page.locator("#block-editor .codex-editor").first
    expect(editor_root).to_be_visible()
    editor_root.evaluate("node => { window.__acceptedNode = node; }")

    page.click("#btn-proposals")
    expect(page.locator("#proposal-sheet")).to_be_visible()
    item = page.locator(f'[data-proposal-id="{note["proposal_id"]}"]')
    expect(item).to_be_visible()

    accept_url = (
        f"**/tools/notes/api/notes/{note['slug']}/proposals/"
        f"{note['proposal_id']}/accept"
    )
    with page.expect_response(accept_url) as accept_info:
        item.locator('[data-action="accept"]').click()
    accepted_version = accept_info.value.json()["version"]
    assert isinstance(accepted_version, int)

    expect(editable).to_contain_text("proposed text")
    expect(page.locator("#proposal-status")).to_contain_text("Accepted:")
    expect(item).to_have_count(0)
    expect(page.locator("#proposal-close")).to_be_enabled()
    assert editor_root.evaluate("node => node === window.__acceptedNode")
    page.locator("#proposal-close").click()
    expect(page.locator("#proposal-sheet")).to_be_hidden()

    second = page.locator("#block-editor [contenteditable]").nth(1)
    expect(second).to_be_visible()
    second.click()
    page.keyboard.press("End")
    with page.expect_response(
        lambda response: response.url.endswith(f"/api/notes/{note['slug']}")
        and response.request.method == "PUT"
    ) as put_info:
        page.keyboard.type(" and later")
    put_version = put_info.value.request.post_data_json["version"]
    assert put_info.value.status == 200
    assert put_version == accepted_version
    assert browser_errors == []
