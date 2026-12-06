"""One table for what a radar scan does with each failure code.

A radar (read-only) scan used to stop on any code nobody had listed, so each
new screen state ended a run.  Every code now has exactly one action:

* ``stop``  - safety floor: GPS delivery or device identity in doubt, a
  gesture state unresolved, an external owner/cooldown, or a broken run.
* ``wait``  - the phone needs the user (popup, lock, game not in front, not
  the bird's-eye map).  Re-read only, for up to WAIT_FOR_USER_SECONDS, and
  continue by itself once the screen is fine.  Never GPS, never a tap.
* ``retry`` - a transient read/transport failure; bounded re-read.
* ``skip``  - anything else after this point's GPS write: record it and move
  on.  This is also the default for an unlisted code.

``tests/test_mushroom_stop_policy.py`` requires every code literal raised in
the scan modules to appear here, so a new code is classified on purpose.
"""
from __future__ import annotations

STOP, WAIT, RETRY, SKIP = "stop", "wait", "retry", "skip"
WAIT_FOR_USER_SECONDS = 180.0

POLICY: dict[str, str] = {}


def _set(action: str, *codes: str) -> None:
    for code in codes:
        if code in POLICY and POLICY[code] != action:
            raise ValueError(f"{code} classified twice")
        POLICY[code] = action


_set(STOP,
     # GPS and identity: never continue with doubt about where the phone is.
     "gps_delivery_uncertain", "gps_ack_unverified", "phone_gps_ack_missing", "frame_binding_unverified",
     "frame_ack_mismatch", "frame_epoch_mismatch", "frame_not_owned", "device_not_allowed",
     "device_identity_unverified", "device_not_connected", "device_connection_changed",
     # Gesture paths (verified/label) and their unresolved states.
     "action_blocked", "tap_delivery_uncertain", "tap_rejected", "tap_unavailable", "tap_point_invalid",
     "candidate_map_recovery_unverified", "candidate_pre_tap_recovery_unverified", "callout_dismissal_unverified",
     "return_not_verified", "return_point_outside_trusted_region", "candidate_verification_timeout",
     "radar_cannot_confirm_target", "found_action_blocked", "found_roundtrip_unverified",
     # Another owner of the phone, or the user's own cooldown/route.
     "simulation_not_idle", "route_start_pending", "group_recovery_or_route_held",
     "saved_route_checkpoint_present", "petal_automation_busy", "device_automation_busy", "device_resting",
     "cooldown_active", "mushroom_busy",
     # The run itself is broken or finished.
     "scan_time_budget_complete", "checkpoint_save_failed", "checkpoint_unavailable", "read_operation_unresponsive",
     "controller_cleanup_unverified", "observer_cleanup_unverified", "scan_cleanup_unverified",
     "too_many_unknown_frames", "icon_profiles_unavailable", "radar_controller_unavailable",
     "phone_observer_unavailable", "phone_scanner_unavailable", "ocr_helper_unavailable",
     "controller_context_invalid", "controller_startup_timeout", "runner_exited", "runner_signature_invalid",
     "navigation_profile_not_calibrated", "map_navigation_not_calibrated", "navigation_candidate_policy_invalid",
     # Request validation, raised before any scan step.
     "confirmation_required", "gps_risk_acknowledgment_required", "invalid_city_plan", "invalid_scan_limits",
     "invalid_search_mode", "plan_changed", "session_changed", "scan_not_paused", "scan_not_running",
     "inspection_mode_invalid", "manual_candidate_confirmation_required",
     "stopped_before_capture", "stopped_before_candidate_tap", "stopped_before_return")

_set(WAIT,
     # Popup/card or text over the map.
     "dark_map_card_detected", "ocr_overlay_visible", "map_overlay_text_visible",
     # The phone is not showing the game's bird's-eye map.
     "screenshot_blank", "device_locked_or_unknown", "device_locked", "active_app_mismatch",
     "foreground_frame_unverified", "map_view_unverified", "map_view_not_birdseye", "map_pixels_unverified",
     "map_required_before_gps", "screen_state_not_map", "map_frame_unverified")

_set(RETRY,
     "controller_check_failed", "controller_check_unavailable", "status_not_ready", "invalid_wda_response",
     "invalid_wda_value", "wda_request_failed", "screenshot_timeout", "screenshot_failed",
     "screenshot_unavailable", "capture_failed", "controller_not_ready", "controller_response_invalid",
     "read_recovery_timeout", "read_operation_timeout", "map_frame_not_stable", "ocr_timeout", "ocr_failed",
     "existing_controller_required",
     # A dropped phone link: the session rebuilds the controller instead.
     "connection_lost")

_set(SKIP,
     # Observations that are valid records but say nothing about mushrooms.
     "map_refresh_unverified", "map_load_wait_unverified", "sparse_map_no_roads", "map_capture_time_order_invalid",
     "radar_candidates_observed", "radar_objects_for_review", "candidate_list_unverified",
     "observation_result_invalid", "stale_frame", "frame_hash_missing", "frame_state_mismatch", "invalid_frame",
     "invalid_portrait_layout", "image_bytes_too_large", "image_decode_failed", "image_dimensions_invalid",
     "image_format_invalid", "image_size_invalid", "invalid_image_bytes", "invalid_image_dimensions",
     "ocr_output_too_large", "title_roi_unverified", "map_view_transition_unverified",
     # Candidate bookkeeping on gesture paths that dispatched no tap.
     "candidate_bbox_invalid", "candidate_changed", "candidate_details_type_mismatch",
     "candidate_details_unverified", "candidate_frame_hash_missing", "candidate_index_invalid",
     "candidate_malformed", "candidate_not_found", "candidate_outside_calibrated_map",
     "candidate_rejected_non_mushroom_overlay", "candidate_score_unverified", "candidate_size_claim_untrusted",
     "candidate_tap_no_callout", "candidate_type_unverified", "details_frame_unverified",
     "manual_candidate_map_changed", "manual_candidate_outside_map", "manual_candidate_patch_changed",
     "manual_candidate_patch_unverified", "manual_candidate_point_invalid", "manual_candidate_ui_overlap")


def action(code: str | None) -> str:
    """The radar action for ``code``; unlisted codes are skipped, not fatal."""
    return POLICY.get(code or "", SKIP)


__all__ = ["POLICY", "RETRY", "SKIP", "STOP", "WAIT", "WAIT_FOR_USER_SECONDS", "action"]
