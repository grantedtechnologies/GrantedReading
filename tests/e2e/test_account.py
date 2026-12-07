"""Account page alterations: profile fields + membership upgrade/downgrade."""

from __future__ import annotations

import re

import billing
import db
import pytest

from tests.e2e.conftest import login_as
from tests.e2e.helpers import stripe_helpers
from tests.e2e.helpers.ui import wait_for_testid_text


@pytest.fixture
def account_teacher(unique_email, tracked_teachers):
    teacher = db.create_teacher(
        "E2E",
        "Account",
        unique_email,
        "Passw0rd!",
        "Original School",
        "Original District",
        "United States",
        "Ohio",
        "Columbus",
    )
    db.mark_teacher_verified(teacher["teacher_id"])
    tracked_teachers.append(teacher["teacher_id"])
    return teacher


@pytest.fixture
def california_teacher(unique_email, tracked_teachers):
    """California teacher so seeded pilot codes (RIVERSIDE2026) can redeem."""
    teacher = db.create_teacher(
        "E2E",
        "PilotCA",
        unique_email,
        "Passw0rd!",
        "Riverside Elementary",
        "Riverside Unified",
        "United States",
        "California",
        "Riverside",
    )
    db.mark_teacher_verified(teacher["teacher_id"])
    tracked_teachers.append(teacher["teacher_id"])
    return teacher


def _open_account(page, base_url: str) -> None:
    page.goto(f"{base_url}/account")
    page.get_by_test_id("account-profile-form").wait_for(state="visible", timeout=15000)
    page.get_by_test_id("billing-card").wait_for(state="visible", timeout=15000)
    page.wait_for_function(
        """() => {
          const first = document.querySelector('[data-testid="account-first-name"]');
          return first && (first.value || '').trim().length > 0;
        }""",
        timeout=15000,
    )


def _save_profile(page) -> str:
    page.get_by_test_id("account-profile-save").click()
    return wait_for_testid_text(page, "account-profile-status")


def _select_state_city(page, state: str, city: str) -> None:
    page.get_by_test_id("account-state").select_option(label=state)
    page.wait_for_function(
        """(city) => {
          const select = document.querySelector('[data-testid="account-city"]');
          if (!select) return false;
          return Array.from(select.options).some((opt) => opt.value === city || opt.textContent === city);
        }""",
        arg=city,
        timeout=15000,
    )
    page.get_by_test_id("account-city").select_option(label=city)


def _click_plan_capture_json(page, plan_testid: str, path_contains: str) -> dict:
    """Click a plan card and capture the billing JSON before Stripe redirects."""
    pattern = re.compile(re.escape(path_contains))
    with page.expect_response(pattern) as resp_info:
        page.get_by_test_id(plan_testid).click()
    return resp_info.value.json()


def _mark_paid_pro(base_url: str, teacher_id: int, *, customer_id: str, subscription_id: str) -> None:
    event = stripe_helpers.subscription_created_event(
        teacher_id=teacher_id,
        customer_id=customer_id,
        subscription_id=subscription_id,
    )
    response = stripe_helpers.post_signed_event(base_url, event)
    assert response.status_code == 200, response.text[:300]
    assert billing.is_paid_pro(teacher_id)


def _cancel_paid_pro(base_url: str, teacher_id: int, *, customer_id: str, subscription_id: str) -> None:
    event = stripe_helpers.subscription_deleted_event(
        teacher_id=teacher_id,
        customer_id=customer_id,
        subscription_id=subscription_id,
    )
    response = stripe_helpers.post_signed_event(base_url, event)
    assert response.status_code == 200, response.text[:300]
    assert not billing.is_paid_pro(teacher_id)


def test_update_first_and_last_name(page, base_url, account_teacher, case):
    case.set(input={"first": "Pat", "last": "Updated"})
    login_as(page, base_url, account_teacher["email"])
    _open_account(page, base_url)
    page.get_by_test_id("account-first-name").fill("Pat")
    page.get_by_test_id("account-last-name").fill("Updated")
    status = _save_profile(page)
    case.expect_contains(status, "Saved", label="profile saved")
    refreshed = db.find_teacher_by_id(account_teacher["teacher_id"])
    case.expect(refreshed["first_name"], "Pat", label="DB first name")
    case.expect(refreshed["last_name"], "Updated", label="DB last name")


def test_update_school(page, base_url, account_teacher, case):
    case.set(input={"school": "Harbor Middle"})
    login_as(page, base_url, account_teacher["email"])
    _open_account(page, base_url)
    page.get_by_test_id("account-school").fill("Harbor Middle")
    status = _save_profile(page)
    case.expect_contains(status, "Saved", label="profile saved")
    refreshed = db.find_teacher_by_id(account_teacher["teacher_id"])
    case.expect(refreshed["school"], "Harbor Middle", label="DB school")


def test_update_state_and_city(page, base_url, account_teacher, case):
    case.set(input={"state": "California", "city": "Riverside"})
    login_as(page, base_url, account_teacher["email"])
    _open_account(page, base_url)
    _select_state_city(page, "California", "Riverside")
    status = _save_profile(page)
    case.expect_contains(status, "Saved", label="profile saved")
    refreshed = db.find_teacher_by_id(account_teacher["teacher_id"])
    case.expect(refreshed["state"], "California", label="DB state")
    case.expect(refreshed["city"], "Riverside", label="DB city")


def test_update_district(page, base_url, account_teacher, case):
    case.set(input={"district": "Metro District"})
    login_as(page, base_url, account_teacher["email"])
    _open_account(page, base_url)
    page.get_by_test_id("account-district").fill("Metro District")
    status = _save_profile(page)
    case.expect_contains(status, "Saved", label="profile saved")
    refreshed = db.find_teacher_by_id(account_teacher["teacher_id"])
    case.expect(refreshed["district"], "Metro District", label="DB district")


def test_empty_names_shows_error(page, base_url, account_teacher, case):
    case.set(input={"first": "", "last": ""}, expected="first and last name")
    login_as(page, base_url, account_teacher["email"])
    _open_account(page, base_url)
    page.get_by_test_id("account-first-name").fill("")
    page.get_by_test_id("account-last-name").fill("")
    status = _save_profile(page).lower()
    case.expect_contains(status, "first and last name", label="empty names error")
    refreshed = db.find_teacher_by_id(account_teacher["teacher_id"])
    case.expect(refreshed["first_name"], "E2E", label="first name unchanged")
    case.expect(refreshed["last_name"], "Account", label="last name unchanged")


def test_upgrade_to_pro_via_account(page, base_url, account_teacher, require_stripe, case):
    case.set(input={"plan": "pro", "email": account_teacher["email"]})
    login_as(page, base_url, account_teacher["email"])
    _open_account(page, base_url)
    case.expect(
        "selected" in (page.get_by_test_id("account-plan-standard").get_attribute("class") or ""),
        True,
        label="starts on Standard",
    )

    data = _click_plan_capture_json(
        page, "account-plan-pro", "/billing/create-checkout-session"
    )
    checkout = data.get("url") or ""
    case.expect(bool(checkout), True, input={"billing_json": data}, label="checkout url present")
    case.expect(
        "stripe.com" in checkout,
        True,
        input={"checkout_url": checkout},
        label="Stripe checkout URL",
    )

    customer_id = stripe_helpers.create_test_customer(account_teacher["email"])
    sub_id = f"sub_e2e_up_{account_teacher['teacher_id']}"
    try:
        _mark_paid_pro(
            base_url,
            account_teacher["teacher_id"],
            customer_id=customer_id,
            subscription_id=sub_id,
        )
        page.goto(f"{base_url}/account")
        _open_account(page, base_url)
        case.expect(
            "selected" in (page.get_by_test_id("account-plan-pro").get_attribute("class") or ""),
            True,
            label="Pro selected after upgrade",
        )
        case.expect(billing.is_paid_pro(account_teacher["teacher_id"]), True, label="is_paid_pro")
    finally:
        stripe_helpers.cleanup_stripe_customer(customer_id)


def test_downgrade_opens_portal_then_cancel_webhook(
    page, base_url, account_teacher, require_stripe, case
):
    case.set(input={"plan": "standard", "from": "pro"})
    customer_id = stripe_helpers.create_test_customer(account_teacher["email"])
    sub_id = f"sub_e2e_down_{account_teacher['teacher_id']}"
    try:
        _mark_paid_pro(
            base_url,
            account_teacher["teacher_id"],
            customer_id=customer_id,
            subscription_id=sub_id,
        )
        login_as(page, base_url, account_teacher["email"])
        _open_account(page, base_url)
        case.expect(
            "selected" in (page.get_by_test_id("account-plan-pro").get_attribute("class") or ""),
            True,
            label="starts on Pro",
        )

        data = _click_plan_capture_json(
            page, "account-plan-standard", "/billing/create-portal-session"
        )
        portal = data.get("url") or ""
        case.expect(bool(portal), True, input={"billing_json": data}, label="portal url present")
        case.expect(
            ("stripe.com" in portal) or ("billing.stripe.com" in portal),
            True,
            input={"portal_url": portal},
            label="Stripe portal URL",
        )

        _cancel_paid_pro(
            base_url,
            account_teacher["teacher_id"],
            customer_id=customer_id,
            subscription_id=sub_id,
        )
        page.goto(f"{base_url}/account")
        _open_account(page, base_url)
        case.expect(
            "selected" in (page.get_by_test_id("account-plan-standard").get_attribute("class") or ""),
            True,
            label="Standard selected after cancel",
        )
        case.expect(
            billing.is_paid_pro(account_teacher["teacher_id"]),
            False,
            label="not paid pro after cancel",
        )
    finally:
        stripe_helpers.cleanup_stripe_customer(customer_id)


def test_redeem_pilot_code_on_account(
    page, base_url, california_teacher, require_stripe, case
):
    case.set(input={"pilot_code": "RIVERSIDE2026", "state": "California"})
    login_as(page, base_url, california_teacher["email"])
    _open_account(page, base_url)
    page.get_by_test_id("account-pilot-code").fill("RIVERSIDE2026")
    data = _click_plan_capture_json(page, "account-pilot-redeem", "/api/account/pilot-code")
    # Redeem either returns checkout_url or already_paid / ok with pilot.
    case.expect(
        bool(data.get("ok") or data.get("checkout_url") or data.get("pilot")),
        True,
        input={"pilot_json": data},
        label="pilot redeem accepted",
    )
    page.goto(f"{base_url}/account")
    _open_account(page, base_url)
    page.get_by_test_id("pilot-panel").wait_for(state="visible", timeout=10000)
    case.expect_contains(
        page.get_by_test_id("pilot-title").inner_text(),
        "Riverside",
        label="pilot panel title",
    )
    case.expect(
        billing.has_pro_access(california_teacher["teacher_id"]),
        True,
        label="pilot grants pro access",
    )


def test_change_every_account_aspect(
    page, base_url, account_teacher, require_stripe, case
):
    """Combined flow: rewrite profile, upgrade to Pro, open portal, cancel to Standard."""
    case.set(
        input={
            "first": "Alex",
            "last": "Rivera",
            "school": "Lakeview Elementary",
            "state": "California",
            "city": "Riverside",
            "district": "Riverside Unified",
            "plan": "pro→standard",
        }
    )
    customer_id = None
    sub_id = f"sub_e2e_all_{account_teacher['teacher_id']}"
    try:
        login_as(page, base_url, account_teacher["email"])
        _open_account(page, base_url)

        page.get_by_test_id("account-first-name").fill("Alex")
        page.get_by_test_id("account-last-name").fill("Rivera")
        page.get_by_test_id("account-school").fill("Lakeview Elementary")
        _select_state_city(page, "California", "Riverside")
        page.get_by_test_id("account-district").fill("Riverside Unified")
        status = _save_profile(page)
        case.expect_contains(status, "Saved", label="full profile saved")

        refreshed = db.find_teacher_by_id(account_teacher["teacher_id"])
        case.expect(refreshed["first_name"], "Alex", label="combined first")
        case.expect(refreshed["last_name"], "Rivera", label="combined last")
        case.expect(refreshed["school"], "Lakeview Elementary", label="combined school")
        case.expect(refreshed["state"], "California", label="combined state")
        case.expect(refreshed["city"], "Riverside", label="combined city")
        case.expect(refreshed["district"], "Riverside Unified", label="combined district")

        upgrade = _click_plan_capture_json(
            page, "account-plan-pro", "/billing/create-checkout-session"
        )
        case.expect(bool(upgrade.get("url")), True, input={"upgrade": upgrade}, label="upgrade checkout")

        customer_id = stripe_helpers.create_test_customer(account_teacher["email"])
        _mark_paid_pro(
            base_url,
            account_teacher["teacher_id"],
            customer_id=customer_id,
            subscription_id=sub_id,
        )
        page.goto(f"{base_url}/account")
        _open_account(page, base_url)
        case.expect(
            "selected" in (page.get_by_test_id("account-plan-pro").get_attribute("class") or ""),
            True,
            label="combined Pro selected",
        )

        portal = _click_plan_capture_json(
            page, "account-plan-standard", "/billing/create-portal-session"
        )
        case.expect(bool(portal.get("url")), True, input={"portal": portal}, label="combined portal")

        _cancel_paid_pro(
            base_url,
            account_teacher["teacher_id"],
            customer_id=customer_id,
            subscription_id=sub_id,
        )
        page.goto(f"{base_url}/account")
        _open_account(page, base_url)
        case.expect(
            "selected" in (page.get_by_test_id("account-plan-standard").get_attribute("class") or ""),
            True,
            label="combined Standard after cancel",
        )
        case.expect(
            billing.is_paid_pro(account_teacher["teacher_id"]),
            False,
            label="combined not paid pro",
        )
        case.expect(
            billing.has_pro_access(account_teacher["teacher_id"]),
            False,
            label="combined no pro access after cancel",
        )
    finally:
        if customer_id:
            stripe_helpers.cleanup_stripe_customer(customer_id)
