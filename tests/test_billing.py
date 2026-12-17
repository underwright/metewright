"""plan.billing validation + fleet cost rollup tests."""

from metewright.config import validate_plan_billing
from metewright.service import fleet_cost_document


def test_billing_absent_is_valid():
    assert validate_plan_billing({}, "seat") == []
    assert validate_plan_billing({"tier": "pro"}, "seat") == []
    assert validate_plan_billing({"billing": None}, "seat") == []
    assert validate_plan_billing("pro", "seat") == []  # freeform non-dict plan


def test_billing_valid():
    errors = validate_plan_billing(
        {
            "billing": {
                "amount": 20.0,
                "currency": "USD",
                "period": "monthly",
                "renews_at": "2027-01-05T00:00:00Z",
                "seat_count": 1,
            }
        },
        "seat",
    )
    assert errors == []


def test_billing_rejects_bad_fields():
    bad = validate_plan_billing(
        {"billing": {"amount": -5, "currency": "usdollars", "period": "fortnightly"}},
        "seat",
    )
    assert len(bad) == 3
    assert validate_plan_billing({"billing": {"renews_at": "next tuesday"}}, "seat")
    assert validate_plan_billing({"billing": {"seat_count": 0}}, "seat")
    assert validate_plan_billing({"billing": "monthly"}, "seat")


def _seat(provider, billing):
    return {"identity": {"provider": provider, "account": "default", "seat": "primary"}, "plan": {"billing": billing}}


def test_fleet_cost_rollup():
    seats = [
        _seat("a", {"amount": 20.0, "currency": "USD", "period": "monthly", "renews_at": "2027-01-05T00:00:00Z"}),
        _seat("b", {"amount": 240.0, "currency": "USD", "period": "annual", "renews_at": "2026-06-01T00:00:00Z"}),
        _seat("c", {"amount": 7.0, "currency": "EUR", "period": "weekly"}),
        _seat("d", {"period": "free"}),
        {"identity": {"provider": "e", "account": None, "seat": "s"}, "plan": {"tier": "pro"}},
        {"identity": {"provider": "f", "account": None, "seat": "s"}},
    ]
    cost = fleet_cost_document(seats)
    assert cost["seats_priced"] == 4
    monthly = {row["currency"]: row["amount_per_month"] for row in cost["monthlyized"]}
    # USD: 20 monthly + 240/12 annual = 40; EUR: 7 * 52/12 weekly
    assert monthly["USD"] == 40.0
    assert abs(monthly["EUR"] - 30.33) < 0.01
    events = cost["next_billing_events"]
    assert [e["identity"]["provider"] for e in events] == ["b", "a"]  # sorted by renews_at
    assert all("identity" in e and "renews_at" in e for e in events)


def test_fleet_cost_empty():
    cost = fleet_cost_document([{"identity": {"provider": "a", "account": None, "seat": "s"}}])
    assert cost["seats_priced"] == 0
    assert cost["monthlyized"] == []
    assert cost["next_billing_events"] == []
