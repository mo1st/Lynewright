"""One plain sentence for every short error code of the server tools: what happened and what to do next."""
from __future__ import annotations

_PROTECTED = "The server's rules protect this file or folder, so it is never opened. Ask a person to check it there if it is needed."
_NOT_A_FILE = "This is a link or a special file, which is never opened. Use the path of the real file instead."
_REPORT_DAMAGED = "The server's last report cannot be used. Try again in a few minutes; if it stays, a person has to check the report service."
_NEW_APPROVAL = "Read the current state, then ask for a new approval."
_NO_CONTACT = "The service on the server cannot be reached. Try once more; if it stays, a person has to check that it is running."

_TEXTS = {
    "unknown_project": "This server project is not allowed here. vps.projects.list shows the ones you can use.",
    "outside_root": "This path leaves the project folder. Use a path inside the project, as vps.files.list shows it.",
    "denied_path": _PROTECTED, "denied_name": _PROTECTED, "denied_file": _PROTECTED,
    "hardlink": _NOT_A_FILE, "hardlink_refused": _NOT_A_FILE, "symlink_escape": _NOT_A_FILE, "special_file": _NOT_A_FILE,
    "binary_withheld": "This is not a text file, so its content is not shown.",
    "not_writable": "This path is outside the folders that may be changed. vps.patch.list shows those folders.",
    "file_access_failed": "The file could not be opened. Check with vps.files.list that it exists.",
    "stale_base": "The file changed since it was read. Read it again and prepare the change with its new sha256.",
    "invalid_request": "The server did not accept these arguments. Check the names, the limits and the form of the path.",
    "unknown_operation": "The service on the server does not know this action; it may be older than this tool.",
    "rate_limited": "Too many requests in a short time. Wait a minute, then continue.",
    "busy": "Another change is running. Read its state and try again after it ends.",
    "request_too_large": "The request is too large. Split it into smaller parts.",
    "response_too_large": "The answer would be too large. Ask for less, with a smaller length, limit or number of lines.",
    "environment_mismatch": "The running services do not match what this project is set up for, so nothing is read. A person has to check the server setup.",
    "spool_stale": "The server's last report is too old to rely on. Try again in a few minutes; if it stays, the report service has stopped.",
    "spool_unavailable": "The server has no report for this yet. Check the service name with vps.patch.list, then try again in a few minutes.",
    "spool_invalid": _REPORT_DAMAGED,
    "spool_withheld": "This report may contain secrets, so it is not shown. A person can read it on the server.",
    "invalid_response": "The server's answer could not be read. Try once more; if it repeats, a person has to check the service.",
    "reader_closed": "The connection ended before the answer was complete. Try again.",
    "connection_closed": "The connection ended before the answer was complete. Read the current state before you try again.",
    "reader_unavailable": _NO_CONTACT,
    "writer_unavailable": _NO_CONTACT + " Read the current state before you repeat a change.",
    "no_answer_yet": "The server is still working. Read the state again before you retry.",
    "internal_error": "The service on the server failed. Try once more; if it repeats, a person has to check its log.",
    "policy_changed": "The server's rules changed after this was prepared. Prepare it again.",
    "command_not_allowed": "The server's rules do not allow this command. Only a person can change them.",
    "service_not_allowed": "The server's rules do not allow this for that service. vps.patch.list shows the allowed ones.",
    "action_already_used": "This action already ran once. Read its result, and prepare a new one if it is still needed.",
    "sandbox_not_isolated": "The tests could not be cut off from the network, so they did not run. A person has to check the test setup.",
    "invalid_snapshot": "The private copy for the tests is damaged. Prepare the change again.",
    "approval_required": "A person has to approve this first.",
    "signed_approval_required": "A person has to approve this in Telegram first.",
    "approval_already_used": "This approval was already used once. " + _NEW_APPROVAL,
    "approval_content_changed": "The content changed after it was approved. " + _NEW_APPROVAL,
    "approval_expired": "The approval came too long ago. " + _NEW_APPROVAL,
    "approval_scope_mismatch": "The approval is for something else. " + _NEW_APPROVAL,
    "approval_signature_invalid": "The approval could not be verified. " + _NEW_APPROVAL,
    "prepared_change_expired": "This prepared change is too old. Prepare it again.",
}


def explain(code: str) -> str:
    """Unknown codes are names of connection errors."""
    return _TEXTS.get(str(code or ""), _NO_CONTACT)


__all__ = ["explain"]
