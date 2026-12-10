"""The alta of a new socio is charged through the POS, like the renewal.

The Socios form only builds a ``membership_new`` line (keeping class, bike and
day-pass choices); "Cobrar" charges it with createSale, asking to open the caja
first when the payment is cash so the sale lands in the caja and its corte.
"""
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication, QDialog

from app.controllers.new_subscription_controller import NewSubscriptionController
from app.controllers.pos_controller import PosController
from app.models.base import MembershipPlan, Seat
from app.services.pos_service import _line_to_input
from app.views.dialogs import new_subscription_dialog as dialog_module
from app.views.dialogs.new_subscription_dialog import NewSubscriptionDialog
from app.views.tabs import members_tab as members_tab_module
from app.views.tabs.members_tab import MembersTab
from app.views.widgets import day_pass_session_picker as picker_module
from app.views.widgets import pos_checkout_panel as panel_module
from app.views.widgets.pos_checkout_panel import PosCheckoutPanel


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def warnings(monkeypatch):
    shown = []
    monkeypatch.setattr(dialog_module, "show_warning", lambda _parent, message, **_kw: shown.append(message))
    # Never let a modal error box block the offscreen test run.
    monkeypatch.setattr(dialog_module, "show_error", lambda _parent, message, **_kw: shown.append(message))
    return shown


def _alta_controller(monkeypatch):
    """Real controller; the dialog's deferred initial load is fed by hand instead."""
    controller = NewSubscriptionController(SimpleNamespace(client=object()))
    monkeypatch.setattr(controller, "load_membership_plans", lambda *_a, **_kw: None)
    monkeypatch.setattr(controller, "load_class_templates", lambda *_a, **_kw: None)
    return controller


@pytest.fixture
def loads(monkeypatch):
    pending = []

    def start(*_args, **kwargs):
        pending.append(kwargs)
        return SimpleNamespace()

    monkeypatch.setattr(picker_module, "start_authenticated_operation", start)
    return pending


def _alta_line(**overrides):
    line = {
        "line_type": "membership_new",
        "full_name": "Ana López",
        "plan_id": 2,
        "unit_price": 650.0,
        "description": "Alta: Mensual",
        "template_id": 12,
        "seat_id": 3,
    }
    line.update(overrides)
    return line


# --------------------------------------------------------------------- alta form
def test_alta_form_returns_new_member_line_with_class_and_bike(qapp, monkeypatch, warnings):
    controller = _alta_controller(monkeypatch)
    template = SimpleNamespace(id=12, requires_seats=lambda: True)
    seat_requests = []
    monkeypatch.setattr(controller, "resolve_template_for_selection",
                        lambda sel, day: (template if sel else None, day))
    monkeypatch.setattr(controller, "refresh_seats_for_selection", lambda sel, day: seat_requests.append(sel))
    monkeypatch.setattr(controller, "ensure_seat_available", lambda _sel, _day, seat_id: (seat_id == 3, None))

    dialog = NewSubscriptionDialog(controller)
    plan = MembershipPlan(id=2, name="Mensual", price=650, duration_value=1, duration_unit="month",
                          fixed_time_slot=True)
    dialog._on_plans_loaded([plan])
    dialog.class_combo.addItem("Lun 07:00 Spinning", "monday-7am")
    assert seat_requests == ["monday-7am"] and not dialog.seat_combo.isHidden()
    dialog._on_seats_loaded([Seat(id=3, label="Bici 3", venue_id=1, is_active=True)])

    dialog.name_input.setText("  Ana López ")
    dialog.email_input.setText("ana@example.com")
    dialog.whatsapp_input.setText("5512345678")
    dialog._on_accept()

    assert warnings == []
    assert dialog.result() == QDialog.DialogCode.Accepted
    line = dialog.get_line()
    assert line["line_type"] == "membership_new"
    assert line["full_name"] == "Ana López"
    assert (line["email"], line["phone_number"]) == ("ana@example.com", "5512345678")
    assert (line["plan_id"], line["unit_price"]) == (2, 650.0)
    assert (line["template_id"], line["seat_id"]) == (12, 3)
    assert "session_id" not in line
    assert line["start_at"].date() == dialog._selected_start_date()
    assert line["description"] == "Alta: Mensual"
    # No payment method in the line: tenders live in "Cobrar".
    assert "payment_method" not in line

    payload = _line_to_input(line)
    assert payload["lineType"] == "membership_new"
    assert payload["fullName"] == "Ana López" and payload["phoneNumber"] == "5512345678"
    assert (payload["templateId"], payload["seatId"], payload["unitPrice"]) == (12, 3, 650.0)
    assert isinstance(payload["startAt"], str) and "memberId" not in payload
    dialog.close()


def test_alta_form_needs_a_name_and_keeps_taken_bike_from_being_sold(qapp, monkeypatch, warnings):
    controller = _alta_controller(monkeypatch)
    template = SimpleNamespace(id=12, requires_seats=lambda: True)
    monkeypatch.setattr(controller, "resolve_template_for_selection",
                        lambda sel, day: (template if sel else None, day))
    monkeypatch.setattr(controller, "refresh_seats_for_selection", lambda *_a: None)
    monkeypatch.setattr(controller, "ensure_seat_available", lambda *_a: (False, "La bici ya está ocupada."))

    dialog = NewSubscriptionDialog(controller)
    dialog._on_plans_loaded([MembershipPlan(id=2, name="Mensual", price=650, duration_value=1,
                                            duration_unit="month", fixed_time_slot=True)])
    dialog.class_combo.addItem("Lun 07:00 Spinning", "monday-7am")
    dialog._on_seats_loaded([Seat(id=3, label="Bici 3", venue_id=1, is_active=True)])

    dialog._on_accept()
    assert warnings == ["Escribe el nombre completo del socio."]

    dialog.name_input.setText("Ana López")
    dialog._on_accept()
    assert warnings[-1] == "La bici ya está ocupada."
    assert dialog.result() != QDialog.DialogCode.Accepted and dialog.get_line() == {}
    dialog.close()


def test_alta_day_pass_line_sends_the_class_session_not_a_fixed_schedule(qapp, monkeypatch, loads, warnings):
    dialog = NewSubscriptionDialog(_alta_controller(monkeypatch))
    dialog._on_plans_loaded([MembershipPlan(id=5, name="Diario", price=80, duration_value=1, duration_unit="day")])
    day = dialog.start_date.date().toPython()
    start = datetime.combine(day, datetime.min.time(), tzinfo=picker_module.STUDIO_ZONE) + timedelta(hours=20)
    loads[-1]["on_success"]([{
        "id": 77, "name": "Spinning", "startAt": start.astimezone(timezone.utc).isoformat(),
        "endAt": (start + timedelta(hours=1)).isoformat(), "availableSpots": 2,
    }])
    dialog._daily_picker.combo.setCurrentIndex(1)
    dialog.name_input.setText("Visitante")
    dialog._on_accept()

    line = dialog.get_line()
    assert warnings == []
    assert line["session_id"] == 77 and line["unit_price"] == 80.0
    assert "template_id" not in line and "seat_id" not in line
    dialog.close()


# --------------------------------------------------------------------- Socios -> Cobrar
class _FakeAltaDialog:
    accepted = True
    instances = []

    def __init__(self, controller, parent=None):
        self.controller = controller
        _FakeAltaDialog.instances.append(self)

    def exec(self):
        return self.accepted

    def get_line(self):
        return _alta_line()


def _members_tab_double(cart_has_items=False):
    events = []
    panel = SimpleNamespace(
        has_cart_items=lambda: cart_has_items,
        set_member=lambda member: events.append(("set_member", member)),
        start_new_member_sale=lambda line: events.append(("start_new_member_sale", line)),
    )
    tab = SimpleNamespace(
        _loading=False,
        checkout_panel=panel,
        members_service=SimpleNamespace(client=object()),
        standing_bookings_service=None,
        member_table=SimpleNamespace(clearSelection=lambda: events.append(("clear_selection",))),
        right_tabs=SimpleNamespace(setCurrentWidget=lambda widget: events.append(("show", widget))),
        _show_member_card=lambda: events.append(("show_card",)),
        _update_action_buttons=lambda: None,
    )
    return tab, panel, events


@pytest.fixture
def alta_dialog(monkeypatch):
    _FakeAltaDialog.instances = []
    _FakeAltaDialog.accepted = True
    cleaned = []

    class Controller:
        def __init__(self, **_kwargs):
            pass

        def cleanup(self):
            cleaned.append(True)

        def deleteLater(self):
            pass

    monkeypatch.setattr(members_tab_module, "NewSubscriptionDialog", _FakeAltaDialog)
    monkeypatch.setattr(members_tab_module, "NewSubscriptionController", Controller)
    return cleaned


def test_new_member_button_puts_the_alta_in_cobrar_without_charging(alta_dialog):
    tab, panel, events = _members_tab_double()
    MembersTab._on_new_member_clicked(tab)

    assert events == [
        ("clear_selection",),
        ("set_member", None),
        ("start_new_member_sale", _alta_line()),
        ("show_card",),
        ("show", panel),
    ]
    assert alta_dialog == [True]  # the form's controller is released


def test_cancelled_alta_leaves_cobrar_untouched(alta_dialog):
    _FakeAltaDialog.accepted = False
    tab, _panel, events = _members_tab_double()
    MembersTab._on_new_member_clicked(tab)
    assert events == [] and alta_dialog == [True]


def test_alta_asks_before_discarding_a_charge_in_progress(alta_dialog, monkeypatch):
    questions = []
    monkeypatch.setattr(members_tab_module, "show_confirmation",
                        lambda _parent, message, **_kw: questions.append(message) or False)
    tab, _panel, events = _members_tab_double(cart_has_items=True)
    MembersTab._on_new_member_clicked(tab)
    assert len(questions) == 1 and "cobro en curso" in questions[0]
    assert events == [] and _FakeAltaDialog.instances == []


# --------------------------------------------------------------------- Cobrar: caja before cash
class _Operations:
    """Synchronous stand-in for start_authenticated_operation."""

    def __init__(self):
        self.calls = []
        self.results = {"get_open_cash_session": None, "get_products": []}

    def __call__(self, *, service, method_name, parent=None, on_success=None, on_error=None, **kwargs):
        self.calls.append((method_name, kwargs))
        outcome = self.results.get(method_name)
        if isinstance(outcome, Exception):
            on_error(str(outcome))
        elif on_success is not None:
            on_success(outcome)
        return SimpleNamespace()


class _FakeOpenCajaDialog:
    accepted = True
    instances = []

    def __init__(self, parent=None, **kwargs):
        self.kwargs = kwargs
        _FakeOpenCajaDialog.instances.append(self)

    def exec(self):
        return self.accepted

    def get_data(self):
        return {"opening_float": 300.0, "notes": None}


@pytest.fixture
def checkout(qapp, monkeypatch):
    ops = _Operations()
    can_open = {"value": True}
    services = {
        "auth_service": SimpleNamespace(has_capability=lambda cap: cap == "manage_cash_session" and can_open["value"]),
    }
    monkeypatch.setattr(panel_module, "container",
                        SimpleNamespace(get=lambda name: services.get(name, SimpleNamespace(name=name))))
    monkeypatch.setattr(panel_module, "start_authenticated_operation", ops)
    monkeypatch.setattr(PosController, "load_plans", lambda self: None)
    errors = []
    monkeypatch.setattr(panel_module, "show_error", lambda _parent, message, **_kw: errors.append(message))
    _FakeOpenCajaDialog.instances = []
    _FakeOpenCajaDialog.accepted = True
    monkeypatch.setattr(panel_module, "OpenCashSessionDialog", _FakeOpenCajaDialog)

    panel = PosCheckoutPanel()
    sales = []
    panel.controller.finalize_sale = lambda lines, tenders, person_id, note: sales.append(
        (list(lines), list(tenders), person_id)
    )
    panel.set_member(None)
    panel.start_new_member_sale(_alta_line())
    ops.calls.clear()
    yield SimpleNamespace(panel=panel, ops=ops, sales=sales, errors=errors, can_open=can_open)
    panel.close()


def _pay(panel, method, amount=650.0):
    panel._tenders.append({"method": method, "amount": amount})
    panel._render_tenders()
    panel._recompute()


def test_alta_cart_shows_the_new_socio_and_charges_without_a_person_id(checkout):
    panel = checkout.panel
    assert panel.member_header.text() == "Alta de socio: Ana López"
    assert panel.cart_table.item(0, 0).text() == "Alta: Mensual"
    assert not panel.renew_btn.isEnabled()

    checkout.ops.results["get_open_cash_session"] = {"id": 9}
    _pay(panel, "cash")
    panel._on_charge()

    assert [name for name, _ in checkout.ops.calls] == ["get_open_cash_session"]
    assert checkout.sales == [([_alta_line()], [{"method": "cash", "amount": 650.0}], None)]
    assert _FakeOpenCajaDialog.instances == []


def test_cash_with_closed_caja_opens_it_and_then_charges(checkout):
    panel = checkout.panel
    checkout.ops.results["open_cash_session"] = {"success": True, "session": {"id": 10}}
    _pay(panel, "cash")
    panel._on_charge()

    assert [name for name, _ in checkout.ops.calls] == ["get_open_cash_session", "open_cash_session"]
    assert checkout.ops.calls[1][1] == {"opening_float": 300.0, "notes": None}
    assert _FakeOpenCajaDialog.instances[0].kwargs["confirm_text"] == "Abrir caja y cobrar"
    assert len(checkout.sales) == 1 and checkout.errors == []
    assert panel.caja_banner.text().endswith("Caja abierta")


def test_cancelling_the_caja_dialog_does_not_charge(checkout):
    _FakeOpenCajaDialog.accepted = False
    _pay(checkout.panel, "cash")
    checkout.panel._on_charge()

    assert checkout.sales == [] and checkout.errors == []
    assert checkout.panel.charge_btn.isEnabled()  # can retry once the caja is open


def test_caja_that_fails_to_open_is_reported_and_nothing_is_charged(checkout):
    checkout.ops.results["open_cash_session"] = {"success": False, "message": "Ya hay una caja abierta."}
    _pay(checkout.panel, "cash")
    checkout.panel._on_charge()

    assert checkout.sales == [] and checkout.errors == ["Ya hay una caja abierta."]
    assert checkout.panel.charge_btn.isEnabled()


def test_user_who_cannot_open_the_caja_is_told_instead_of_prompted(checkout):
    checkout.can_open["value"] = False
    _pay(checkout.panel, "cash")
    checkout.panel._on_charge()

    assert checkout.sales == [] and _FakeOpenCajaDialog.instances == []
    assert "no puede abrirla" in checkout.errors[0]


def test_non_cash_alta_is_charged_without_touching_the_caja(checkout):
    _pay(checkout.panel, "card")
    checkout.panel._on_charge()

    assert checkout.ops.calls == []
    assert checkout.sales == [([_alta_line()], [{"method": "card", "amount": 650.0}], None)]


def test_removing_the_alta_line_returns_to_a_plain_walkin_sale(checkout):
    panel = checkout.panel
    panel.cart_table.selectRow(0)
    panel._on_remove_line()
    assert panel.member_header.text() == "Venta de mostrador (sin socio)"
