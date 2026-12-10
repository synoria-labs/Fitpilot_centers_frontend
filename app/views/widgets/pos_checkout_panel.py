"""Reusable POS checkout panel (cart + split tenders + cobrar + ticket).

Extracted from the former Punto de Venta tab so it can be embedded inside the
Socios tab. The member is set from outside via ``set_member`` (no internal
search). Walk-in sales use ``set_member(None)``; the alta of a new socio is a
walk-in cart seeded with a ``membership_new`` line (``start_new_member_sale``).

Charging cash needs an open caja (the backend refuses otherwise, and only sales
tied to a caja count in its corte), so ``_on_charge`` checks the caja first and
offers to open it right there instead of failing.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from PySide6.QtCore import Qt, Signal, Slot
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QDoubleSpinBox, QFrame, QGroupBox,
    QHBoxLayout, QHeaderView, QLabel, QPushButton, QTableWidget,
    QTableWidgetItem, QVBoxLayout, QWidget,
)

from ...core import container, get_logger
from ...controllers.pos_controller import PosController
from ...threads.authenticated_operations import start_authenticated_operation
from ...utils.dialog_helpers import show_error, show_info
from ...utils.qt_helpers import (
    PAYMENT_METHOD_OPTIONS, get_combo_selected_data, populate_payment_methods,
)
from ..dialogs.open_cash_session_dialog import OpenCashSessionDialog
from ..dialogs.pos_product_line_dialog import PosProductLineDialog

logger = get_logger(__name__)


# Same set the backend's corte counts as cash (incl. the legacy Spanish value).
_CASH_METHODS = {"cash", "efectivo"}


def _is_cash(method: Any) -> bool:
    return str(method or "").strip().lower() in _CASH_METHODS


def _money(v: Any) -> str:
    try:
        return f"${float(v or 0):,.2f}"
    except (TypeError, ValueError):
        return "$0.00"


class PosCheckoutPanel(QWidget):
    """POS checkout for a given member (or walk-in). Emits ``sale_completed``."""

    sale_completed = Signal(object)  # re-emits the completed sale dict

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._pos_service = container.get("pos_service")
        self._members_service = container.get("members_service")
        self._memberships_service = container.get("memberships_service")
        self._cash_service = container.get("cash_register_service")
        self._products_service = container.get("products_service")
        self._printing = container.get("printing_service")
        try:
            self._standing_bookings_service = container.get("standing_bookings_service")
        except Exception:  # noqa: BLE001
            self._standing_bookings_service = None
        self.controller = PosController(
            self._pos_service, self._members_service, self._memberships_service, self
        )

        self._plans: List[Any] = []
        self._products: List[Dict[str, Any]] = []
        self._lines: List[Dict[str, Any]] = []
        self._tenders: List[Dict[str, Any]] = []
        self._current_member: Optional[Dict[str, Any]] = None

        self._build_ui()
        self._connect()
        self.controller.load_plans()
        self._load_products()
        self._refresh_caja_banner()
        self._recompute()

    # ------------------------------------------------------------------ public API
    def set_member(self, member: Optional[Dict[str, Any]]) -> None:
        """Set the sale's member context (or None for a walk-in sale)."""
        new_id = member.get("id") if member else None
        cur_id = self._current_member.get("id") if self._current_member else None
        if new_id != cur_id:
            self._reset_sale()
        self._current_member = member
        self.renew_btn.setEnabled(bool(member))
        self._refresh_member_header()

    def reset(self) -> None:
        self._reset_sale()

    def start_new_member_sale(self, line: Dict[str, Any]) -> None:
        """Start a cart (without socio) with the alta line of a new socio.

        The person does not exist until the sale commits; the backend links the
        ticket to the socio it creates from this ``membership_new`` line.
        """
        self._reset_sale()
        self._add_line(line)

    def start_renewal(self) -> None:
        """Trigger the renewal line dialog (used by the Socios toolbar button)."""
        self._on_add_renewal()

    def refresh_caja(self) -> None:
        self._refresh_caja_banner()

    # ------------------------------------------------------------------ UI
    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(8)

        self.member_header = QLabel("Venta de mostrador (sin socio)")
        self.member_header.setStyleSheet("font-size: 14px; font-weight: bold;")
        root.addWidget(self.member_header)

        self.caja_banner = QLabel("")
        self.caja_banner.setStyleSheet("font-size: 12px;")
        root.addWidget(self.caja_banner)

        # Add-line buttons
        add_row = QHBoxLayout()
        self.renew_btn = QPushButton("Renovar membresía")
        self.renew_btn.clicked.connect(self._on_add_renewal)
        self.renew_btn.setEnabled(False)
        self.product_btn = QPushButton("Agregar producto")
        self.product_btn.clicked.connect(self._on_add_product)
        add_row.addWidget(self.renew_btn)
        add_row.addWidget(self.product_btn)
        root.addLayout(add_row)

        # Cart
        self.cart_table = QTableWidget(0, 2)
        self.cart_table.setHorizontalHeaderLabels(["Concepto", "Importe"])
        self.cart_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.cart_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.cart_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.cart_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.cart_table.setMinimumHeight(110)
        root.addWidget(self.cart_table, 1)

        remove_row = QHBoxLayout()
        remove_btn = QPushButton("Quitar concepto")
        remove_btn.clicked.connect(self._on_remove_line)
        remove_row.addStretch()
        remove_row.addWidget(remove_btn)
        root.addLayout(remove_row)

        # Payment
        pay_box = QGroupBox("Pago")
        pay_layout = QVBoxLayout(pay_box)
        tender_row = QHBoxLayout()
        self.method_combo = QComboBox()
        populate_payment_methods(self.method_combo)
        self.tender_amount = QDoubleSpinBox()
        self.tender_amount.setMaximum(1_000_000)
        self.tender_amount.setDecimals(2)
        self.tender_amount.setPrefix("$ ")
        add_tender_btn = QPushButton("Agregar pago")
        add_tender_btn.clicked.connect(self._on_add_tender)
        tender_row.addWidget(self.method_combo)
        tender_row.addWidget(self.tender_amount)
        tender_row.addWidget(add_tender_btn)
        pay_layout.addLayout(tender_row)

        exact_btn = QPushButton("Pago exacto en efectivo")
        exact_btn.clicked.connect(self._on_exact_cash)
        pay_layout.addWidget(exact_btn)

        self.tender_table = QTableWidget(0, 2)
        self.tender_table.setHorizontalHeaderLabels(["Método", "Monto"])
        self.tender_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.tender_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.tender_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tender_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.tender_table.setMaximumHeight(120)
        pay_layout.addWidget(self.tender_table)

        remove_tender_btn = QPushButton("Quitar pago")
        remove_tender_btn.clicked.connect(self._on_remove_tender)
        pay_layout.addWidget(remove_tender_btn, 0, Qt.AlignmentFlag.AlignRight)
        root.addWidget(pay_box)

        # Totals
        totals = QFrame()
        totals.setStyleSheet("QFrame { background: rgba(255,255,255,0.04); border-radius: 8px; }")
        totals_layout = QVBoxLayout(totals)
        self.total_label = QLabel("Total: $0.00")
        self.total_label.setStyleSheet("font-size: 18px; font-weight: bold;")
        self.paid_label = QLabel("Pagado: $0.00")
        self.change_label = QLabel("Cambio: $0.00")
        for lbl in (self.total_label, self.paid_label, self.change_label):
            totals_layout.addWidget(lbl)
        root.addWidget(totals)

        self.print_check = QCheckBox("Imprimir ticket al cobrar")
        self.print_check.setChecked(True)
        root.addWidget(self.print_check)

        action_row = QHBoxLayout()
        self.clear_btn = QPushButton("Limpiar")
        self.clear_btn.clicked.connect(self._reset_sale)
        self.charge_btn = QPushButton("Cobrar")
        self.charge_btn.setStyleSheet(
            "QPushButton { background: #67b6df; color: white; font-weight: bold; padding: 10px; border-radius: 6px; }"
        )
        self.charge_btn.clicked.connect(self._on_charge)
        action_row.addWidget(self.clear_btn)
        action_row.addWidget(self.charge_btn, 1)
        root.addLayout(action_row)

    def _connect(self) -> None:
        self.controller.plans_loaded.connect(self._on_plans_loaded)
        self.controller.sale_completed.connect(self._on_sale_completed)
        self.controller.error_occurred.connect(self._on_error)
        self.controller.admin_authorization_required.connect(self._on_admin_authorization_required)
        self.controller.loading_changed.connect(self._on_loading)

    def _refresh_member_header(self) -> None:
        if self._current_member:
            text = f"Cobrando a: {self._current_member.get('full_name') or 'Socio'}"
        else:
            alta = next((l for l in self._lines if l.get("line_type") == "membership_new"), None)
            if alta:
                text = f"Alta de socio: {alta.get('full_name') or 'nuevo socio'}"
            else:
                text = "Venta de mostrador (sin socio)"
        self.member_header.setText(text)

    # ------------------------------------------------------------------ caja banner / products
    def _refresh_caja_banner(self) -> None:
        start_authenticated_operation(
            service=self._cash_service,
            method_name="get_open_cash_session",
            parent=self,
            on_success=lambda session: self._set_caja_banner(bool(session)),
            on_error=lambda err: logger.warning("No se pudo leer estado de caja: %s", err),
        )

    def _set_caja_banner(self, is_open: bool) -> None:
        if is_open:
            self.caja_banner.setText("🟢 Caja abierta")
            self.caja_banner.setStyleSheet("color: #2ecc71; font-size: 12px;")
        else:
            self.caja_banner.setText("⚪ Caja cerrada — abre la caja para cobrar en efectivo")
            self.caja_banner.setStyleSheet("color: #e67e22; font-size: 12px;")

    def _load_products(self) -> None:
        def on_ok(products):
            self._products = list(products or [])

        start_authenticated_operation(
            service=self._products_service,
            method_name="get_products",
            parent=self,
            on_success=on_ok,
            on_error=lambda err: logger.warning("No se pudieron cargar productos: %s", err),
            include_inactive=False,
        )

    # ------------------------------------------------------------------ slots
    @Slot(object)
    def _on_plans_loaded(self, plans: List[Any]) -> None:
        self._plans = plans or []

    @Slot(object)
    def _on_sale_completed(self, sale: Optional[Dict[str, Any]]) -> None:
        if not sale:
            show_error(self, "La venta no devolvió datos.", title="POS")
            return
        if self.print_check.isChecked():
            try:
                self._printing.imprimir_ticket_venta(sale)
            except Exception as exc:  # noqa: BLE001
                logger.warning("No se pudo imprimir el ticket: %s", exc)
        show_info(self, f"Venta #{sale.get('id')} registrada por {_money(sale.get('total'))}.", title="Venta")
        self._reset_sale()
        self._refresh_caja_banner()
        self.sale_completed.emit(sale)

    @Slot(str)
    def _on_error(self, error: str) -> None:
        show_error(self, error, title="POS")

    @Slot(str)
    def _on_admin_authorization_required(self, message: str) -> None:
        from ..dialogs.admin_password_dialog import AdminPasswordDialog
        dialog = AdminPasswordDialog(
            self, title="Autorizar renovación solapada", message=message, confirm_text="Autorizar y cobrar",
        )
        if dialog.exec():
            person_id = self._current_member.get("id") if self._current_member else None
            self.controller.finalize_sale(
                self._lines, self._tenders, person_id, None, admin_password=dialog.password,
            )

    @Slot(bool)
    def _on_loading(self, loading: bool) -> None:
        self.charge_btn.setEnabled(not loading)

    # ------------------------------------------------------------------ lines
    def _on_add_renewal(self) -> None:
        if not self._current_member:
            return
        from ...controllers.renew_subscription_controller import RenewSubscriptionController
        from ..dialogs.pos_renewal_line_dialog import PosRenewalLineDialog

        member = self._current_member
        member_id = member.get("id")
        if member_id is None:
            return
        controller = RenewSubscriptionController(
            members_service=self._members_service,
            standing_bookings_service=self._standing_bookings_service,
            parent=self,
        )
        dialog = PosRenewalLineDialog(
            controller=controller,
            member_id=int(member_id),
            member_name=member.get("full_name") or member.get("fullName"),
            member_data=member,
            parent=self,
        )
        if dialog.exec():
            self._add_line(dialog.get_line())

    def _on_add_product(self) -> None:
        if not self._products:
            show_info(self, "No hay productos en el catálogo. Créalos en la pestaña Productos.", title="Productos")
            return
        dialog = PosProductLineDialog(self._products, self)
        if dialog.exec():
            self._add_line(dialog.get_line())

    def _add_line(self, line: Dict[str, Any]) -> None:
        self._lines.append(line)
        self._render_cart()
        self._recompute()

    def _on_remove_line(self) -> None:
        row = self.cart_table.currentRow()
        if 0 <= row < len(self._lines):
            self._lines.pop(row)
            self._render_cart()
            self._recompute()

    @staticmethod
    def _line_total(line: Dict[str, Any]) -> float:
        unit = float(line.get("unit_price") or 0)
        qty = int(line.get("quantity") or 1)
        discount = float(line.get("discount") or 0)
        return unit * qty - discount

    def _render_cart(self) -> None:
        self.cart_table.setRowCount(len(self._lines))
        for i, line in enumerate(self._lines):
            self.cart_table.setItem(i, 0, QTableWidgetItem(line.get("description", "")))
            amount_item = QTableWidgetItem(_money(self._line_total(line)))
            amount_item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            self.cart_table.setItem(i, 1, amount_item)
        self._refresh_member_header()

    # ------------------------------------------------------------------ tenders
    def _on_add_tender(self) -> None:
        amount = float(self.tender_amount.value())
        if amount <= 0:
            return
        method = get_combo_selected_data(self.method_combo) or "cash"
        self._tenders.append({"method": method, "amount": amount})
        self.tender_amount.setValue(0)
        self._render_tenders()
        self._recompute()

    def _on_exact_cash(self) -> None:
        remaining = self._total() - self._paid()
        if remaining <= 0:
            return
        self._tenders.append({"method": "cash", "amount": round(remaining, 2)})
        self._render_tenders()
        self._recompute()

    def _on_remove_tender(self) -> None:
        row = self.tender_table.currentRow()
        if 0 <= row < len(self._tenders):
            self._tenders.pop(row)
            self._render_tenders()
            self._recompute()

    def _render_tenders(self) -> None:
        labels = {v: l for l, v in PAYMENT_METHOD_OPTIONS}
        self.tender_table.setRowCount(len(self._tenders))
        for i, t in enumerate(self._tenders):
            self.tender_table.setItem(i, 0, QTableWidgetItem(labels.get(t["method"], t["method"])))
            amt = QTableWidgetItem(_money(t["amount"]))
            amt.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            self.tender_table.setItem(i, 1, amt)

    # ------------------------------------------------------------------ totals
    def _total(self) -> float:
        return float(sum(self._line_total(l) for l in self._lines))

    def _paid(self) -> float:
        return float(sum(float(t.get("amount") or 0) for t in self._tenders))

    def _recompute(self) -> None:
        total = self._total()
        paid = self._paid()
        change = max(paid - total, 0.0)
        self.total_label.setText(f"Total: {_money(total)}")
        self.paid_label.setText(f"Pagado: {_money(paid)}")
        self.change_label.setText(f"Cambio: {_money(change)}")
        can_charge = bool(self._lines) and paid + 0.01 >= total and total > 0
        self.charge_btn.setEnabled(can_charge)

    # ------------------------------------------------------------------ charge
    def _on_charge(self) -> None:
        if not self._lines:
            show_error(self, "Agrega al menos un concepto.", title="POS")
            return
        if self._paid() + 0.01 < self._total():
            show_error(self, "El pago es menor al total.", title="POS")
            return
        if any(_is_cash(t.get("method")) for t in self._tenders):
            self._charge_after_caja_check()
        else:
            self._finalize()

    def _finalize(self) -> None:
        person_id = self._current_member.get("id") if self._current_member else None
        self.controller.finalize_sale(self._lines, self._tenders, person_id, None)

    # ------------------------------------------------------------------ caja before cash
    def _charge_after_caja_check(self) -> None:
        """Cash needs an open caja: check it now (it may have changed since the banner)."""
        self.charge_btn.setEnabled(False)
        start_authenticated_operation(
            service=self._cash_service,
            method_name="get_open_cash_session",
            parent=self,
            on_success=self._on_caja_checked,
            on_error=self._on_caja_check_failed,
        )

    def _on_caja_checked(self, session: Any) -> None:
        self._set_caja_banner(bool(session))
        if session:
            self._finalize()
            return
        self._recompute()  # re-enable "Cobrar" while the caja gets opened
        self._offer_open_caja()

    def _on_caja_check_failed(self, error: str) -> None:
        self._recompute()
        show_error(self, error or "No se pudo revisar si la caja está abierta.", title="Caja")

    def _can_open_caja(self) -> bool:
        try:
            return bool(container.get("auth_service").has_capability("manage_cash_session"))
        except Exception:  # noqa: BLE001 - the backend still has the final word
            return True

    def _offer_open_caja(self) -> None:
        if not self._can_open_caja():
            show_error(
                self,
                "La caja está cerrada y tu usuario no puede abrirla.\n\n"
                "Pide a un encargado que abra la caja o cobra con otro método.",
                title="Caja cerrada",
            )
            return
        dialog = OpenCashSessionDialog(
            self,
            message="La caja está cerrada. Para cobrar en efectivo ábrela con el efectivo inicial del cajón.",
            confirm_text="Abrir caja y cobrar",
        )
        if not dialog.exec():
            return
        data = dialog.get_data()
        self.charge_btn.setEnabled(False)
        start_authenticated_operation(
            service=self._cash_service,
            method_name="open_cash_session",
            parent=self,
            on_success=self._on_caja_opened,
            on_error=self._on_caja_open_failed,
            opening_float=data["opening_float"],
            notes=data["notes"],
        )

    def _on_caja_opened(self, result: Any) -> None:
        if not (isinstance(result, dict) and result.get("success")):
            message = result.get("message") if isinstance(result, dict) else None
            self._on_caja_open_failed(message or "No se pudo abrir la caja.")
            return
        self._set_caja_banner(True)
        self._finalize()

    def _on_caja_open_failed(self, error: str) -> None:
        self._recompute()
        show_error(self, error or "No se pudo abrir la caja.", title="Caja")

    def _reset_sale(self) -> None:
        self._lines = []
        self._tenders = []
        self._render_cart()
        self._render_tenders()
        self._recompute()

    def has_cart_items(self) -> bool:
        return bool(self._lines) or bool(self._tenders)
