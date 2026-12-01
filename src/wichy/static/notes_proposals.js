/**
 * Proposal review for the notes page.
 *
 * The agent's edits arrive as proposals: they are not part of the document until
 * the user accepts one. This module fetches them for the open note, shows a count
 * on the toolbar control, and renders a sheet where each proposal can be reviewed,
 * accepted, rejected, or (when conflicted) dismissed.
 *
 * It owns no document state: the open slug arrives on `wichy:note-opened`, the
 * closed slug on `wichy:note-closed`, and the version comes from the proposals
 * response itself, so the list and the version it posts are always the same read.
 *
 * Rendering is keyed by `proposal.id`: unchanged rows are never rebuilt, so a
 * background poll cannot steal focus or collapse an open snapshot expander.
 */
(function () {
    "use strict";

    const PREFIX = "/tools/notes";
    const POLL_MS = 3000;
    const CLAMP_LINES = 12;
    const CLAMP_CHARS = 2000;

    //: Reasons the server may report for a conflicted proposal.
    const CONFLICT_LABELS = {
        target_changed: "the target block changed",
        target_missing: "the target block is gone",
        anchor_missing: "the insertion anchor is gone",
        dependency_changed: "a dependent block changed",
        version_stale: "the note is newer than the proposal",
        proposal_invalid: "the proposal is no longer valid",
    };

    const KIND_LABELS = {
        write: "Replace text",
        insert: "Insert block",
        delete: "Delete block",
        move: "Move block",
        change_type: "Change block type",
    };

    let slug = null;
    let noteTitle = "";
    let version = null;
    let proposals = [];
    let enabled = true;
    let epoch = 0;
    let timer = null;
    let open = false;
    let lastFocus = null;
    //: True only after a successful proposals read; a failed read must not look empty.
    let loaded = false;
    //: proposal id -> { li, signature }
    const nodes = new Map();
    let lastCount = null;
    let lastConflicts = "";
    let loadError = "";
    //: True while an accept/reject/dismiss request is in flight; gates every
    //: proposal action so a second click cannot issue a duplicate request.
    let actionPending = false;

    function byId(id) {
        return document.getElementById(id);
    }

    function setSheetStatus(message, isError) {
        const node = byId("proposal-status");
        if (!node) return;
        node.textContent = message || "";
        node.classList.toggle("proposal-error", Boolean(isError));
    }

    function announce(message) {
        const node = byId("proposal-announcer");
        if (node) node.textContent = message || "";
    }

    function setHeading() {
        const node = byId("proposal-title");
        if (!node) return;
        node.textContent = noteTitle
            ? "Proposed changes: " + noteTitle
            : "Proposed changes";
    }

    function ensureHelp() {
        if (byId("proposal-help")) return;
        const panel = document.querySelector("#proposal-sheet .proposal-panel");
        const title = byId("proposal-title");
        if (!panel || !title) return;
        const help = document.createElement("p");
        help.id = "proposal-help";
        help.className = "proposal-help";
        help.textContent =
            "Review agent edits for this note. Accept applies one change; " +
            "Dismiss removes a conflicted proposal without changing the note.";
        if (title.parentNode) title.parentNode.insertBefore(help, title.nextSibling);
        else panel.prepend(help);
    }

    function updateToggle(busy) {
        const button = byId("btn-proposals-mode");
        if (!button) return;
        button.textContent = enabled ? "Proposals: On" : "Proposals: Off";
        button.setAttribute("aria-pressed", enabled ? "true" : "false");
        button.disabled = busy || !slug;
    }

    function updateCount() {
        const button = byId("btn-proposals");
        if (!button) return;
        const count = proposals.length;
        button.disabled = count === 0 && !loadError;
        button.textContent = loadError
            ? "Review Proposals (error)"
            : count
              ? "Review Proposals (" + count + ")"
              : "Review Proposals";
        button.setAttribute(
            "aria-label",
            count
                ? "Review " + count + " proposed change" + (count === 1 ? "" : "s")
                : "Review proposed changes"
        );
    }

    async function fetchJson(url, options) {
        const response = await fetch(url, options || { credentials: "same-origin" });
        let body = {};
        try {
            body = await response.json();
        } catch (error) {
            body = {};
        }
        return { ok: response.ok, status: response.status, body: body };
    }

    /**
     * Ask the open block editor whether its copy of this note has unsaved work.
     * The responder is synchronous, so the reply arrives before this returns.
     * No editor (or an editor on another note) is not dirty: accept proceeds.
     */
    function targetEditorDirty(targetSlug) {
        const requestId =
            "dirty-" + Date.now().toString(36) + "-" + Math.random().toString(36).slice(2);
        let reply = null;
        function onReply(event) {
            const detail = event.detail || {};
            if (detail.requestId === requestId && detail.slug === targetSlug) {
                reply = detail;
            }
        }
        document.addEventListener("wichy:editor-dirty-response", onReply);
        try {
            document.dispatchEvent(
                new CustomEvent("wichy:editor-dirty-request", {
                    detail: { requestId: requestId, slug: targetSlug },
                })
            );
        } finally {
            document.removeEventListener("wichy:editor-dirty-response", onReply);
        }
        if (!reply || !reply.hasEditor) return false;
        return Boolean(reply.dirty);
    }

    /**
     * Resolve once the block editor reports the accepted change is on screen.
     * The editor answers a `wichy:proposals-accepted` request with one
     * `wichy:proposal-editor-synced` event naming the same slug and request.
     */
    function waitForEditorSync(targetSlug, requestId) {
        let settle;
        const settled = new Promise(function (resolve) {
            settle = resolve;
        });
        function onSynced(event) {
            const detail = event.detail || {};
            if (detail.requestId === requestId && detail.slug === targetSlug) {
                document.removeEventListener("wichy:proposal-editor-synced", onSynced);
                settle(detail);
            }
        }
        document.addEventListener("wichy:proposal-editor-synced", onSynced);
        return settled;
    }

    function setActionPending(pending) {
        actionPending = pending;
        const list = byId("proposal-list");
        if (!list) return;
        Array.prototype.forEach.call(
            list.querySelectorAll("[data-action]"),
            function (button) {
                button.disabled = pending;
            }
        );
    }

    function describe(proposal) {
        const payload = proposal.payload || {};
        if (proposal.kind === "insert") {
            return "Add a new " + (payload.type || "block") + ": \u201c" + (payload.text || "") + "\u201d";
        }
        if (proposal.kind === "delete") return "Delete a block";
        if (proposal.kind === "move") return "Move a block";
        if (proposal.kind === "change_type") {
            return "Change a block into a " + (payload.type || "different type");
        }
        if ("answer" in payload) return "Mark a question as answered";
        return "Replace a block's text with: \u201c" + (payload.text || "") + "\u201d";
    }

    function snapshotText(snapshot) {
        if (!snapshot) return "";
        if (typeof snapshot.plain_text === "string" && snapshot.plain_text.length) {
            return snapshot.plain_text;
        }
        const data = snapshot.data;
        if (data && typeof data.text === "string") return data.text;
        return "";
    }

    function snapshotType(snapshot) {
        return snapshot && snapshot.type ? snapshot.type : "";
    }

    function conflictReason(proposal) {
        if (proposal.reason) return proposal.reason;
        if (proposal.conflict && proposal.conflict.reason) {
            return proposal.conflict.reason;
        }
        if (proposal.review && proposal.review.conflict) {
            return proposal.review.conflict.reason;
        }
        return "";
    }

    function clamp(text) {
        const full = text || "";
        const lines = full.split("\n");
        let shown = lines.slice(0, CLAMP_LINES).join("\n");
        shown = shown.slice(0, CLAMP_CHARS);
        return {
            text: shown,
            truncated: lines.length > CLAMP_LINES || full.length > CLAMP_CHARS,
            count: lines.length,
        };
    }

    /** Longest-common-subsequence diff over two token arrays. */
    function lcsOps(a, b) {
        const n = a.length;
        const m = b.length;
        const table = [];
        for (let i = 0; i <= n; i += 1) table.push(new Array(m + 1).fill(0));
        for (let i = n - 1; i >= 0; i -= 1) {
            for (let j = m - 1; j >= 0; j -= 1) {
                table[i][j] =
                    a[i] === b[j]
                        ? table[i + 1][j + 1] + 1
                        : Math.max(table[i + 1][j], table[i][j + 1]);
            }
        }
        const ops = [];
        let i = 0;
        let j = 0;
        while (i < n && j < m) {
            if (a[i] === b[j]) {
                ops.push({ op: "same", text: a[i] });
                i += 1;
                j += 1;
            } else if (table[i + 1][j] >= table[i][j + 1]) {
                ops.push({ op: "del", text: a[i] });
                i += 1;
            } else {
                ops.push({ op: "add", text: b[j] });
                j += 1;
            }
        }
        while (i < n) ops.push({ op: "del", text: a[i++] });
        while (j < m) ops.push({ op: "add", text: b[j++] });
        return ops;
    }

    function renderDiff(pre, before, after) {
        const word = before.indexOf("\n") === -1 && after.indexOf("\n") === -1;
        const a = word ? before.split(/(\s+)/) : before ? before.split("\n") : [];
        const b = word ? after.split(/(\s+)/) : after ? after.split("\n") : [];
        const ops = lcsOps(a, b);
        if (!ops.length) {
            pre.textContent = "";
            return;
        }
        if (word) {
            const oldLine = document.createElement("div");
            oldLine.className = "diff-line diff-delete";
            oldLine.textContent =
                "Old: " +
                ops
                    .filter(function (entry) {
                        return entry.op !== "add";
                    })
                    .map(function (entry) {
                        return entry.text;
                    })
                    .join("");
            const newLine = document.createElement("div");
            newLine.className = "diff-line diff-insert";
            newLine.textContent =
                "Proposed: " +
                ops
                    .filter(function (entry) {
                        return entry.op !== "del";
                    })
                    .map(function (entry) {
                        return entry.text;
                    })
                    .join("");
            pre.appendChild(oldLine);
            pre.appendChild(newLine);
            return;
        }
        ops.forEach(function (entry) {
            if (word) {
                const span = document.createElement("span");
                span.className =
                entry.op === "same"
                    ? "diff-equal"
                    : entry.op === "del"
                      ? "diff-delete"
                      : "diff-insert";
                span.textContent = entry.text;
                pre.appendChild(span);
            } else {
                const line = document.createElement("div");
                line.className =
                    "diff-line " +
                    (entry.op === "same"
                        ? "diff-equal"
                        : entry.op === "del"
                          ? "diff-delete"
                          : "diff-insert");
                const prefix = entry.op === "add" ? "+ " : entry.op === "del" ? "- " : "  ";
                line.textContent = prefix + entry.text;
                pre.appendChild(line);
            }
        });
    }

    function excerptNode(text, diffAfter) {
        const wrap = document.createElement("div");
        wrap.className = "proposal-excerpt-wrap";
        const pre = document.createElement("pre");
        pre.className = "proposal-excerpt";
        pre.style.whiteSpace = "pre-wrap";
        pre.style.overflowWrap = "anywhere";
        const shown = clamp(text);
        const shownAfter = diffAfter === undefined ? null : clamp(diffAfter);
        if (shownAfter) renderDiff(pre, shown.text, shownAfter.text);
        else pre.textContent = shown.text;
        wrap.appendChild(pre);

        if (text || shownAfter) {
            const details = document.createElement("details");
            details.className = "proposal-expander";
            const summary = document.createElement("summary");
            summary.textContent = "Show full snapshot (" + shown.count + " lines)";
            details.appendChild(summary);
            const full = document.createElement("pre");
            full.className = "proposal-excerpt proposal-full";
            full.style.whiteSpace = "pre-wrap";
            full.style.overflowWrap = "anywhere";
            full.textContent = text || "";
            if (shownAfter && shownAfter.truncated) {
                full.textContent += "\n\n--- Proposed ---\n" + (diffAfter || "");
            }
            details.appendChild(full);
            wrap.appendChild(details);
        }
        return wrap;
    }

    function sectionNode(section) {
        const wrap = document.createElement("div");
        wrap.className = "proposal-section";
        const label = document.createElement("span");
        label.className = "proposal-label";
        label.textContent = section.label;
        wrap.appendChild(label);
        if (section.type) {
            const type = document.createElement("span");
            type.className = "proposal-type";
            type.textContent = " (" + section.type + ")";
            wrap.appendChild(type);
        }
        const text = section.text || "";
        if (!text && section.empty) {
            const none = document.createElement("p");
            none.className = "proposal-none";
            none.textContent = section.empty;
            wrap.appendChild(none);
        } else {
            wrap.appendChild(excerptNode(text, section.diffAfter));
        }
        if (section.note) {
            const note = document.createElement("p");
            note.className = "proposal-meta";
            note.textContent = section.note;
            wrap.appendChild(note);
        }
        return wrap;
    }

    function buildSections(proposal) {
        const review = proposal.review || {};
        const current = review.current || {};
        const kind = proposal.kind;
        const before = snapshotText(review.before);
        const after = snapshotText(review.after);
        const target = snapshotText(review.target);
        const anchor = snapshotText(review.anchor);
        const previous = snapshotText(review.previous);
        const next = snapshotText(review.next);
        const curTarget = snapshotText(current.target);
        const curAnchor = snapshotText(current.anchor);
        const curPrevious = snapshotText(current.previous);
        const curNext = snapshotText(current.next);
        const sections = [];

        if (kind === "insert") {
            sections.push({
                label: "Old",
                text: anchor || previous,
                empty: "(nothing here \u2014 this is a new block)",
                note: anchor
                    ? "Insert location: after \u201c" + anchor + "\u201d"
                    : "Insert location: end of the note",
            });
            sections.push({ label: "Proposed", type: snapshotType(review.after), text: after });
            const here = curAnchor || curPrevious || curNext;
            if (here) sections.push({ label: "Current", text: here });
            return sections;
        }
        if (kind === "delete") {
            sections.push({
                label: "Old",
                type: snapshotType(review.before || review.target),
                text: before || target,
            });
            sections.push({ label: "Proposed", text: "", empty: "(block removed)" });
            if (curTarget) sections.push({ label: "Current", type: snapshotType(current.target), text: curTarget });
            return sections;
        }
        if (kind === "move") {
            sections.push({
                label: "Old",
                type: snapshotType(review.target || review.before),
                text: target || before,
                note: previous || next ? "Currently near: " + [previous, next].filter(Boolean).join(" / ") : "",
            });
            const destination = anchor;
            sections.push({
                label: "Proposed",
                text: destination,
                empty: "(end of the note)",
                note: "Move to: " + (anchor ? "after \u201c" + anchor + "\u201d" : "end of the note"),
            });
            const here = curAnchor || curNext || curPrevious;
            if (here) sections.push({ label: "Current", text: here });
            return sections;
        }
        if (kind === "change_type") {
            sections.push({
                label: "Old",
                type: snapshotType(review.before || review.target),
                text: before || target,
            });
            sections.push({ label: "Proposed", type: snapshotType(review.after), text: after });
            if (curTarget) sections.push({ label: "Current", type: snapshotType(current.target), text: curTarget });
            return sections;
        }

        // write (and question answers)
        sections.push({
            label: "Old",
            type: snapshotType(review.before),
            text: before,
            empty: "(no prior text)",
            diffAfter: after,
        });
        sections.push({ label: "Proposed", type: snapshotType(review.after), text: after });
        if (curTarget && curTarget !== before) {
            sections.push({ label: "Current", type: snapshotType(current.target), text: curTarget });
        }
        if (previous || curPrevious) {
            sections.push({
                label: "Previous block",
                text: curPrevious || previous,
            });
        }
        if (next || curNext) {
            sections.push({ label: "Next block", text: curNext || next });
        }
        return sections;
    }

    function buildItem(proposal) {
        const item = document.createElement("li");
        item.className = "proposal-item";
        item.dataset.proposalId = String(proposal.id);
        item.dataset.kind = proposal.kind;
        item.dataset.state = proposal.conflicted ? "conflicted" : "pending";

        const title = document.createElement("p");
        title.className = "proposal-text";
        title.textContent = describe(proposal);
        item.appendChild(title);

        const meta = document.createElement("p");
        meta.className = "proposal-meta";
        meta.textContent = KIND_LABELS[proposal.kind] || proposal.kind;
        item.appendChild(meta);

        if (proposal.conflicted) {
            const reason = conflictReason(proposal);
            const conflict = document.createElement("p");
            conflict.className = "proposal-conflict";
            conflict.setAttribute("role", "note");
            conflict.textContent =
                "Conflict: " +
                (CONFLICT_LABELS[reason] || "this change no longer applies") +
                (reason ? " (" + reason + ")" : "");
            item.appendChild(conflict);
        }

        buildSections(proposal).forEach(function (section) {
            item.appendChild(sectionNode(section));
        });

        const actions = document.createElement("div");
        actions.className = "proposal-actions";

        if (!proposal.conflicted) {
            const accept = document.createElement("button");
            accept.className = "btn btn-primary";
            accept.type = "button";
            accept.dataset.action = "accept";
            accept.textContent = "Accept";
            accept.setAttribute("aria-label", "Accept: " + describe(proposal));
            accept.addEventListener("click", function () {
                resolve("accept", proposal.id, describe(proposal));
            });
            actions.appendChild(accept);
        }

        const reject = document.createElement("button");
        reject.className = "btn btn-secondary";
        reject.type = "button";
        reject.dataset.action = "reject";
        // A conflicted proposal cannot be accepted; the same /reject endpoint
        // records a dismissal, so the label tells the truth about what it does.
        reject.textContent = proposal.conflicted ? "Dismiss" : "Reject";
        reject.setAttribute(
            "aria-label",
            (proposal.conflicted ? "Dismiss: " : "Reject: ") + describe(proposal)
        );
        reject.addEventListener("click", function () {
            resolve("reject", proposal.id, describe(proposal));
        });
        actions.appendChild(reject);

        if (actionPending) {
            Array.prototype.forEach.call(
                actions.querySelectorAll("[data-action]"),
                function (button) {
                    button.disabled = true;
                }
            );
        }

        item.appendChild(actions);
        return item;
    }

    function signature(proposal) {
        return JSON.stringify({
            kind: proposal.kind,
            conflicted: Boolean(proposal.conflicted),
            reason: conflictReason(proposal),
            review: proposal.review || null,
            payload: proposal.payload || null,
        });
    }

    function renderSheet() {
        const list = byId("proposal-list");
        const empty = byId("proposal-empty");
        if (!list) return;
        const seen = new Set();

        proposals.forEach(function (proposal, index) {
            const id = String(proposal.id);
            seen.add(id);
            const mark = signature(proposal);
            let entry = nodes.get(id);
            if (!entry) {
                entry = { li: buildItem(proposal), signature: mark };
                nodes.set(id, entry);
            } else if (entry.signature !== mark) {
                const focused = entry.li.contains(document.activeElement)
                    ? document.activeElement
                    : null;
                const focusedAction = focused && focused.dataset
                    ? focused.dataset.action
                    : null;
                const focusedSummary = focused && focused.tagName === "SUMMARY";
                const fresh = buildItem(proposal);
                entry.li.replaceChildren.apply(entry.li, Array.prototype.slice.call(fresh.childNodes));
                entry.li.dataset.state = proposal.conflicted ? "conflicted" : "pending";
                entry.signature = mark;
                if (focusedAction) {
                    const button = entry.li.querySelector('[data-action="' + focusedAction + '"]');
                    if (button) button.focus();
                } else if (focusedSummary) {
                    const summary = entry.li.querySelector("summary");
                    if (summary) summary.focus();
                }
            }
            const current = list.children[index];
            if (current !== entry.li) list.insertBefore(entry.li, current || null);
        });

        Array.from(nodes.keys()).forEach(function (id) {
            if (seen.has(id)) return;
            const entry = nodes.get(id);
            if (entry && entry.li.parentNode) entry.li.parentNode.removeChild(entry.li);
            nodes.delete(id);
        });

        if (empty) {
            // A failed read is not an empty state: only a successful read that
            // returned nothing may claim there are no proposed changes.
            const isEmpty = loaded && proposals.length === 0;
            empty.classList.toggle("hidden", !isEmpty);
            empty.textContent = loaded ? "No proposed changes." : "";
        }
    }

    function conflictKey(list) {
        return list
            .filter(function (proposal) {
                return proposal.conflicted;
            })
            .map(function (proposal) {
                return String(proposal.id) + "=" + conflictReason(proposal);
            })
            .sort()
            .join(",");
    }

    function announceChanges(previousCount, previousConflicts, list) {
        const count = list.length;
        const key = conflictKey(list);
        if (previousCount !== null && count !== previousCount) {
            announce(
                count
                    ? count + " proposed change" + (count === 1 ? "" : "s") + " ready for review"
                    : "No proposed changes remain"
            );
        } else if (previousConflicts !== null && key && key !== previousConflicts) {
            announce("Some proposed changes conflict with the current note");
        }
        lastCount = count;
        lastConflicts = key;
    }

    async function resolve(action, proposalId, summary) {
        if (!slug || actionPending) return;
        const mine = epoch;
        setActionPending(true);
        setSheetStatus("Working\u2026");
        try {
            if (action === "accept" && targetEditorDirty(slug)) {
                const message =
                    "Finish and save your unsaved edits before accepting this change.";
                setSheetStatus(message, true);
                announce(message);
                return;
            }
            const result = await fetchJson(
                PREFIX +
                    "/api/notes/" +
                    encodeURIComponent(slug) +
                    "/proposals/" +
                    encodeURIComponent(proposalId) +
                    "/" +
                    action,
                {
                    method: "POST",
                    credentials: "same-origin",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({ version: version }),
                }
            );
            if (mine !== epoch) return;
            if (!result.ok) {
                const actual = result.body && result.body.error;
                setSheetStatus(
                    actual ||
                        (result.status === 409
                            ? "The proposal conflicts with the current note."
                            : "Could not " +
                              action +
                              " the change (HTTP " +
                              result.status +
                              ")."),
                    true
                );
                if (result.status === 409) await refresh();
                return;
            }
            const previousCount = lastCount;
            proposals = result.body.proposals || [];
            version = result.body.version;
            loaded = true;
            updateCount();
            renderSheet();
            const outcome = result.body.outcome || {};
            const verb =
                action === "accept"
                    ? "Accepted"
                    : outcome.state === "dismissed"
                      ? "Dismissed"
                      : "Rejected";
            const label = verb + ": " + summary;
            setSheetStatus(label);
            announce(label);
            if (action === "accept" && typeof version === "number") {
                // Let the open editor adopt the version this mutation produced,
                // then run its normal pending/apply/ack cycle for the accepted
                // content and wait for that poll to settle. A stale accept for a
                // note the user has left is ignored: every event carries the
                // slug and correlation id the accept was for.
                const requestId =
                    "accept-" + Date.now().toString(36) + "-" + Math.random().toString(36).slice(2);
                const synced = waitForEditorSync(slug, requestId);
                document.dispatchEvent(
                    new CustomEvent("wichy:note-version", {
                        detail: { version: version, slug: slug },
                    })
                );
                document.dispatchEvent(
                    new CustomEvent("wichy:proposals-accepted", {
                        detail: { slug: slug, version: version, requestId: requestId },
                    })
                );
                await synced;
                if (mine !== epoch) return;
            }
            lastCount = proposals.length;
            lastConflicts = conflictKey(proposals);
            if (previousCount !== null && proposals.length !== previousCount) {
                // The result announcement above already says what happened; avoid
                // stacking a second unchanged-count message.
            }
        } finally {
            if (mine === epoch) setActionPending(false);
        }
    }

    async function refresh() {
        if (!slug) return;
        const mine = epoch;
        const previousCount = lastCount;
        const previousConflicts = lastConflicts;
        const result = await fetchJson(
            PREFIX + "/api/notes/" + encodeURIComponent(slug) + "/proposals"
        );
        if (mine !== epoch) return;
        if (!result.ok) {
            loaded = false;
            const actual = result.body && result.body.error;
            loadError = actual || "Could not load proposed changes.";
            updateCount();
            setSheetStatus(
                actual || "Could not load proposed changes (HTTP " + result.status + ").",
                true
            );
            if (open) renderSheet();
            return;
        }
        proposals = result.body.proposals || [];
        version = result.body.version;
        loadError = "";
        if (typeof result.body.proposalsEnabled === "boolean") {
            enabled = result.body.proposalsEnabled;
        }
        loaded = true;
        updateCount();
        updateToggle(false);
        if (open) renderSheet();
        announceChanges(previousCount, previousConflicts, proposals);
    }

    async function refreshMode() {
        if (!slug) return;
        const mine = epoch;
        const info = await fetchJson(
            PREFIX + "/api/notes/" + encodeURIComponent(slug)
        );
        if (mine !== epoch || !info.ok) return;
        const meta = info.body.meta || {};
        enabled = meta.proposals_enabled !== false;
        updateToggle(false);
    }

    function focusableIn(sheet) {
        return Array.prototype.filter.call(
            sheet.querySelectorAll(
                'button, [href], input, select, textarea, summary, [tabindex]:not([tabindex="-1"])'
            ),
            function (node) {
                return !node.disabled && node.offsetParent !== null;
            }
        );
    }

    function openSheet() {
        const sheet = byId("proposal-sheet");
        if (!sheet || !slug) return;
        ensureHelp();
        lastFocus = document.activeElement;
        open = true;
        setHeading();
        renderSheet();
        setSheetStatus("");
        sheet.classList.remove("hidden");
        const close = byId("proposal-close");
        if (close) close.focus();
        // Opening is a fresh user-visible read; errors surface here rather than
        // leaving a stale or falsely empty list on screen.
        refresh();
    }

    function closeSheet() {
        const sheet = byId("proposal-sheet");
        if (!sheet) return;
        open = false;
        sheet.classList.add("hidden");
        if (lastFocus && typeof lastFocus.focus === "function" && lastFocus.isConnected) {
            lastFocus.focus();
        }
    }

    async function setMode(next) {
        if (!slug) return;
        const targetSlug = slug;
        const mine = epoch;
        updateToggle(true);
        const result = await fetchJson(
            PREFIX + "/api/notes/" + encodeURIComponent(targetSlug) + "/proposals-mode",
            {
                method: "POST",
                credentials: "same-origin",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ enabled: next, version: version }),
            }
        );
        if (mine !== epoch || slug !== targetSlug) return;
        if (result.ok) {
            enabled = Boolean(result.body.enabled);
            if (open) setSheetStatus("");
        } else if (result.status === 409) {
            setSheetStatus(
                "This note is in markdown format; proposal mode is unavailable."
            );
        } else {
            setSheetStatus(result.body.error || "Could not change proposal mode.", true);
        }
        updateToggle(false);
    }

    function clearNoteState() {
        // A scope change cancels the in-flight action by bumping the epoch, so
        // resolve's finally cannot clear this flag. Reset it here or the next
        // note's proposal actions stay disabled forever.
        actionPending = false;
        proposals = [];
        version = null;
        loaded = false;
        loadError = "";
        lastCount = null;
        lastConflicts = "";
        nodes.forEach(function (entry) {
            if (entry.li.parentNode) entry.li.parentNode.removeChild(entry.li);
        });
        nodes.clear();
        const list = byId("proposal-list");
        if (list) list.replaceChildren();
        updateCount();
    }

    function onNoteOpened(event) {
        const detail = event.detail || {};
        const nextSlug = detail.slug || null;
        const nextTitle = typeof detail.title === "string" ? detail.title : "";
        const sameNote = nextSlug !== null && nextSlug === slug;

        noteTitle = nextTitle;
        setHeading();

        if (sameNote) {
            // Re-announcement for the open note: refresh in place and keep rows.
            refreshMode();
            refresh();
            return;
        }

        // Switching notes is a scope change: the sheet must not keep showing the
        // old note's proposals.
        if (open) closeSheet();
        clearNoteState();
        slug = nextSlug;
        epoch += 1;
        updateToggle(true);
        if (slug) {
            refreshMode();
            refresh();
        }
    }

    function onNoteClosed(event) {
        const detail = event.detail || {};
        if (!slug || detail.slug !== slug) return;
        if (open) closeSheet();
        slug = null;
        epoch += 1;
        clearNoteState();
        noteTitle = "";
        setHeading();
        setSheetStatus("");
        announce("");
        updateToggle(true);
    }

    function trapFocus(event) {
        if (!open || event.key !== "Tab") return;
        const sheet = byId("proposal-sheet");
        if (!sheet) return;
        const focusable = focusableIn(sheet);
        if (!focusable.length) return;
        const first = focusable[0];
        const last = focusable[focusable.length - 1];
        if (event.shiftKey && document.activeElement === first) {
            event.preventDefault();
            last.focus();
        } else if (!event.shiftKey && document.activeElement === last) {
            event.preventDefault();
            first.focus();
        }
    }

    function init() {
        ensureHelp();
        setHeading();
        const review = byId("btn-proposals");
        if (review) review.addEventListener("click", openSheet);
        const close = byId("proposal-close");
        if (close) close.addEventListener("click", closeSheet);
        const mode = byId("btn-proposals-mode");
        if (mode) {
            mode.disabled = true;
            mode.addEventListener("click", function () {
                setMode(!enabled);
            });
        }
        const sheet = byId("proposal-sheet");
        if (sheet) {
            sheet.addEventListener("click", function (event) {
                if (event.target === sheet) closeSheet();
            });
        }
        document.addEventListener("keydown", function (event) {
            if (event.key === "Escape" && open) {
                closeSheet();
                return;
            }
            trapFocus(event);
        });
        document.addEventListener("wichy:note-opened", onNoteOpened);
        document.addEventListener("wichy:note-closed", onNoteClosed);
        timer = setInterval(function () {
            if (slug) refresh();
        }, POLL_MS);
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", init);
    } else {
        init();
    }
})();
